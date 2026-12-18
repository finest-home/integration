"""Outbound HTTP client for Finest stats backend."""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from homeassistant import const as ha_const
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import config_storage as fcfg
from .build_fingerprint import integration_version
from . import entity_availability as favail
from . import install_mode as finstall
from . import ha_backup_status as fhabackup
from . import nestfi_access as nestfi
from . import stats_settings as fstats

_LOGGER = logging.getLogger(__name__)
DOMAIN = "finest_app"

# Entities often report unavailable/unknown right after HA/start or Finest load.
_AVAILABILITY_CHECK_MIN_UPTIME_S = 5 * 60
_AVAILABILITY_SETTLE_KEY = "availability_settle_anchor_monotonic"
_AVAILABILITY_SETTLE_ARMED_KEY = "availability_settle_armed"


def _integration_build_sha256(hass) -> str:
    return str(hass.data.get(DOMAIN, {}).get("build_tree_sha256") or "")


async def _instance_id(hass) -> str:
    try:
        from homeassistant.helpers import instance_id

        return str(await instance_id.async_get(hass) or "")
    except Exception:
        return ""


def _configured_lan_ssids(hass) -> list[str]:
    try:
        entries = hass.config_entries.async_entries(DOMAIN)
    except Exception:
        return []
    if not entries:
        return []
    return nestfi.normalize_lan_ssids(entries[0].options.get("lan_ssids"))


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


async def _post_json(hass, url: str, token: str, payload: dict) -> bool:
    session = async_get_clientsession(hass)
    try:
        async with session.post(
            url,
            headers=_headers(token),
            json=payload,
            timeout=60,
        ) as resp:
            if resp.status >= 400:
                body = await resp.text()
                _LOGGER.warning("Finest: could not send data to Finest")
                _LOGGER.debug(
                    "Finest stats: POST %s failed %s: %s", url, resp.status, body[:200]
                )
                return False
            return True
    except Exception:
        _LOGGER.debug("Finest stats: POST %s failed", url, exc_info=True)
        return False


def _connection_error_message(status: int, body: str) -> str:
    detail = str(body or "").strip()
    # Nest InternalServerErrorException JSON: {"statusCode":500,"message":"..."}
    if detail.startswith("{"):
        try:
            parsed = json.loads(detail)
            if isinstance(parsed, dict):
                msg = parsed.get("message")
                if isinstance(msg, list):
                    msg = "; ".join(str(x) for x in msg if x)
                if msg:
                    detail = str(msg).strip()
        except Exception:
            pass
    if status == 401:
        return "Finest did not accept this home's connection code. Check the code."
    if status == 403:
        return "Finest refused access. The connection code may be wrong or withdrawn."
    if status == 404:
        return "The Finest server address looks wrong. Check it."
    if status >= 500:
        if detail and detail not in (f"Server error ({status}).", f"HTTP {status}"):
            # Strip a leading "Error: " from String(err) on the Nest side.
            if detail.startswith("Error: "):
                detail = detail[7:]
            return f"Finest had a problem. Try again later. (details: {detail[:300]})"
        return "Finest had a problem. Try again later."
    return detail[:200] if detail else "Finest did not accept the request."


async def test_connection(hass, options: dict) -> dict[str, Any]:
    """POST a heartbeat using the given URL/token; return a debug-friendly result."""
    norm = fstats.normalize_stats_options(options)
    token = norm[fstats.CONF_STATS_HOME_TOKEN]
    base = norm[fstats.CONF_STATS_BACKEND_URL].rstrip("/")
    if not base:
        return {
            "ok": False,
            "message": "Enter the Finest server address.",
            "backend_url": "",
        }
    if not token:
        return {
            "ok": False,
            "message": "Enter this home's connection code.",
            "backend_url": base,
        }

    payload = await build_heartbeat_payload(hass, home_label="", options=norm, test=True)
    session = async_get_clientsession(hass)
    url = f"{base}/api/v1/ingest/heartbeat"
    try:
        async with session.post(
            url,
            headers=_headers(token),
            json=payload,
            timeout=30,
        ) as resp:
            body = await resp.text()
            if resp.status < 400:
                return {
                    "ok": True,
                    "message": "Connected successfully.",
                    "backend_url": base,
                    "status_code": resp.status,
                }
            return {
                "ok": False,
                "message": _connection_error_message(resp.status, body),
                "backend_url": base,
                "status_code": resp.status,
            }
    except Exception:
        _LOGGER.debug("Finest stats: connection test failed", exc_info=True)
        return {
            "ok": False,
            "message": "Could not reach Finest. Check the internet connection.",
            "backend_url": base,
        }


