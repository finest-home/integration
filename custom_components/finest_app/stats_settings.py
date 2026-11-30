"""Integrator stats backend connection settings stored in Finest global config."""

from __future__ import annotations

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


def effective_stats_backend_url(url: str | None) -> str:
    """Use the default production URL when the integrator leaves the field blank."""
    cleaned = str(url or "").strip().rstrip("/")
    return cleaned or DEFAULT_STATS_BACKEND_URL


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
    from urllib.parse import urlsplit

    cleaned = str(url or "").strip()
    if not cleaned:
        return True
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return False
    if parts.scheme != "https" or not parts.hostname:
        return False
    if parts.username or parts.password or parts.query or parts.fragment:
        return False
    if any_https_host:
        return True
    host = parts.hostname.lower()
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
