"""Nestfi access hostnames (e-/i- under .ui.nestfi.rs) stored in Finest global config."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime, timezone
from ipaddress import ip_address
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

FINEST_DOMAIN = "finest_app"

CONF_ACCESS_CORE = "access_core"
CONF_REMOTE_URL = "nestfi_remote_url"
CONF_LOCAL_URL = "nestfi_local_url"
CONF_WAN_IP = "nestfi_wan_ip"

_CORE_RE = re.compile(r"^[a-z0-9]{16,64}$")


def normalize_lan_ssids(raw_values) -> list[str]:
    """The home Wi-Fi names (options ``lan_ssids``) on which the app goes local.

    Trimmed, blanks dropped, duplicates removed ignoring case (the first
    spelling stays). Anything but a list is no SSIDs.
    """
    if not isinstance(raw_values, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_values:
        value = str(item or "").strip()
        if not value:
            continue
        folded = value.casefold()
        if folded in seen:
            continue
        seen.add(folded)
        out.append(value)
    return out


def normalize_core(raw: str | None) -> str:
    core = str(raw or "").strip().lower()
    if not _CORE_RE.match(core):
        return ""
    return core


def is_core_replacement(current: str | None, incoming: str | None) -> bool:
    """True when applying ``incoming`` would replace a different, live core.

    A home's ``core`` is its identity: it names the e-/i-/t- hostnames, the
    certificate SANs, and the WebAuthn user-handle salt.
    The account service is supposed to hand back the same one forever, but it
    has handed back a fresh one before (a DNS outage made every provisioning
    attempt fail, and the pre-2026.8 backend only persisted a core *after*
    successful provisioning, so each retry minted another). Callers use this
    to refuse such a swap instead of silently re-homing the appliance.

    First provisioning (no current core) and a repeat of the same core both
    return False -- only a genuine replacement is flagged.
    """
    cur = normalize_core(current)
    inc = normalize_core(incoming)
    return bool(cur and inc and cur != inc)


def normalize_public_ipv4(raw: str | None) -> str:
    """Return a globally routable IPv4 string, or '' if missing/invalid/private."""
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        addr = ip_address(text)
    except ValueError:
        return ""
    if addr.version != 4 or not addr.is_global:
        return ""
    return str(addr)


def urls_from_core(core: str) -> tuple[str, str]:
    c = normalize_core(core)
    if not c:
        return "", ""
    return (
        f"https://e-{c}.ui.nestfi.rs",
        f"https://i-{c}.ui.nestfi.rs",
    )


def cert_domains_from_core(core: str) -> list[str]:
    """All SANs the certificate must cover.

    Triple SAN: e-/i- (HTTP) plus t- (TURNS-only; never in the HTTP router).
    """
    c = normalize_core(core)
    if not c:
        return []
    return [f"e-{c}.ui.nestfi.rs", f"i-{c}.ui.nestfi.rs", f"t-{c}.ui.nestfi.rs"]


def proxy_domains_from_core(core: str) -> list[str]:
    """Hostnames the HTTP router answers for — e-/i- only, never t-."""
    c = normalize_core(core)
    if not c:
        return []
    return [f"e-{c}.ui.nestfi.rs", f"i-{c}.ui.nestfi.rs"]


def turn_domain_from_core(core: str) -> str:
    """The TURNS-only SAN. Not served by any HTTP route."""
    c = normalize_core(core)
    if not c:
        return ""
    return f"t-{c}.ui.nestfi.rs"


# Back-compat name — historically returned the dual-SAN set; now aliases the
# full (triple) cert SAN list, since that is what feeds Let's Encrypt / the
# WS "domains" response. Callers that specifically need the HTTP-router-only
# list (e.g. the Traefik add-on's `domains` option) must use
# proxy_domains_from_core instead.
domains_from_core = cert_domains_from_core


DEFAULT_LE_EMAIL = "ops@finest.rs"
CERTFILE = "fullchain.pem"
KEYFILE = "privkey.pem"
DEFAULT_HSTS = "max-age=31536000; includeSubDomains"
SSL_DIR = Path("/ssl")
#: Where the integration's cert manager keeps the certificate. /ssl is
#: read-only inside the Home Assistant container; the Traefik add-on (which
#: may write /ssl) copies the pair from here into /ssl for itself and Coturn.
CERT_DIR = Path("/share/finest/cert")

def collect_nestfi_ssl_cert_status(
    *,
    cert_path: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read nestfi LE fullchain and report days until notAfter.

    Returns ``available: false`` when the PEM is missing/unreadable so the
    stats backend can leave existing alerts alone (same pattern as HA backup).
    """
    path = cert_path or (SSL_DIR / CERTFILE)
    result: dict[str, Any] = {
        "available": False,
        "path": str(path),
        "certfile": CERTFILE,
        "not_after": None,
        "days_remaining": None,
        "domains": [],
        "error": None,
    }
    try:
        if not path.is_file():
            result["error"] = "missing"
            return result
        pem = path.read_bytes()
        from cryptography import x509
        from cryptography.hazmat.backends import default_backend

        cert = x509.load_pem_x509_certificate(pem, default_backend())
        # cryptography ≥42 uses timezone-aware attrs; support older ones too.
        not_after = getattr(cert, "not_valid_after_utc", None)
        if not_after is None:
            not_after = cert.not_valid_after.replace(tzinfo=timezone.utc)
        elif not_after.tzinfo is None:
            not_after = not_after.replace(tzinfo=timezone.utc)

        domains: list[str] = []
        try:
            san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
            domains = list(san.value.get_values_for_type(x509.DNSName))
        except Exception:  # noqa: BLE001
            cn = cert.subject.get_attributes_for_oid(x509.oid.NameOID.COMMON_NAME)
            if cn:
                domains = [str(cn[0].value)]

        now_utc = now or datetime.now(timezone.utc)
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)
        remaining = not_after - now_utc
        days = int(remaining.total_seconds() // 86400)
        result.update(
            {
                "available": True,
                "not_after": not_after.isoformat().replace("+00:00", "Z"),
                "days_remaining": days,
                "domains": domains,
                "error": None,
            }
        )
        return result
    except Exception as err:  # noqa: BLE001
        result["error"] = str(err)
        return result


def cert_status_has_turn_domain(cert_status: dict[str, Any], turn_domain: str) -> bool:
    """True if the currently-installed cert's SANs already cover turn_domain.

    Used to gate coturn's use_tls (go2rtc_coturn.coturn_addon_options) so it
    doesn't try to serve TLS with a cert that doesn't have the t- SAN yet —
    e.g. between provisioning and the first successful ACME issuance.
    """
    if not turn_domain:
        return False
    if not cert_status.get("available"):
        return False
    domains = cert_status.get("domains") or []
    return turn_domain in domains


def traefik_options_from_form(fields: dict[str, Any]) -> dict[str, Any]:
    """Build addons/traefik options for a home whose certificate the
    integration issues (cert_manager.py) and Traefik serves from /ssl.

    `domains` is the HTTP-router set (e-/i- only); `turn_domain` carries the
    t- name so the add-on's TURNS passthrough knows it — routing itself is a
    separate toggle owned by go2rtc_coturn.apply_webrtc_turn_settings.

    Callers merge these into the add-on's saved options.
    """
    core = normalize_core(fields.get("access_core"))
    hsts = fields.get("hsts")
    if hsts is None:
        hsts = DEFAULT_HSTS
    return {
        "domains": proxy_domains_from_core(core),
        "turn_domain": turn_domain_from_core(core),
        # turn_domains (routing) is intentionally NOT set here — that's an
        # independent toggle owned by go2rtc_coturn.apply_webrtc_turn_settings.
        "certfile": CERTFILE,
        "keyfile": KEYFILE,
        "hsts": str(hsts),
    }


def validate_access_form(fields: dict[str, Any]) -> str | None:
    core = normalize_core(fields.get("access_core"))
    if not core:
        return "Enter the access code (16 to 64 lowercase letters and digits)."
    return None


def normalize_https_url(raw: str | None) -> str:
    text = str(raw or "").strip().rstrip("/")
    if not text:
        return ""
    if "://" not in text:
        text = f"https://{text}"
    parsed = urlparse(text)
    if parsed.scheme != "https" or not parsed.netloc:
        return ""
    return f"https://{parsed.netloc}{parsed.path}".rstrip("/")


# Parent RP ID for all nestfi homes — matches apex AASA wildcards + global assetlinks.
NESTFI_PARENT_RP_ID = "ui.nestfi.rs"


def rp_id_from_remote_url(remote_url: str) -> str:
    """WebAuthn RP ID for a remote URL.

    Nestfi e-/i- hosts use the parent ``ui.nestfi.rs`` so Android DAL and Apple
    associated-domain wildcards are validated once at the apex.
    """
    parsed = urlparse(normalize_https_url(remote_url) or remote_url)
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return ""
    if host == NESTFI_PARENT_RP_ID or host.endswith(f".{NESTFI_PARENT_RP_ID}"):
        return NESTFI_PARENT_RP_ID
    return host


def entry_options(hass, domain: str = FINEST_DOMAIN) -> dict:
    """Options of the first Finest config entry — where nestfi access lives.

    ``access_core`` / ``nestfi_remote_url`` / ``nestfi_local_url`` are written
    to the **config entry options** by ``ws_nestfi.async_apply_nestfi_access``,
    never to the ``__global__`` Finest config store. Anything asking "is
    nestfi access configured?" must feed *this* mapping to :func:`read_nestfi`;
    passing the global entry instead reports "not configured" forever, which
    is what made the stats scheduler re-provision every home on every tick.

    Defined here, in the module with no Home Assistant imports, so callers
    that cannot import ``config_flow``/``ws_auth`` can still reach it.
    """
    try:
        entries = hass.config_entries.async_entries(domain)
    except Exception:  # noqa: BLE001 - no entries registry yet / not loaded
        return {}
    opts = getattr(entries[0], "options", None) if entries else None
    return dict(opts) if isinstance(opts, Mapping) else {}


def read_nestfi(global_entry: dict | None) -> dict[str, Any]:
    entry = global_entry if isinstance(global_entry, dict) else {}
    core = normalize_core(entry.get(CONF_ACCESS_CORE))
    remote = normalize_https_url(entry.get(CONF_REMOTE_URL))
    local = normalize_https_url(entry.get(CONF_LOCAL_URL))
    if core and (not remote or not local):
        derived_remote, derived_local = urls_from_core(core)
        remote = remote or derived_remote
        local = local or derived_local
    return {
        "access_core": core,
        "remote_url": remote,
        "local_url": local,
        "wan_ip": normalize_public_ipv4(entry.get(CONF_WAN_IP)),
        "rp_id": rp_id_from_remote_url(remote) if remote else "",
        "configured": bool(remote and local),
    }


def checklist(nestfi: dict[str, Any], *, installation: bool = True) -> list[dict[str, str]]:
    """Operator checklist for nestfi bring-up.

    Provisioning itself (the core and its DNS records) is fully automatic now —
    the account service brokers it on the home's first stats report;
    there is no manual/CLI provisioning
    step to run.

    Only an installation has these steps (its Traefik add-on, the installer's
    ``i-`` record, the installer's access core). An own home
    (``installation=False``, install_mode.is_appliance false) gets an empty
    list: none of them is true for it, and the owner's remote access is
    chosen on the Finest Remote card instead. The app does not read the list.
    """
    if not installation:
        return []
    return [
        {
            "id": "cloud",
            "title": "Configure Stats backend (Access tab)",
            "detail": "Remote access sets itself up automatically once this home can reach Finest",
        },
        {
            "id": "traefik",
            "title": "Configure and start the Traefik add-on",
            "detail": (
                "Traefik gets its own certificates, so no separate Let's Encrypt "
                "add-on is needed. Certificates are stored in /ssl on this home only."
            ),
        },
        {
            "id": "unifi",
            "title": "UniFi local A record for i-{core}.ui.nestfi.rs, pointing to the LAN proxy IP",
            "detail": nestfi.get("local_url") or "",
        },
        {
            "id": "renew",
            "title": "Nothing to schedule. Traefik renews certificates on its own",
            "detail": "certdump restarts Coturn automatically whenever a new cert lands",
        },
        {
            "id": "webauthn",
            "title": "Confirm apex /.well-known serves this app, then enroll a passkey",
            "detail": "Served by the nestfi-wellknown apex service, not by this host",
        },
    ]