def _disk_usage(hass) -> dict[str, Any]:
    import shutil

    try:
        usage = shutil.disk_usage(hass.config.config_dir)
        percent = int(round((usage.used / usage.total) * 100)) if usage.total else 0
        return {
            "total": usage.total,
            "used": usage.used,
            "free": usage.free,
            "percent_used": percent,
        }
    except Exception:
        return {}


def _mobile_app_versions_by_registration(hass) -> dict[str, dict[str, str]]:
    """Map mobile_app registration device_id → app/os version from HA config entries."""
    out: dict[str, dict[str, str]] = {}
    try:
        entries = hass.config_entries.async_entries("mobile_app")
    except Exception:
        return out
    for entry in entries:
        uid = str(getattr(entry, "unique_id", None) or "").strip()
        if not uid:
            continue
        data = getattr(entry, "data", None)
        if not isinstance(data, dict):
            continue
        app_version = str(data.get("app_version") or "").strip()
        os_version = str(data.get("os_version") or "").strip()
        if app_version or os_version:
            out[uid.lower()] = {
                "app_version": app_version,
                "os_version": os_version,
            }
    return out


def _device_inventory_label(device_info: dict) -> str:
    """Prefer the installed device name (same as the panel People list).

    ``push_display_name`` is the person/push label (often the display name), so
    it must not win over ``device_name`` like "Ana's iPhone".
    """
    device_name = str(device_info.get("device_name") or "").strip()
    if device_name:
        return device_name
    push_display = str(device_info.get("push_display_name") or "").strip()
    if push_display:
        return push_display
    legacy = str(device_info.get("label") or "").strip()
    if legacy:
        return legacy
    device_id = str(device_info.get("device_id") or "").strip()
    if device_id:
        return f"…{device_id[-12:]}" if len(device_id) > 16 else device_id
    return ""


def _device_inventory_versions(
    device_info: dict,
    mobile_app_meta: dict[str, dict[str, str]],
) -> tuple[str, str]:
    app_version = str(device_info.get("app_version") or "").strip()
    os_version = str(device_info.get("os_version") or "").strip()
    ha_reg = str(device_info.get("ha_registration_device_id") or "").strip().lower()
    if ha_reg:
        fallback = mobile_app_meta.get(ha_reg) or {}
        if not app_version:
            app_version = str(fallback.get("app_version") or "").strip()
        if not os_version:
            os_version = str(fallback.get("os_version") or "").strip()
    return app_version, os_version


def _collect_users(hass, data: dict) -> list[dict[str, Any]]:
    global_entry = fcfg.get_global_entry(data if isinstance(data, dict) else {})
    user_keys = global_entry.get(fcfg.CONF_USER_STORAGE_KEYS)
    if not isinstance(user_keys, list):
        return []

    push_tokens = hass.data.get(DOMAIN, {}).get("push_tokens", {})
    if not isinstance(push_tokens, dict):
        push_tokens = {}
    mobile_app_meta = _mobile_app_versions_by_registration(hass)

    out: list[dict[str, Any]] = []
    for raw_key in user_keys:
        un = fcfg.norm_username(str(raw_key or ""))
        if not un:
            continue
        entry = data.get(un)
        if not isinstance(entry, dict):
            continue
        profile = entry.get("config") if isinstance(entry.get("config"), dict) else {}
        devices: list[dict[str, Any]] = []
        for _key, device_info in push_tokens.items():
            if not isinstance(device_info, dict):
                continue
            if fcfg.norm_username(str(device_info.get("username") or "")) != un:
                continue
            app_version, os_version = _device_inventory_versions(
                device_info, mobile_app_meta
            )
            devices.append(
                {
                    "device_id": str(device_info.get("device_id") or ""),
                    "label": _device_inventory_label(device_info),
                    "app_version": app_version,
                    "os_version": os_version,
                }
            )
        out.append(
            {
                "username": un,
                "display_name": str(
                    profile.get("display_name") or entry.get("display_name") or un
                ),
                "user_type": str(entry.get("user_type") or profile.get("user_type") or ""),
                "devices": devices,
            }
        )
    return out


