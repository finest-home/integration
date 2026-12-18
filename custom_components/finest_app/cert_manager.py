"""The installation's own Let's Encrypt client for its e-/i-/t- certificate.

The integration issues the certificate itself, the way Home Assistant Cloud
does, and nothing goes out on port 53 (routers, content filters and ISP boxes
intercept it, which silently stopped renewals while the Traefik add-on sent
DNS-01 as an RFC2136 UPDATE): the account and certificate keys stay on the box,
and the only thing that leaves it is the challenge value, posted over HTTPS to
backend-api (``POST /api/v1/nestfi/acme/present``), which writes the TXT and
answers once the public nameservers serve it. The certificate lands in /share/finest/cert,
which the Traefik add-on copies into /ssl for itself and Coturn (/ssl is
read-only inside the Home Assistant container).

The core here has no Home Assistant imports so the tests can drive it with a
fake ACME client; ``async_maybe_renew`` is the Home Assistant side. ``acme``
and ``josepy`` need no manifest requirement: Home Assistant core ships them
as dependencies of hass-nabucasa.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"
LE_DIRECTORY = "https://acme-v02.api.letsencrypt.org/directory"
#: backend-api's DNS-01 endpoint (POST {path}/present, {path}/cleanup).
DEFAULT_ACME_PATH = "/api/v1/nestfi/acme"
RENEW_BEFORE_DAYS = 30
#: Repair issue once this close to expiry, failures or not.
EXPIRY_ALERT_DAYS = 20
#: Retry after a failed renewal: 1 h, doubling, capped at 12 h.
BACKOFF_BASE_S = 3600
BACKOFF_MAX_S = 12 * 3600
USER_AGENT = "finest-integration-cert-manager"
#: present() can wait up to 90 s on the server for propagation.
BROKER_TIMEOUT_S = 150

#: Sent (Home Assistant dispatcher) after the e-/i-/t- certificate was
#: renewed, so Finest Remote on an installation loads it at once
#: (remote_tunnel/manager.py).
SIGNAL_CERTIFICATE_RENEWED = "finest_app_certificate_renewed"

STATE_DIRNAME = "finest_acme"
ACCOUNT_KEY_FILE = "account_key.pem"
REGISTRATION_FILE = "registration.json"
STATE_FILE = "state.json"


class CertError(Exception):
    """Renewal failed; the message is safe to show an operator."""


# ---------------------------------------------------------------------------
# Pure helpers


def renewal_reason(
    cert_pem: bytes | None,
    domains: list[str],
    now: datetime,
    *,
    before_days: int = RENEW_BEFORE_DAYS,
) -> str | None:
    """Why the certificate needs (re)issuing, or None if it is fine."""
    if not cert_pem:
        return "missing"
    from cryptography import x509

    try:
        cert = x509.load_pem_x509_certificate(cert_pem)
    except ValueError:
        return "unreadable"
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
        names = set(san.value.get_values_for_type(x509.DNSName))
    except x509.ExtensionNotFound:
        names = set()
    if names != set(domains):
        return "domains_changed"
    if cert.not_valid_after_utc - now < timedelta(days=before_days):
        return "expiring"
    return None


def days_remaining(cert_pem: bytes | None, now: datetime) -> int | None:
    if not cert_pem:
        return None
    from cryptography import x509

    try:
        cert = x509.load_pem_x509_certificate(cert_pem)
    except ValueError:
        return None
    return int((cert.not_valid_after_utc - now).total_seconds() // 86400)


def backoff_seconds(failures: int) -> int:
    if failures <= 0:
        return 0
    return min(BACKOFF_BASE_S * 2 ** (failures - 1), BACKOFF_MAX_S)


def write_atomic(path: Path, data: bytes, mode: int) -> None:
    """Write via a temp file in the same directory, so readers (Traefik's
    watcher, Coturn) never see a partial file.

    The temp file is created with ``mode`` already (O_EXCL, so never through a
    leftover file or link): a private key is not readable by anyone else even
    for the moment between writing and chmod. The chmod after only undoes what
    the umask took away."""
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        tmp.unlink()
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------------
# Challenge broker: backend-api over HTTPS


#: What the address the home token is posted to may look like. ``requests``
#: ends a host at a backslash where ``urlsplit`` does not, which is how an
#: address that read as ``*.finest.rs`` was posted elsewhere (SEC-64). The
#: setting is checked where it is saved and read (stats_settings); this is the
#: same shape checked again at the one place the token leaves through
#: ``requests``, on the whole URL it is about to use.
_BROKER_URL_RE = re.compile(
    r"https://[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?(?::(?P<port>[0-9]{1,5}))?(?:/[A-Za-z0-9._~-]+)*"
)


class ChallengeBroker:
    """Posts challenge values to backend-api with the home token."""

    def __init__(self, backend_url: str, home_token: str, path: str, *, post: Callable | None = None):
        self._base = backend_url.rstrip("/") + "/" + path.strip("/")
        shape = _BROKER_URL_RE.fullmatch(self._base)
        port = shape.group("port") if shape else None
        if shape is None or ".." in self._base or (port and not 0 < int(port) < 65536):
            raise ValueError("The cloud address is not a plain https address.")
        self._token = home_token
        if post is None:
            import requests

            post = requests.post
        self._post = post

    def _call(self, action: str, fqdn: str, value: str):
        return self._post(
            f"{self._base}/{action}",
            json={"fqdn": fqdn, "value": value},
            headers={"Authorization": f"Bearer {self._token}", "User-Agent": USER_AGENT},
            timeout=BROKER_TIMEOUT_S,
        )

    def present(self, fqdn: str, value: str) -> None:
        try:
            resp = self._call("present", fqdn, value)
        except Exception as err:  # noqa: BLE001
            raise CertError(f"could not reach the Finest service to publish the challenge: {err}") from err
        if resp.status_code != 200:
            raise CertError(
                f"the Finest service refused the challenge for {fqdn} "
                f"(HTTP {resp.status_code}: {_error_text(resp)})"
            )

    def cleanup(self, fqdn: str, value: str) -> None:
        try:
            resp = self._call("cleanup", fqdn, value)
            if resp.status_code != 200:
                _LOGGER.debug("Finest: challenge cleanup for %s answered %s", fqdn, resp.status_code)
        except Exception:  # noqa: BLE001 - a leftover TXT is harmless
            _LOGGER.debug("Finest: challenge cleanup for %s failed", fqdn, exc_info=True)


def _error_text(resp) -> str:
    try:
        body = resp.json()
        return str(body.get("error") or body.get("message") or body)[:200]
    except Exception:  # noqa: BLE001
        return str(getattr(resp, "text", ""))[:200]


# ---------------------------------------------------------------------------
# Issuance (blocking — run in an executor)


@dataclass
class IssueRequest:
    domains: list[str]
    email: str
    directory_url: str
    state_dir: Path
    cert_path: Path
    key_path: Path


def issue_certificate(req: IssueRequest, broker: ChallengeBroker, *, acme_client: Any = None) -> None:
    """Order, prove and install a certificate for ``req.domains``.

    ``acme_client`` is for tests; normally a ClientV2 is built from the
    stored (or newly registered) account.
    """
    from acme import challenges, crypto_util, errors, messages
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    req.state_dir.mkdir(parents=True, exist_ok=True)
    req.cert_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        client, account_key = (
            (acme_client, _load_account_key(req.state_dir))
            if acme_client is not None
            else _client_for(req)
        )
    except errors.Error as err:
        raise CertError(f"could not reach Let's Encrypt: {err}") from err

    # P-384 (192-bit), as the Finest doors serve since 2026-12-08.
    key = ec.generate_private_key(ec.SECP384R1())
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    csr_pem = crypto_util.make_csr(key_pem, req.domains)

    presented: list[tuple[str, str]] = []
    try:
        try:
            order = client.new_order(csr_pem)
        except errors.Error as err:
            raise CertError(f"Let's Encrypt refused the order: {err}") from err

        answers = []
        for authz in order.authorizations:
            if authz.body.status == messages.STATUS_VALID:
                continue  # Proven within the last 30 days; nothing to publish.
            domain = authz.body.identifier.value
            chall = next(
                (c for c in authz.body.challenges if isinstance(c.chall, challenges.DNS01)),
                None,
            )
            if chall is None:
                raise CertError(f"Let's Encrypt offered no DNS challenge for {domain}")
            response, validation = chall.chall.response_and_validation(account_key)
            fqdn = f"_acme-challenge.{domain}."
            broker.present(fqdn, validation)  # Returns once the public NS serve it.
            presented.append((fqdn, validation))
            answers.append((chall, response))

        for chall, response in answers:
            client.answer_challenge(chall, response)
        deadline = datetime.now() + timedelta(seconds=120)
        try:
            order = client.poll_and_finalize(order, deadline)
        except errors.Error as err:
            raise CertError(f"Let's Encrypt did not accept the challenge: {err}") from err
    finally:
        for fqdn, validation in presented:
            broker.cleanup(fqdn, validation)

    # Key first, then the certificate, so the pair a watcher reloads on the
    # certificate's event is always the new one.
    write_atomic(req.key_path, key_pem, 0o600)
    write_atomic(req.cert_path, order.fullchain_pem.encode(), 0o644)


def _load_account_key(state_dir: Path):
    import josepy as jose
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    path = state_dir / ACCOUNT_KEY_FILE
    if path.exists():
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    else:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        write_atomic(
            path,
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ),
            0o600,
        )
    return jose.JWKRSA(key=jose.ComparableRSAKey(key))


def _client_for(req: IssueRequest):
    """A ClientV2 for the stored account, registering one on first use (or
    when the directory changed, e.g. staging ↔ production)."""
    from urllib.parse import urlparse

    from acme import client, messages

    account_key = _load_account_key(req.state_dir)
    reg_path = req.state_dir / REGISTRATION_FILE
    regr = None
    if reg_path.exists():
        regr = messages.RegistrationResource.json_loads(reg_path.read_text(encoding="utf-8"))
        if urlparse(regr.uri)[:2] != urlparse(req.directory_url)[:2]:
            regr = None

    net = client.ClientNetwork(account_key, account=regr, user_agent=USER_AGENT)
    directory = client.ClientV2.get_directory(url=req.directory_url, net=net)
    acme = client.ClientV2(directory=directory, net=net)
    if regr is None:
        regr = acme.new_account(
            messages.NewRegistration.from_data(email=req.email, terms_of_service_agreed=True)
        )
        write_atomic(reg_path, regr.json_dumps_pretty().encode(), 0o600)
    return acme, account_key


# ---------------------------------------------------------------------------
# Persistent state (failures, last error) — read/written in the executor


def load_state(state_dir: Path) -> dict[str, Any]:
    try:
        return json.loads((state_dir / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(state_dir: Path, state: dict[str, Any]) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    write_atomic(state_dir / STATE_FILE, json.dumps(state).encode(), 0o600)


def renewal_status(state_dir: Path) -> dict[str, Any]:
    """What the diagnostics report carries about renewal (no secrets)."""
    state = load_state(state_dir)
    return {
        "managed_by": "integration",
        "failures": int(state.get("failures") or 0),
        "last_error": state.get("last_error"),
        "last_attempt": state.get("last_attempt"),
        "last_success": state.get("last_success"),
    }


# ---------------------------------------------------------------------------
# Home Assistant side


async def async_maybe_renew(hass, *, acme_path: str, backend_url: str, home_token: str) -> dict[str, Any]:
    """One pass from the stats tick: renew if the certificate needs it and
    the backoff allows. Returns a small summary for logging and tests."""
    from . import nestfi_access as nestfi

    core = nestfi.read_nestfi(nestfi.entry_options(hass)).get("access_core") or ""
    domains = nestfi.cert_domains_from_core(core)
    if not domains or not acme_path or not backend_url or not home_token:
        return {"action": "skipped", "reason": "not_ready"}

    state_dir = Path(hass.config.path(".storage", STATE_DIRNAME))
    cert_path = nestfi.CERT_DIR / nestfi.CERTFILE
    key_path = nestfi.CERT_DIR / nestfi.KEYFILE

    def _read() -> tuple[bytes | None, dict[str, Any]]:
        state = load_state(state_dir)
        try:
            return cert_path.read_bytes(), state
        except OSError:
            return None, state

    cert_pem, state = await hass.async_add_executor_job(_read)
    now = datetime.now(timezone.utc)
    reason = renewal_reason(cert_pem, domains, now)
    days = days_remaining(cert_pem, now)

    if reason is None:
        _sync_repair_issue(hass, days=days, error=None)
        return {"action": "none", "days_remaining": days}

    failures = int(state.get("failures") or 0)
    last_attempt = float(state.get("last_attempt_ts") or 0)
    if failures and time.time() - last_attempt < backoff_seconds(failures):
        _sync_repair_issue(hass, days=days, error=state.get("last_error"))
        return {"action": "backoff", "reason": reason, "failures": failures}

    request = IssueRequest(
        domains=domains,
        email=nestfi.DEFAULT_LE_EMAIL,
        directory_url=LE_DIRECTORY,
        state_dir=state_dir,
        cert_path=cert_path,
        key_path=key_path,
    )
    try:
        broker = ChallengeBroker(backend_url, home_token, acme_path)
    except ValueError:
        _LOGGER.error(
            "Finest: the certificate was not renewed because the cloud address "
            "saved for this home is not a plain https address. Check it in the "
            "Finest panel."
        )
        return {"action": "skipped", "reason": "bad_backend_url"}

    def _issue() -> str | None:
        try:
            issue_certificate(request, broker)
            return None
        except CertError as err:
            return str(err)
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("Finest: unexpected error renewing the certificate")
            return f"unexpected error: {err}"

    _LOGGER.info("Finest: renewing the certificate (%s)", reason)
    error = await hass.async_add_executor_job(_issue)
    stamp = now.isoformat().replace("+00:00", "Z")
    state.update(last_attempt=stamp, last_attempt_ts=time.time())
    if error is None:
        state.update(failures=0, last_error=None, last_success=stamp)
        _LOGGER.info("Finest: certificate renewed for %s", ", ".join(domains))
    else:
        state.update(failures=failures + 1, last_error=error)
        _LOGGER.warning("Finest: certificate renewal failed (%s): %s", reason, error)
    await hass.async_add_executor_job(save_state, state_dir, state)

    if error is None:
        new_pem = await hass.async_add_executor_job(cert_path.read_bytes)
        days = days_remaining(new_pem, datetime.now(timezone.utc))
        try:
            from homeassistant.helpers.dispatcher import async_dispatcher_send

            async_dispatcher_send(hass, SIGNAL_CERTIFICATE_RENEWED)
        except Exception:  # noqa: BLE001 - tests without HA; the 12-hour check catches up
            _LOGGER.debug("Finest: could not announce the renewed certificate", exc_info=True)
    _sync_repair_issue(hass, days=days, error=error)
    return {"action": "renewed" if error is None else "failed", "reason": reason, "error": error}


def _sync_repair_issue(hass, *, days: int | None, error: str | None) -> None:
    """One repair issue for the certificate: open while renewal is failing or
    expiry is near, gone once it is healthy again."""
    try:
        from homeassistant.helpers import issue_registry as ir
    except Exception:  # noqa: BLE001 - tests without HA
        return
    try:
        near = days is not None and days <= EXPIRY_ALERT_DAYS
        if not error and not near:
            ir.async_delete_issue(hass, DOMAIN, "nestfi_certificate")
            return
        expired = days is not None and days < 0
        ir.async_create_issue(
            hass,
            DOMAIN,
            "nestfi_certificate",
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR if (expired or (days is not None and days <= 7)) else ir.IssueSeverity.WARNING,
            translation_key="nestfi_certificate_expired" if expired else "nestfi_certificate",
            translation_placeholders={
                "days": str(abs(days)) if days is not None else "?",
                "error": error or "no renewal attempt has failed yet",
            },
        )
    except Exception:  # noqa: BLE001 - repairs are best effort
        _LOGGER.debug("Finest: certificate repair issue update failed", exc_info=True)
