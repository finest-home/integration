"""Integrator stats backend connection settings stored in Finest global config."""

from __future__ import annotations

import re

from . import config_storage as fcfg

DEFAULT_STATS_REPORT_INTERVAL_MIN = 15
DEFAULT_STATS_BACKEND_URL = "https://analytics.finest.rs"

CONF_STATS_ENABLED = "stats_enabled"
CONF_STATS_BACKEND_URL = "stats_backend_url"
CONF_STATS_HOME_TOKEN = "stats_home_token"
CONF_STATS_REPORT_INTERVAL_MIN = "stats_report_interval_min"
# Own homes: what the owner agreed to
# share. Basic is the heartbeat (versions, uptime, backup flags); diagnostics
# adds disk, entity counts, Wi-Fi names, LAN DNS and SSL. Diagnostics implies
# basic. User inventory is never sent from an own home. Appliances
# ignore both and report under the service contract when stats are enabled.
CONF_TELEMETRY_BASIC = "telemetry_basic"
CONF_TELEMETRY_DIAGNOSTICS = "telemetry_diagnostics"

CONF_STATS_SETTINGS = "stats_settings"
_DOMAIN = "finest_app"


def default_stats_options() -> dict:
    return {
        CONF_STATS_ENABLED: False,
        CONF_STATS_BACKEND_URL: DEFAULT_STATS_BACKEND_URL,
        CONF_STATS_HOME_TOKEN: "",
        CONF_STATS_REPORT_INTERVAL_MIN: DEFAULT_STATS_REPORT_INTERVAL_MIN,
        CONF_TELEMETRY_BASIC: False,
        CONF_TELEMETRY_DIAGNOSTICS: False,
    }


#: The whole of an address the home token may be sent to (SEC-64): https, a
#: plain host name, an optional port, an optional plain path. Nothing else.
#:
#: The check used to read the host with ``urlsplit`` and compare it. Parsers
#: disagree about where a host ends: ``urlsplit("https://evil.example\\.finest.rs")``
#: says the host is ``evil.example\\.finest.rs``, which ends in ``.finest.rs``,
#: while ``requests`` (urllib3) ends the host at the backslash and connects to
#: ``evil.example`` with the token in the header. So the address is matched
#: whole against what an address may look like, instead of being taken apart
#: and one part trusted: no backslash, space, control character, ``%``, ``@``,
#: ``?`` or ``#`` can appear anywhere in it.
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_BACKEND_URL_RE = re.compile(
    rf"https://(?P<host>{_LABEL}(?:\.{_LABEL})*)(?::(?P<port>[0-9]{{1,5}}))?(?P<path>(?:/[A-Za-z0-9._~-]+)*)/?"
)
MAX_BACKEND_URL_CHARS = 255


def backend_url_host(url: str | None) -> str | None:
    """The host of a well-formed backend address, lower case; None when the
    address is not one this home would send its token to."""
    cleaned = str(url or "").strip()
    if not cleaned or len(cleaned) > MAX_BACKEND_URL_CHARS:
        return None
    scheme, sep, rest = cleaned.partition("://")
    authority, slash, path = rest.partition("/")
    # Scheme and host are case-insensitive; the path is not.
    match = _BACKEND_URL_RE.fullmatch(f"{scheme.lower()}{sep}{authority.lower()}{slash}{path}")
    if match is None:
        return None
    port = match.group("port")
    if port is not None and not 0 < int(port) < 65536:
        return None
    if ".." in match.group("path"):
        return None
    return match.group("host")


def effective_stats_backend_url(url: str | None) -> str:
    """The address the cloud clients use: the default when the field is blank,
    and also when what is stored is not a well-formed address (SEC-64), so a
    value saved before the check was tightened is never sent the token."""
    cleaned = str(url or "").strip().rstrip("/")
    if not cleaned or backend_url_host(cleaned) is None:
        return DEFAULT_STATS_BACKEND_URL
    return cleaned


# The only hosts the home token may be sent to unless a Home Assistant admin
# says otherwise: the Finest cloud itself.
STATS_BACKEND_HOST = "finest.rs"