# Settle clock lives in hass.data so we never depend on hass.start (a method) or
# hass.booted_at (Home Assistant has no such attribute) — those previously made
# "unknown uptime" look ready.


def reset_availability_settle_anchor(hass) -> None:
    """Mark "now" as the start of the post-boot settle window."""
    hass.data.setdefault(DOMAIN, {})[_AVAILABILITY_SETTLE_KEY] = time.monotonic()


def ensure_availability_settle_anchor(hass) -> None:
    """Set settle anchor once if missing (e.g. HA already running on load)."""
    domain = hass.data.setdefault(DOMAIN, {})
    if domain.get(_AVAILABILITY_SETTLE_KEY) is None:
        domain[_AVAILABILITY_SETTLE_KEY] = time.monotonic()


def arm_availability_settle_tracking(hass) -> None:
    """Anchor settle to HA start (or now when HA is already running)."""
    domain = hass.data.setdefault(DOMAIN, {})
    if domain.get(_AVAILABILITY_SETTLE_ARMED_KEY):
        ensure_availability_settle_anchor(hass)
        return
    domain[_AVAILABILITY_SETTLE_ARMED_KEY] = True

    try:
        from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
        from homeassistant.core import CoreState, callback
    except Exception:
        ensure_availability_settle_anchor(hass)
        return

    if hass.state == CoreState.running:
        ensure_availability_settle_anchor(hass)
        return

    @callback
    def _on_started(_event) -> None:
        reset_availability_settle_anchor(hass)

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _on_started)


def _settle_elapsed_s(hass) -> int | None:
    domain = hass.data.get(DOMAIN) or {}
    anchor = domain.get(_AVAILABILITY_SETTLE_KEY)
    if anchor is None:
        return None
    try:
        return max(0, int(time.monotonic() - float(anchor)))
    except (TypeError, ValueError):
        return None


def _process_uptime_s(
    stat_path: str = "/proc/self/stat", uptime_path: str = "/proc/uptime"
) -> int | None:
    """Seconds since this process, Home Assistant, started; None off Linux.

    Field 22 of ``/proc/self/stat`` is the start time in clock ticks after
    boot, ``/proc/uptime`` the seconds since boot. A Home Assistant restart is
    a new process, so this is Home Assistant's uptime, not Finest's. Reading
    /proc in the event loop is allowed by Home Assistant's blocking-I/O check.
    """
    try:
        with open(stat_path, encoding="ascii", errors="replace") as fh:
            stat = fh.read()
        with open(uptime_path, encoding="ascii") as fh:
            since_boot_s = float(fh.read().split()[0])
        # The process name (field 2) is in parentheses and may contain spaces.
        start_ticks = int(stat.rsplit(")", 1)[1].split()[19])
        return max(0, int(since_boot_s - start_ticks / os.sysconf("SC_CLK_TCK")))
    except (OSError, ValueError, IndexError):
        return None


def _ha_uptime_s(hass) -> int | None:
    """Home Assistant's uptime for the heartbeat.

    Home Assistant keeps no start time of its own (``hass.booted_at`` never
    existed, so up to 1.7.11 this always reported the settle clock: time since
    Home Assistant finished starting, or since Finest loaded if it loaded
    later). The process start time is the real figure; the settle clock is
    the fallback off Linux. Never ``hass.start``: that is a method.
    """
    uptime = _process_uptime_s()
    if uptime is not None:
        return uptime
    return _settle_elapsed_s(hass)


def _availability_check_ready(hass) -> tuple[bool, int | None]:
    """Return whether unavailable-entity alerts may run, plus settle elapsed."""
    elapsed = _settle_elapsed_s(hass)
    if elapsed is None:
        # Still starting (no STARTED yet) — never alert.
        return False, None
    return elapsed >= _AVAILABILITY_CHECK_MIN_UPTIME_S, elapsed


async def _backup_settings_for_stats(hass) -> dict[str, Any]:
    from . import backup_storage as fbackup

    return await fbackup.async_get_backup_settings(hass)


