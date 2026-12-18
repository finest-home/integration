"""The certificate for a home's Finest address, ``e-<core>.ui.nestfi.rs``.

The home ends the phone's TLS itself, through Finest's tunnel (Finest Remote)
or on its own port (an own home's Finest Direct, direct.py), so it needs a
certificate for its remote name, and the key never leaves it. It is the same
certificate in both modes: a change of mode never issues one. This issues one with the integration's own
ACME client (``cert_manager.issue_certificate``): DNS-01, the challenge posted
over HTTPS to the Finest service, which writes the record. One name, never
changed while the home keeps its core, so renewals do not count against Let's
Encrypt's weekly limit for new certificates.

Everything lives in Home Assistant's own ``.storage/finest_proxy/``
(``fullchain.pem``, ``privkey.pem`` with mode 0600, and the ACME account in
``acme/``), so it works on Home Assistant OS, Container and Core alike: no
``/share``, no ``/ssl``, no add-on. It has its own renewal timer and its own
repair issue; the installation's certificate (``cert_manager.async_maybe_renew``,
``/share/finest/cert``) is a different thing and untouched.

New certificates are rationed by the Finest service (Let's Encrypt allows 50 a
week for the whole of ``nestfi.rs``). When the week's share is used up, the
challenge is answered with 429 ``new_certificate_budget`` and a time; that is
a wait, not a failure: the home shows when its address will be ready and tries
again then, with no repair issue.

A Finest installation issues nothing here (``InstallationCertificate``): it
already has a certificate for ``e-``, ``i-`` and ``t-<core>``, issued and
renewed by ``cert_manager.async_maybe_renew`` into ``/share/finest/cert`` and
served on the LAN by the Traefik add-on. Finest Remote only reads that pair,
so switching it on is not a new certificate at Let's Encrypt, and nothing is
written to ``.storage/finest_proxy/``.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .. import cert_manager
from .. import nestfi_access as nestfi

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"
STORAGE_DIRNAME = "finest_proxy"
CERT_FILE = "fullchain.pem"
KEY_FILE = "privkey.pem"
ACME_DIRNAME = "acme"

REPAIR_CERTIFICATE = "finest_proxy_certificate"
REPAIR_ACME_MISSING = "finest_proxy_acme_missing"

#: How often the certificate is looked at, failures or not.
CHECK_INTERVAL = timedelta(hours=12)
#: The longest and shortest a budget wait is believed.
_BUDGET_MIN_S = 60
_BUDGET_MAX_S = 8 * 24 * 3600
_BUDGET_DEFAULT_S = 3600


class BudgetWait(cert_manager.CertError):
    """The Finest service has issued this week's new certificates; try at ``retry_at``."""

    def __init__(self, retry_at: datetime, message: str = "") -> None:
        super().__init__(message or f"new certificates are rationed; ready after {retry_at.isoformat()}")
        self.retry_at = retry_at


def remote_name(core: str) -> str:
    c = nestfi.normalize_core(core)
    return f"e-{c}.ui.nestfi.rs" if c else ""


def retry_at_from_answer(headers: Any, body: Any, now: datetime) -> datetime:
    """When a 429 ``new_certificate_budget`` says to come back.

    ``retry_at`` in the body first, then ``Retry-After`` (seconds), else an
    hour; never sooner than a minute, never later than eight days."""
    when: datetime | None = None
    raw = body.get("retry_at") if isinstance(body, dict) else None
    if isinstance(raw, str) and raw.strip():
        try:
            when = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
        except ValueError:
            when = None
    if when is None:
        try:
            seconds = int(str((headers or {}).get("Retry-After") or "").strip())
            when = now + timedelta(seconds=seconds)
        except (TypeError, ValueError):
            when = now + timedelta(seconds=_BUDGET_DEFAULT_S)
    earliest = now + timedelta(seconds=_BUDGET_MIN_S)
    latest = now + timedelta(seconds=_BUDGET_MAX_S)
    return min(max(when, earliest), latest)