def backend_url_allowed(url: str | None, *, any_https_host: bool = False) -> bool:
    """Whether a cloud address may receive this home's token (SEC-18).

    The address is a manager setting, and the token goes out as a Bearer
    header to whatever it points at, so an owner who is not the Home Assistant
    admin can only choose ``https://`` addresses on ``finest.rs``; a blank
    address means the default. A Home Assistant admin (the person who runs the
    box, or an installer) may point a home at any ``https://`` host, for a
    staging service. Plain ``http://`` is never allowed: the token would cross
    the network in clear.
    """
    cleaned = str(url or "").strip()
    if not cleaned:
        return True
    host = backend_url_host(cleaned)
    if host is None:
        return False
    if any_https_host:
        return True
    return host == STATS_BACKEND_HOST or host.endswith("." + STATS_BACKEND_HOST)


def normalize_stats_options(raw: dict | None) -> dict:
    base = default_stats_options()
    if not isinstance(raw, dict):
        return base
    if "enabled" in raw and CONF_STATS_ENABLED not in raw:
        raw = {**raw, CONF_STATS_ENABLED: raw.get("enabled")}
    base[CONF_STATS_ENABLED] = bool(raw.get(CONF_STATS_ENABLED, base[CONF_STATS_ENABLED]))
    base[CONF_STATS_BACKEND_URL] = effective_stats_backend_url(
        raw.get(CONF_STATS_BACKEND_URL)
    )
    base[CONF_STATS_HOME_TOKEN] = str(raw.get(CONF_STATS_HOME_TOKEN) or "").strip()
    try:
        interval = int(raw.get(CONF_STATS_REPORT_INTERVAL_MIN, base[CONF_STATS_REPORT_INTERVAL_MIN]))
    except (TypeError, ValueError):
        interval = DEFAULT_STATS_REPORT_INTERVAL_MIN
    base[CONF_STATS_REPORT_INTERVAL_MIN] = min(1440, max(5, interval))
    base[CONF_TELEMETRY_DIAGNOSTICS] = bool(raw.get(CONF_TELEMETRY_DIAGNOSTICS, False))
    base[CONF_TELEMETRY_BASIC] = bool(raw.get(CONF_TELEMETRY_BASIC, False)) or base[CONF_TELEMETRY_DIAGNOSTICS]
    return base


async def get_from_global(hass) -> dict:
    """Load stats settings from Finest global config store."""
    store = fcfg.get_store(hass, _DOMAIN, fcfg.STORAGE_KEY_CONFIG)
    raw = await store.async_load()
    global_entry = fcfg.get_global_entry(raw if isinstance(raw, dict) else {})
    raw_stats = global_entry.get(CONF_STATS_SETTINGS)
    return dict(raw_stats) if isinstance(raw_stats, dict) else {}


async def set_on_global(hass, data: dict) -> None:
    """Persist stats settings into Finest global config store."""
    store = fcfg.get_store(hass, _DOMAIN, fcfg.STORAGE_KEY_CONFIG)
    raw = await store.async_load()
    if not isinstance(raw, dict):
        raw = {}
    global_entry = fcfg.get_global_entry(raw)
    global_entry[CONF_STATS_SETTINGS] = data if isinstance(data, dict) else {}
    await fcfg.save_global_only(hass, _DOMAIN, global_entry)


def has_home_token(options: dict | None) -> bool:
    """The home can talk to the account service at all: a URL and a token.

    Independent of the telemetry switch. Integration updates, remote access
    provisioning and the push relay need the home token, not consent to
    share statistics, so turning reporting off must not turn them off.
    """
    norm = normalize_stats_options(options)
    return bool(norm[CONF_STATS_BACKEND_URL] and norm[CONF_STATS_HOME_TOKEN])


def telemetry_plan(options: dict | None, *, own_home: bool) -> dict[str, bool]:
    """What one report may send, by install type.

    Appliance: everything, when stats reporting is enabled (service contract).
    Own home: nothing. Status reports are part of an installation; the
    telemetry_basic / telemetry_diagnostics consent an older version stored
    is ignored (the panel no longer offers it and clears it on save).
    """
    norm = normalize_stats_options(options)
    if own_home or not has_home_token(norm):
        return {"heartbeat": False, "inventory": False, "diagnostics": False}
    on = bool(norm[CONF_STATS_ENABLED])
    return {"heartbeat": on, "inventory": on, "diagnostics": on}


def stats_configured(options: dict | None) -> bool:
    norm = normalize_stats_options(options)
    return bool(
        norm[CONF_STATS_ENABLED]
        and norm[CONF_STATS_BACKEND_URL]
        and norm[CONF_STATS_HOME_TOKEN]
    )