def _ha_backup_heartbeat_fields(ha_backup: dict[str, Any]) -> dict[str, Any]:
    if not ha_backup.get("available"):
        return {
            "ha_backup_available": False,
            "ha_backup_local_enabled": None,
            "ha_backup_cloud_enabled": None,
            "ha_last_completed_automatic_backup": None,
            "ha_last_attempted_automatic_backup": None,
            "ha_next_automatic_backup": None,
            "ha_backup_failed": None,
        }
    return {
        "ha_backup_available": True,
        "ha_backup_local_enabled": bool(ha_backup.get("local_enabled")),
        "ha_backup_cloud_enabled": bool(ha_backup.get("cloud_enabled")),
        "ha_last_completed_automatic_backup": ha_backup.get(
            "last_completed_automatic_backup"
        ),
        "ha_last_attempted_automatic_backup": ha_backup.get(
            "last_attempted_automatic_backup"
        ),
        "ha_next_automatic_backup": ha_backup.get("next_automatic_backup"),
        "ha_backup_failed": bool(ha_backup.get("failed")),
    }


async def build_heartbeat_payload(
    hass,
    *,
    home_label: str = "",
    options: dict | None = None,
    test: bool = False,
) -> dict[str, Any]:
    uptime_s = _ha_uptime_s(hass)
    automated_backups_enabled = True
    config_backup_cloud_upload_enabled = False
    max_automated_backups = None
    try:
        settings = await _backup_settings_for_stats(hass)
        automated_backups_enabled = bool(settings.get("enabled"))
        config_backup_cloud_upload_enabled = bool(
            settings.get("cloud_upload_enabled")
        )
        try:
            max_automated_backups = int(settings.get("max_automated_backups"))
        except (TypeError, ValueError):
            max_automated_backups = None
    except Exception:
        _LOGGER.debug(
            "Finest stats: could not read backup settings for heartbeat",
            exc_info=True,
        )
    ha_backup = await fhabackup.collect_ha_backup_status(hass)
    payload = {
        "instance_id": await _instance_id(hass),
        "home_label": home_label,
        "integration_version": integration_version(),
        "integration_build_sha256": _integration_build_sha256(hass),
        "ha_version": getattr(ha_const, "__version__", ""),
        "uptime_s": uptime_s,
        "automated_backups_enabled": automated_backups_enabled,
        "config_backup_cloud_upload_enabled": config_backup_cloud_upload_enabled,
        # Fleet rollout signal: every home on "relay" means the direct
        # APNs/FCM keys can be rotated away.
        "push_transport": "relay",
        "ha_backup": ha_backup,
        **_ha_backup_heartbeat_fields(ha_backup),
    }
    if max_automated_backups is not None:
        payload["max_automated_backups"] = max_automated_backups
    own_home = not finstall.is_appliance(hass)
    # "customer" is the stored/wire value for an own home.
    payload["install_type"] = "customer" if own_home else "appliance"
    if own_home:
        # The server learns the owner's consent before any diagnostics post,
        # and refuses diagnostics without it (ingest.controller.ts).
        norm = fstats.normalize_stats_options(options)
        payload["telemetry"] = {
            "basic": bool(norm[fstats.CONF_TELEMETRY_BASIC]),
            "diagnostics": bool(norm[fstats.CONF_TELEMETRY_DIAGNOSTICS]),
        }
    if test:
        payload["test"] = True
    return payload


async def build_inventory_payload(
    hass,
    data: dict,
    *,
    home_label: str = "",
) -> dict[str, Any]:
    return {
        "instance_id": await _instance_id(hass),
        "home_label": home_label,
        "integration_version": integration_version(),
        "integration_build_sha256": _integration_build_sha256(hass),
        "ha_version": getattr(ha_const, "__version__", ""),
        "users": _collect_users(hass, data),
    }


def _integration_home_label(data: dict, options: dict | None = None) -> str:
    opts = options or {}
    label = str(opts.get("home_label") or "").strip()
    if label:
        return label
    global_entry = fcfg.get_global_entry(data if isinstance(data, dict) else {})
    return str(global_entry.get("home_label") or "").strip()