class ProxyChallengeBroker(cert_manager.ChallengeBroker):
    """The installation's broker, reading the budget answer as a wait."""

    def present(self, fqdn: str, value: str) -> None:
        try:
            resp = self._call("present", fqdn, value)
        except Exception as err:  # noqa: BLE001
            raise cert_manager.CertError(
                f"could not reach the Finest service to publish the challenge: {err}"
            ) from err
        if resp.status_code == 429:
            try:
                body = resp.json()
            except Exception:  # noqa: BLE001
                body = {}
            if isinstance(body, dict) and body.get("error") == "new_certificate_budget":
                retry_at = retry_at_from_answer(
                    getattr(resp, "headers", {}), body, datetime.now(timezone.utc)
                )
                raise BudgetWait(retry_at, str(body.get("message") or ""))
        if resp.status_code != 200:
            raise cert_manager.CertError(
                f"the Finest service refused the challenge for {fqdn} "
                f"(HTTP {resp.status_code}: {cert_manager._error_text(resp)})"  # noqa: SLF001
            )


@dataclass
class Paths:
    base: Path

    @property
    def cert(self) -> Path:
        return self.base / CERT_FILE

    @property
    def key(self) -> Path:
        return self.base / KEY_FILE

    @property
    def acme(self) -> Path:
        return self.base / ACME_DIRNAME


def paths_for(hass) -> Paths:
    return Paths(Path(hass.config.path(".storage", STORAGE_DIRNAME)))


def read_certificate(paths: Paths, core: str, now: datetime) -> dict[str, Any]:
    """What is on disk for ``core`` (blocking). ``usable`` means it names
    this core and can be loaded; it may still be close to expiry."""
    name = remote_name(core)
    try:
        pem = paths.cert.read_bytes()
    except OSError:
        pem = None
    reason = cert_manager.renewal_reason(pem, [name], now) if name else "missing"
    info: dict[str, Any] = {
        "present": pem is not None,
        "usable": bool(pem) and reason not in ("missing", "unreadable", "domains_changed") and paths.key.exists(),
        "renew_reason": reason,
        "not_after": None,
        "days_remaining": cert_manager.days_remaining(pem, now),
    }
    if pem:
        try:
            from cryptography import x509  # noqa: PLC0415

            info["not_after"] = (
                x509.load_pem_x509_certificate(pem)
                .not_valid_after_utc.isoformat()
                .replace("+00:00", "Z")
            )
        except ValueError:
            pass
    return info


def acme_available() -> bool:
    """Whether ``acme`` and ``josepy`` can be imported (blocking: imports).

    Home Assistant ships them as dependencies of one of its own components; a
    hand-made Core install may not have them."""
    import importlib  # noqa: PLC0415

    try:
        importlib.import_module("acme.client")
        importlib.import_module("josepy")
    except Exception:  # noqa: BLE001
        return False
    return True