async def build_diagnostics_payload(
    hass,
    data: dict,
    *,
    home_label: str = "",
) -> dict[str, Any]:
    global_entry = fcfg.get_global_entry(data if isinstance(data, dict) else {})
    # Only Finest-allowlisted entities (devices/helpers/related), not the full HA registry.
    allowed = favail.allowed_entity_ids_for_availability(hass, global_entry)
    ready, settle_elapsed_s = _availability_check_ready(hass)
    if ready:
        approved_issues = favail.collect_allowlist_entity_availability_issues(
            hass, global_entry
        )
    else:
        approved_issues = []
    ha_backup = await fhabackup.collect_ha_backup_status(hass)
    # Config entry options, not ``__global__`` — that is where access_core and
    # the nestfi URLs actually live. Reading the global store here (as this
    # did) always reported "not configured", so no home ever sent cert status
    # and the account service's 20-day expiry alert could never fire. Same root cause
    # as the provisioning guard in stats_cloud.
    nestfi_cfg = nestfi.read_nestfi(nestfi.entry_options(hass))
    # Reads + X.509-parses /ssl/fullchain.pem — keep it off the event loop.
    ssl_cert = (
        await hass.async_add_executor_job(nestfi.collect_nestfi_ssl_cert_status)
        if nestfi_cfg.get("configured")
        else None
    )
    payload: dict[str, Any] = {
        "instance_id": await _instance_id(hass),
        "disk": _disk_usage(hass),
        "entity_total": len(allowed),
        "entity_unavailable": len(approved_issues) if ready else None,
        "unavailable_approved": approved_issues,
        # Backend must see explicit true before opening availability alerts.
        "availability_check_ready": ready,
        "boot_settling": not ready,
        "ha_state": str(getattr(hass, "state", "")),
        "lan_ssids": _configured_lan_ssids(hass),
        "home_label": home_label,
        "ha_backup": ha_backup,
        **_ha_backup_heartbeat_fields(ha_backup),
        "raw": {
            "approved_issue_count": len(approved_issues) if ready else 0,
            "availability_check_ready": ready,
            "boot_settling": not ready,
            "settle_elapsed_s": settle_elapsed_s,
            "availability_check_min_uptime_s": _AVAILABILITY_CHECK_MIN_UPTIME_S,
        },
    }
    if ssl_cert is not None:
        # Who renews it and whether the last attempt failed, so the backend
        # can alert on a failing renewal weeks before expiry, not after.
        from . import cert_manager as fcert

        ssl_cert["renewal"] = await hass.async_add_executor_job(
            fcert.renewal_status,
            Path(hass.config.path(".storage", fcert.STATE_DIRNAME)),
        )
        payload["ssl_cert"] = ssl_cert
        payload["ssl_cert_available"] = ssl_cert.get("available")
        payload["ssl_cert_days_remaining"] = ssl_cert.get("days_remaining")
        payload["ssl_cert_not_after"] = ssl_cert.get("not_after")
        payload["raw"]["ssl_cert"] = ssl_cert
    lan_dns = await _collect_lan_dns(hass, nestfi_cfg)
    if lan_dns is not None:
        payload["lan_dns"] = lan_dns
        payload["lan_dns_status"] = lan_dns.get("status")
        payload["lan_dns_override_present"] = lan_dns.get("override_present")
        payload["raw"]["lan_dns"] = lan_dns
    try:
        from . import alarm_engine as falarm

        alarm_health = await falarm.async_health(hass)
    except Exception:  # noqa: BLE001 - health must never sink the report
        _LOGGER.debug(
            "Finest stats: could not collect alarm engine health", exc_info=True
        )
        alarm_health = None
    if alarm_health is not None:
        # raw only, never top-level: the backend's forbidNonWhitelisted
        # validation 400s the whole diagnostics report over an unknown
        # top-level key, which would silently stop disk/availability/SSL
        # reporting too. raw is stored unvalidated. Promote to a typed field
        # only after the backend ships a DTO for it.
        payload["raw"]["alarm"] = alarm_health
    return payload


async def _collect_lan_dns(hass, nestfi_cfg: dict) -> dict[str, Any] | None:
    """Whether this home's own DNS answers i-{core} with the appliance.

    Public DNS answers that name with the WAN address by design, so the LAN
    fast path exists only where the home overrides it. Nothing provisions that
    override, so the fleet cannot be assumed to have it -- report it and let the
    backend say which homes are missing it.
    """
    if not nestfi_cfg.get("configured"):
        return None
    from . import go2rtc_coturn as fwebrtc
    from . import lan_dns_check as flandns

    try:
        settings = await fwebrtc.get_from_global(hass)
        return await flandns.async_collect_lan_dns_status(
            hass,
            local_url=str(nestfi_cfg.get("local_url") or ""),
            lan_ip=str(settings.get("listening_ip") or ""),
            wan_ip=str(
                settings.get("external_ip") or nestfi_cfg.get("wan_ip") or ""
            ),
        )
    except Exception:  # noqa: BLE001 - diagnostics must never break the post
        _LOGGER.debug("Finest stats: lan_dns check failed", exc_info=True)
        return None


async def post_heartbeat(hass, options: dict, *, home_label: str = "") -> bool:
    norm = fstats.normalize_stats_options(options)
    if not fstats.telemetry_plan(norm, own_home=not finstall.is_appliance(hass))["heartbeat"]:
        return False
    base = norm[fstats.CONF_STATS_BACKEND_URL].rstrip("/")
    payload = await build_heartbeat_payload(hass, home_label=home_label, options=norm)
    return await _post_json(
        hass,
        f"{base}/api/v1/ingest/heartbeat",
        norm[fstats.CONF_STATS_HOME_TOKEN],
        payload,
    )


async def post_inventory(
    hass,
    options: dict,
    data: dict,
    *,
    home_label: str = "",
) -> bool:
    norm = fstats.normalize_stats_options(options)
    if not fstats.telemetry_plan(norm, own_home=not finstall.is_appliance(hass))["inventory"]:
        return False
    base = norm[fstats.CONF_STATS_BACKEND_URL].rstrip("/")
    payload = await build_inventory_payload(
        hass, data, home_label=home_label
    )
    return await _post_json(
        hass,
        f"{base}/api/v1/ingest/inventory",
        norm[fstats.CONF_STATS_HOME_TOKEN],
        payload,
    )


async def post_diagnostics(hass, options: dict, data: dict) -> bool:
    norm = fstats.normalize_stats_options(options)
    if not fstats.telemetry_plan(norm, own_home=not finstall.is_appliance(hass))["diagnostics"]:
        return False
    base = norm[fstats.CONF_STATS_BACKEND_URL].rstrip("/")
    home_label = _integration_home_label(data, options)
    payload = await build_diagnostics_payload(hass, data, home_label=home_label)
    return await _post_json(
        hass,
        f"{base}/api/v1/ingest/diagnostics",
        norm[fstats.CONF_STATS_HOME_TOKEN],
        payload,
    )


async def post_config_backup(hass, options: dict, payload: dict) -> dict[str, Any]:
    """Upload a Finest config snapshot. Returns {ok, status?, message?}."""
    norm = fstats.normalize_stats_options(options)
    if not fstats.stats_configured(norm):
        return {"ok": False, "message": "This home is not connected to Finest yet."}
    base = norm[fstats.CONF_STATS_BACKEND_URL].rstrip("/")
    token = norm[fstats.CONF_STATS_HOME_TOKEN]
    url = f"{base}/api/v1/ingest/config-backup"
    session = async_get_clientsession(hass)
    try:
        async with session.post(
            url,
            headers=_headers(token),
            json=payload,
            timeout=120,
        ) as resp:
            body = await resp.text()
            if resp.status < 400:
                return {"ok": True, "status": resp.status}
            return {
                "ok": False,
                "status": resp.status,
                "message": _connection_error_message(resp.status, body),
            }
    except Exception:
        _LOGGER.debug("Finest stats: config backup upload failed", exc_info=True)
        return {
            "ok": False,
            "message": "Could not reach Finest. Check the internet connection.",
        }


#: ``mode`` values ``GET /api/v1/nestfi/access`` takes (backend-api 2026.12.5):
#: ``proxy`` is Finest Remote, ``direct`` the installation's own address,
#: ``off`` no remote access from Finest (the e- name's records are removed).
NESTFI_ACCESS_MODES = ("proxy", "direct", "off")


def _error_code(body: str) -> str:
    """The machine code of a refused answer, or "": the ``error`` field when it
    is one (``remote_not_available``, ``too_many_address_changes``), else a
    ``message`` that is one (Nest's ``BadRequestException('invalid_wan_ip')``
    puts it there and "Bad Request" in ``error``)."""
    try:
        parsed = json.loads(body) if body else None
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(parsed, dict):
        return ""
    for key in ("error", "message"):
        value = parsed.get(key)
        if isinstance(value, str) and value and all(
            c.islower() or c.isdigit() or c == "_" for c in value
        ):
            return value
    return ""