class ProxyCertificate:
    """Issues and renews the ``e-`` certificate; remembers failures and waits."""

    def __init__(
        self,
        hass,
        *,
        issue: Callable[..., None] | None = None,
        post: Callable[..., Any] | None = None,
    ) -> None:
        self.hass = hass
        self.paths = paths_for(hass)
        self._issue = issue or cert_manager.issue_certificate
        self._post = post  # tests; requests.post otherwise
        self.state: dict[str, Any] = {}
        self.info: dict[str, Any] = {}
        self.acme_missing = False

    # ---------------------------------------------------------------- reading

    async def async_read(self, core: str) -> dict[str, Any]:
        paths = self.paths

        def _read() -> tuple[dict[str, Any], dict[str, Any]]:
            return (
                read_certificate(paths, core, datetime.now(timezone.utc)),
                cert_manager.load_state(paths.acme),
            )

        self.info, self.state = await self.hass.async_add_executor_job(_read)
        return self.info

    async def async_context(self, core: str):
        """The inner TLS context for ``core``'s certificate, or None."""
        from .tls_server import server_context  # noqa: PLC0415

        info = await self.async_read(core)
        if not info.get("usable"):
            return None
        try:
            return await self.hass.async_add_executor_job(
                server_context, str(self.paths.cert), str(self.paths.key)
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Finest Remote: the certificate could not be loaded: %s", err)
            return None

    def budget_retry_at(self) -> datetime | None:
        raw = self.state.get("budget_retry_at")
        if not isinstance(raw, str):
            return None
        try:
            when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        return when if when > datetime.now(timezone.utc) else None

    def status(self) -> dict[str, Any]:
        budget = self.budget_retry_at()
        return {
            "present": bool(self.info.get("usable")),
            "not_after": self.info.get("not_after"),
            "days_remaining": self.info.get("days_remaining"),
            "failures": int(self.state.get("failures") or 0),
            "last_error": self.state.get("last_error"),
            "last_success": self.state.get("last_success"),
            "budget_retry_at": _iso(budget) if budget else None,
            "acme_missing": self.acme_missing,
        }

    # ---------------------------------------------------------------- issuing

    async def async_maybe_issue(
        self, core: str, *, backend_url: str, home_token: str, acme_path: str
    ) -> dict[str, Any]:
        """Issue or renew when needed and allowed. Returns what happened:
        ``none``, ``issued``, ``failed``, ``backoff``, ``budget`` or ``skipped``."""
        name = remote_name(core)
        if not name or not backend_url or not home_token:
            return {"action": "skipped", "reason": "not_ready"}
        info = await self.async_read(core)
        reason = info.get("renew_reason")
        if reason is None:
            self._sync_repair(core, days=info.get("days_remaining"), error=None)
            return {"action": "none", "days_remaining": info.get("days_remaining")}

        available = await self.hass.async_add_executor_job(acme_available)
        self.acme_missing = not available
        self._sync_acme_repair(missing=not available)
        if not available:
            return {"action": "skipped", "reason": "acme_missing"}

        state = dict(self.state)
        budget = self.budget_retry_at()
        if budget is not None:
            return {"action": "budget", "retry_at": _iso(budget)}
        failures = int(state.get("failures") or 0)
        last_attempt = float(state.get("last_attempt_ts") or 0)
        if failures and time.time() - last_attempt < cert_manager.backoff_seconds(failures):
            self._sync_repair(core, days=info.get("days_remaining"), error=state.get("last_error"))
            return {"action": "backoff", "failures": failures}

        try:
            broker = ProxyChallengeBroker(
                backend_url,
                home_token,
                acme_path or cert_manager.DEFAULT_ACME_PATH,
                post=self._post,
            )
        except ValueError:
            _LOGGER.error(
                "Finest Remote: no certificate was requested because the Finest "
                "server address saved for this home is not a plain https address"
            )
            return {"action": "skipped", "reason": "bad_backend_url"}

        request = cert_manager.IssueRequest(
            domains=[name],
            email=nestfi.DEFAULT_LE_EMAIL,
            directory_url=cert_manager.LE_DIRECTORY,
            state_dir=self.paths.acme,
            cert_path=self.paths.cert,
            key_path=self.paths.key,
        )
        issue = self._issue

        def _run() -> tuple[str | None, datetime | None]:
            try:
                issue(request, broker)
                return None, None
            except BudgetWait as wait:
                return str(wait), wait.retry_at
            except cert_manager.CertError as err:
                return str(err), None
            except Exception as err:  # noqa: BLE001
                _LOGGER.exception("Finest Remote: unexpected error issuing the certificate")
                return f"unexpected error: {err}", None

        _LOGGER.info("Finest Remote: requesting the certificate for %s (%s)", name, reason)
        error, budget_at = await self.hass.async_add_executor_job(_run)
        now = datetime.now(timezone.utc)
        stamp = _iso(now)
        state.update(last_attempt=stamp, last_attempt_ts=time.time())
        if budget_at is not None:
            # A wait, not a failure: no failure count, no repair issue.
            state.update(budget_retry_at=_iso(budget_at), last_error=None)
            _LOGGER.info(
                "Finest Remote: new certificates are rationed this week; this home's "
                "address will be ready after %s, and Finest tries again then",
                _iso(budget_at),
            )
        elif error is None:
            state.update(failures=0, last_error=None, last_success=stamp, budget_retry_at=None)
            _LOGGER.info("Finest Remote: certificate ready for %s", name)
        else:
            state.update(failures=failures + 1, last_error=error, budget_retry_at=None)
            _LOGGER.warning("Finest Remote: the certificate could not be issued (%s): %s", reason, error)
        paths = self.paths
        await self.hass.async_add_executor_job(cert_manager.save_state, paths.acme, state)
        self.state = state
        info = await self.async_read(core)
        if budget_at is not None:
            self._sync_repair(core, days=info.get("days_remaining"), error=None)
            return {"action": "budget", "retry_at": _iso(budget_at)}
        self._sync_repair(core, days=info.get("days_remaining"), error=error)
        return {"action": "issued" if error is None else "failed", "reason": reason, "error": error}

    # ---------------------------------------------------------------- repairs

    def _sync_repair(self, core: str, *, days: int | None, error: str | None) -> None:
        """Open while issuing or renewing fails, or the certificate is close
        to expiry; gone when healthy. Never for a budget wait."""
        try:
            from homeassistant.helpers import issue_registry as ir  # noqa: PLC0415
        except Exception:  # noqa: BLE001
            return
        try:
            near = days is not None and days <= cert_manager.EXPIRY_ALERT_DAYS
            if not error and not near:
                ir.async_delete_issue(self.hass, DOMAIN, REPAIR_CERTIFICATE)
                return
            expired = days is not None and days < 0
            if days is None:
                when = "could not be issued yet"
            elif expired:
                when = f"expired {abs(days)} days ago"
            else:
                when = f"expires in {days} days"
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                REPAIR_CERTIFICATE,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR
                if (expired or days is None or days <= 7)
                else ir.IssueSeverity.WARNING,
                translation_key=REPAIR_CERTIFICATE,
                translation_placeholders={
                    "address": remote_name(core),
                    "when": when,
                    "error": error or "no attempt has failed yet",
                },
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Finest Remote: certificate repair issue update failed", exc_info=True)

    def _sync_acme_repair(self, *, missing: bool) -> None:
        try:
            from homeassistant.helpers import issue_registry as ir  # noqa: PLC0415
        except Exception:  # noqa: BLE001
            return
        try:
            if not missing:
                ir.async_delete_issue(self.hass, DOMAIN, REPAIR_ACME_MISSING)
                return
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                REPAIR_ACME_MISSING,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key=REPAIR_ACME_MISSING,
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Finest Remote: acme repair issue update failed", exc_info=True)

    def clear_repairs(self) -> None:
        try:
            from homeassistant.helpers import issue_registry as ir  # noqa: PLC0415

            ir.async_delete_issue(self.hass, DOMAIN, REPAIR_CERTIFICATE)
            ir.async_delete_issue(self.hass, DOMAIN, REPAIR_ACME_MISSING)
        except Exception:  # noqa: BLE001
            pass


def _san_names(pem: bytes) -> set[str]:
    from cryptography import x509  # noqa: PLC0415

    cert = x509.load_pem_x509_certificate(pem)
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    except x509.ExtensionNotFound:
        return set()
    return {name.lower() for name in san.value.get_values_for_type(x509.DNSName)}


def read_installation_certificate(cert_path: Path, key_path: Path, core: str, now: datetime) -> dict[str, Any]:
    """The installation's certificate as Finest Remote sees it (blocking).
    ``usable``: it loads, names ``e-<core>`` among its names and its key is
    there. ``fingerprint`` tells a renewed certificate from the loaded one."""
    import hashlib  # noqa: PLC0415

    name = remote_name(core)
    try:
        pem = cert_path.read_bytes()
    except OSError:
        pem = None
    info: dict[str, Any] = {
        "present": pem is not None,
        "usable": False,
        "renew_reason": None,
        "not_after": None,
        "days_remaining": cert_manager.days_remaining(pem, now),
        "fingerprint": hashlib.sha256(pem).hexdigest() if pem else None,
    }
    if not pem or not name:
        return info
    try:
        from cryptography import x509  # noqa: PLC0415

        info["not_after"] = (
            x509.load_pem_x509_certificate(pem)
            .not_valid_after_utc.isoformat()
            .replace("+00:00", "Z")
        )
        names = _san_names(pem)
    except ValueError:
        return info
    info["usable"] = name in names and key_path.exists()
    return info


class InstallationCertificate:
    """A Finest installation's own certificate for Finest Remote's inner TLS.

    Read only. The pair in ``/share/finest/cert`` (``nestfi_access.CERT_DIR``)
    covers ``e-``, ``i-`` and ``t-<core>``; ``cert_manager.async_maybe_renew``
    issues and renews it, owns its repair issue (``nestfi_certificate``) and
    its state in ``.storage/finest_acme``. Same interface as
    ``ProxyCertificate`` for the manager: ``async_maybe_issue`` never issues,
    it answers ``issued`` when the pair on disk is newer than the one loaded,
    so the manager hot-swaps the inner context (new phones get the new one,
    streams already running keep theirs)."""

    def __init__(self, hass, *, cert_dir: Path | None = None, state_dir: Path | None = None) -> None:
        self.hass = hass
        base = Path(cert_dir) if cert_dir is not None else nestfi.CERT_DIR
        self.cert_path = base / nestfi.CERTFILE
        self.key_path = base / nestfi.KEYFILE
        self._state_dir = state_dir
        self.state: dict[str, Any] = {}
        self.info: dict[str, Any] = {}
        self.acme_missing = False
        #: Fingerprint of the certificate in the current inner context.
        self.loaded_fingerprint: str | None = None

    def _state_path(self) -> Path:
        if self._state_dir is not None:
            return Path(self._state_dir)
        return Path(self.hass.config.path(".storage", cert_manager.STATE_DIRNAME))

    async def async_read(self, core: str) -> dict[str, Any]:
        cert_path, key_path, state_dir = self.cert_path, self.key_path, self._state_path()

        def _read() -> tuple[dict[str, Any], dict[str, Any]]:
            return (
                read_installation_certificate(cert_path, key_path, core, datetime.now(timezone.utc)),
                cert_manager.load_state(state_dir),
            )

        self.info, self.state = await self.hass.async_add_executor_job(_read)
        return self.info

    async def async_context(self, core: str):
        from .tls_server import server_context  # noqa: PLC0415

        info = await self.async_read(core)
        if not info.get("usable"):
            return None
        try:
            ctx = await self.hass.async_add_executor_job(
                server_context, str(self.cert_path), str(self.key_path)
            )
        except Exception as err:  # noqa: BLE001 - e.g. read between the key and the certificate
            _LOGGER.warning("Finest Remote: this home's certificate could not be loaded: %s", err)
            return None
        self.loaded_fingerprint = info.get("fingerprint")
        return ctx

    def budget_retry_at(self) -> datetime | None:
        return None  # renewals are never rationed

    def status(self) -> dict[str, Any]:
        return {
            "present": bool(self.info.get("usable")),
            "not_after": self.info.get("not_after"),
            "days_remaining": self.info.get("days_remaining"),
            "failures": int(self.state.get("failures") or 0),
            "last_error": self.state.get("last_error"),
            "last_success": self.state.get("last_success"),
            "budget_retry_at": None,
            "acme_missing": False,
        }

    async def async_maybe_issue(self, core: str, **_ignored) -> dict[str, Any]:
        """Nothing is issued: ``issued`` when a renewed pair is waiting to be
        loaded, else ``none``."""
        info = await self.async_read(core)
        if info.get("usable") and info.get("fingerprint") != self.loaded_fingerprint:
            return {"action": "issued", "reason": "renewed"}
        return {"action": "none", "days_remaining": info.get("days_remaining")}

    def clear_repairs(self) -> None:
        """The certificate's repair issue is cert_manager's; nothing to clear."""


def _iso(when: datetime | None) -> str | None:
    if when is None:
        return None
    return when.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