async def fetch_nestfi_access(
    hass, options: dict, *, wan_ip: str | None = None, mode: str | None = None
) -> dict[str, Any]:
    """GET /api/v1/nestfi/access — automated DNS + ACME credential brokering.

    Provision-on-first-call, idempotent thereafter. Replaces the old manual
    paste workflow:
    the backend derives/generates the home's ``core`` server-side and returns
    it (with ``acme.path`` for the cert manager) to feed straight into
    ``ws_nestfi.async_apply_nestfi_access``. No DNS credentials are returned. Returns ``{"ok": False, ...}`` on
    any failure (backend down, home not yet provisioned, bad token) — callers
    should treat that as "try again on the next tick", not a hard error.

    ``wan_ip`` is an optional public IPv4 override for homes that reach the
    API over a private path (DR/LAN); the backend prefers a public observed
    client IP when available.

    ``mode`` (``proxy``, ``direct`` or ``off``) asks for an installation's
    remote mode, sent only by the owner's choice (remote_tunnel/manager.py);
    without it the request is exactly what it always was and the home stays
    in its stored mode. A refusal carries ``error``, the backend's code
    (``remote_not_available``, ``invalid_wan_ip``,
    ``too_many_address_changes``, ``invalid_mode`` from a backend that does
    not know ``off``, ``mode_change_cooldown`` while a change of mode waits),
    when it sent one. A 429 also carries what it said about when to come
    back, unchecked: ``retry_after`` (the Retry-After header, seconds),
    ``retry_at`` and ``retry_after_seconds`` (the body's ``retry_at`` and
    ``retryAfterSeconds``); the caller bounds them (remote_tunnel/manager.py
    ``cooldown_retry_at``).
    """
    norm = fstats.normalize_stats_options(options)
    if not fstats.has_home_token(norm):
        return {"ok": False, "message": "This home is not connected to Finest yet."}
    base = norm[fstats.CONF_STATS_BACKEND_URL].rstrip("/")
    token = norm[fstats.CONF_STATS_HOME_TOKEN]
    url = f"{base}/api/v1/nestfi/access"
    override = nestfi.normalize_public_ipv4(wan_ip)
    params = {"wan_ip": override} if override else None
    if mode is not None:
        if mode not in NESTFI_ACCESS_MODES:
            raise ValueError(f"unknown remote mode {mode!r}")
        params = {**(params or {}), "mode": mode}
    session = async_get_clientsession(hass)
    try:
        async with session.get(
            url,
            headers=_headers(token),
            params=params,
            timeout=30,
        ) as resp:
            body = await resp.text()
            if resp.status >= 400:
                failed = {
                    "ok": False,
                    "status": resp.status,
                    "message": _connection_error_message(resp.status, body),
                }
                code = _error_code(body)
                if code:
                    failed["error"] = code
                if resp.status == 429:
                    headers = getattr(resp, "headers", None) or {}
                    failed.update(_wait_fields(headers.get("Retry-After"), body))
                return failed
            try:
                data = json.loads(body) if body else {}
            except Exception:
                data = {}
            if not isinstance(data, dict):
                return {"ok": False, "message": "Finest sent an answer that could not be read."}
            return {**data, "ok": True}
    except Exception:
        _LOGGER.debug("Finest stats: nestfi access fetch failed", exc_info=True)
        return {
            "ok": False,
            "message": "Could not reach Finest. Check the internet connection.",
        }


#: What ``POST /api/v1/nestfi/probe`` answers (backend-api after release 2026.12.5;
#: an older one answers 404).
PROBE_STAGES = ("connect", "tls", "certificate", "ok")
PROBE_DETAILS = (
    "timeout",
    "refused",
    "reset",
    "no_route",
    "tls_alert",
    "wrong_certificate",
    "expired_certificate",
    "untrusted_certificate",
    "ok",
)


def _retry_after(value: Any) -> int | None:
    try:
        seconds = int(str(value or "").strip())
    except ValueError:
        return None
    return seconds if 0 < seconds <= 24 * 3600 else None


def _wait_fields(header: Any, body: str) -> dict[str, Any]:
    """What a 429 says about when to come back: ``retry_after`` from the
    Retry-After header, ``retry_at`` and ``retry_after_seconds`` from the
    body (``retry_at``, ``retryAfterSeconds``). Only well-formed values;
    the caller decides what to believe."""
    out: dict[str, Any] = {}
    wait = _retry_after(header)
    if wait is not None:
        out["retry_after"] = wait
    try:
        parsed = json.loads(body) if body else None
    except Exception:  # noqa: BLE001
        parsed = None
    if isinstance(parsed, dict):
        retry_at = parsed.get("retry_at")
        if isinstance(retry_at, str) and retry_at.strip():
            out["retry_at"] = retry_at.strip()[:64]
        seconds = parsed.get("retryAfterSeconds")
        if isinstance(seconds, int) and not isinstance(seconds, bool):
            out["retry_after_seconds"] = seconds
    return out


async def probe_nestfi_direct(hass, options: dict) -> dict[str, Any]:
    """POST /api/v1/nestfi/probe: Finest connects to this home's own public
    address (the one its Finest name points at) on port 443 and checks the
    TLS handshake for the home's name. Nothing is sent but the home token:
    Finest chooses the address and the port.

    ``{"ok": True, "reachable", "stage", "detail", "checked_at", "address"}``
    with stage and detail from fixed sets, or ``{"ok": False, "status"?,
    "error"?, "retry_after"?, "message"}``: 404 from a Finest server without
    the check, 503 ``probe_unavailable``, 429 with Retry-After, 409 when Finest
    has no Finest Direct address for the home."""
    norm = fstats.normalize_stats_options(options)
    if not fstats.has_home_token(norm):
        return {"ok": False, "message": "This home is not connected to Finest yet."}
    base = norm[fstats.CONF_STATS_BACKEND_URL].rstrip("/")
    token = norm[fstats.CONF_STATS_HOME_TOKEN]
    url = f"{base}/api/v1/nestfi/probe"
    try:
        session = async_get_clientsession(hass)
        async with session.post(url, headers=_headers(token), timeout=30) as resp:
            body = await resp.text()
            if resp.status >= 400:
                failed: dict[str, Any] = {
                    "ok": False,
                    "status": resp.status,
                    "message": _connection_error_message(resp.status, body),
                }
                code = _error_code(body)
                if code:
                    failed["error"] = code
                wait = _retry_after(resp.headers.get("Retry-After"))
                if wait is not None:
                    failed["retry_after"] = wait
                return failed
            try:
                data = json.loads(body) if body else None
            except Exception:  # noqa: BLE001
                data = None
            if (
                not isinstance(data, dict)
                or not isinstance(data.get("reachable"), bool)
                or data.get("stage") not in PROBE_STAGES
                or data.get("detail") not in PROBE_DETAILS
            ):
                return {"ok": False, "message": "Finest sent an answer that could not be read."}
            return {
                "ok": True,
                "reachable": data["reachable"],
                "stage": data["stage"],
                "detail": data["detail"],
                "checked_at": str(data.get("checkedAt") or ""),
                "address": nestfi.normalize_public_ipv4(data.get("address")) or "",
            }
    except Exception:
        _LOGGER.debug("Finest stats: Finest Direct check failed", exc_info=True)
        return {
            "ok": False,
            "message": "Could not reach Finest. Check the internet connection.",
        }


async def fetch_config_backup_policy(hass, options: dict) -> dict[str, Any]:
    """Return {ok, upload_allowed?} from the stats backend policy endpoint."""
    norm = fstats.normalize_stats_options(options)
    if not fstats.stats_configured(norm):
        return {"ok": False, "message": "This home is not connected to Finest yet."}
    base = norm[fstats.CONF_STATS_BACKEND_URL].rstrip("/")
    token = norm[fstats.CONF_STATS_HOME_TOKEN]
    url = f"{base}/api/v1/config-backups/policy"
    session = async_get_clientsession(hass)
    try:
        async with session.get(
            url,
            headers=_headers(token),
            timeout=30,
        ) as resp:
            body = await resp.text()
            if resp.status >= 400:
                return {
                    "ok": False,
                    "status": resp.status,
                    "message": _connection_error_message(resp.status, body),
                }
            try:
                data = json.loads(body) if body else {}
            except Exception:
                data = {}
            return {
                "ok": True,
                # Fails closed (SEC-9): an empty or unexpected answer is a no.
                "upload_allowed": data.get("upload_allowed") is True,
            }
    except Exception:
        _LOGGER.debug("Finest stats: config backup policy fetch failed", exc_info=True)
        return {
            "ok": False,
            "message": "Could not reach Finest. Check the internet connection.",
        }

