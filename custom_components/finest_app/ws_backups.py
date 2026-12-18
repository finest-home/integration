"""WS handlers for backup storage/administration: dashboard-layout backups
(per user/device) and whole-config backups (admin-scoped snapshots of the
config store).

Part of Phase 7 Stage 3c. Seven of the eight `finest_app/*_backup*` handlers
move here; `ws_restore_dashboard_backup` stays in `__init__.py` because it
does not merely read/write `backup_storage.py` -- it also merges the restored
layout back into the live per-device config (`_load_merged_config`,
`_apply_debug_layout_snapshot_to_device`, `_persist_layout_bundle_to_sync_group`,
`_reconcile_shared_dashboard_storage`, `_store_merged_config`, ...), the same
config/dashboard internals `ws_get_config`/`ws_save_config` depend on. Moving
it here would either duplicate that surface or import back into `__init__.py`
-- both worse than leaving one handler alongside the config domain it actually
belongs to, to be extracted together with it in Stage 3e.

The remaining seven only need: `backup_storage` (`fbackup`, already
standalone), `_require_ha_admin`/`_norm_username`/`_session_identity_candidates`
(from `ws_common`), and `_load_config_store` (from `ws_auth`, called once in
`ws_restore_config_backup` purely to force a cache refresh after
`invalidate_split_store_cache` -- the return value is discarded).

`__init__.py` re-imports all seven and registers them exactly as before.
"""

from __future__ import annotations

import logging
import time

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import callback
from homeassistant.helpers.event import async_track_time_change

from . import backup_storage as fbackup
from .ws_auth import _authorize_session_user_or_error, _load_config_store
from .ws_common import _require_ha_admin

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"

BACKUP_LIST_CACHE_SEC = 60
BACKUP_LIST_CACHE_MAX = 64
_BACKUP_LIST_CACHE_KEY = "dashboard_backup_list_cache"


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/list_dashboard_backups",
        vol.Required("username"): str,
        vol.Required("device_id"): str,
    }
)
@websocket_api.async_response
async def ws_list_dashboard_backups(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return

    device_id = str(msg.get("device_id", "") or "").strip()
    if not device_id:
        connection.send_error(
            msg["id"], "invalid_device", "The device is missing."
        )
        return

    if len(device_id) > 128:
        connection.send_error(msg["id"], "invalid_device", "The device id is too long.")
        return
    # Each listing loads every stored snapshot of the whole home. Asked again
    # within the minute, a member gets the list they were just given (SEC-63).
    cache = hass.data.setdefault(DOMAIN, {}).setdefault(_BACKUP_LIST_CACHE_KEY, {})
    cache_key = (str(getattr(connection.user, "id", "") or ""), username, device_id)
    now = time.monotonic()
    held = cache.get(cache_key)
    if isinstance(held, tuple) and now - held[0] < BACKUP_LIST_CACHE_SEC:
        connection.send_result(msg["id"], {"backups": held[1]})
        return
    backups = await fbackup.async_list_dashboard_backups(hass, username, device_id)
    for stale in [k for k, v in cache.items() if now - v[0] >= BACKUP_LIST_CACHE_SEC]:
        cache.pop(stale, None)
    if len(cache) < BACKUP_LIST_CACHE_MAX:
        cache[cache_key] = (now, backups)
    connection.send_result(msg["id"], {"backups": backups})


@websocket_api.websocket_command(
    {vol.Required("type"): "finest_app/list_config_backups"}
)
@websocket_api.async_response
async def ws_list_config_backups(hass, connection, msg):
    if not _require_ha_admin(connection):
        connection.send_error(msg["id"], "forbidden", "Only an administrator can do this.")
        return
    backups, settings = await fbackup.async_list_config_backups(hass)
    connection.send_result(
        msg["id"],
        {
            "backups": backups,
            "settings": settings,
            "scopes": [
                {"id": scope, "label": fbackup.SCOPE_LABELS[scope]}
                for scope in sorted(fbackup.VALID_SCOPES)
            ],
        },
    )


@websocket_api.websocket_command(
    {vol.Required("type"): "finest_app/get_config_backup_cloud_policy"}
)
@websocket_api.async_response
async def ws_get_config_backup_cloud_policy(hass, connection, msg):
    """Whether Finest takes a copy. Asked on its own: it waits for the cloud,
    and the panel's form stood on made-up values until it answered (GAPS-4)."""
    if not _require_ha_admin(connection):
        connection.send_error(msg["id"], "forbidden", "Only an administrator can do this.")
        return
    cloud_policy = {
        "stats_configured": False,
        "upload_allowed": None,
        "ok": False,
    }
    try:
        from . import stats_client as fstats_client
        from . import stats_settings as fstats

        options = await fstats.get_from_global(hass)
        stats_ok = fstats.stats_configured(options)
        cloud_policy["stats_configured"] = stats_ok
        if stats_ok:
            policy = await fstats_client.fetch_config_backup_policy(hass, options)
            cloud_policy["ok"] = bool(policy.get("ok"))
            if policy.get("ok"):
                cloud_policy["upload_allowed"] = bool(policy.get("upload_allowed"))
    except Exception:
        pass
    connection.send_result(msg["id"], {"cloud_policy": cloud_policy})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/get_config_backup_diff",
        vol.Required("backup_id"): str,
        vol.Required("scope"): vol.In(sorted(fbackup.VALID_SCOPES)),
    }
)
@websocket_api.async_response
async def ws_get_config_backup_diff(hass, connection, msg):
    if not _require_ha_admin(connection):
        connection.send_error(msg["id"], "forbidden", "Only an administrator can do this.")
        return
    backup_id = str(msg.get("backup_id", "") or "").strip()
    scope = str(msg.get("scope", "") or "").strip()
    if not backup_id:
        connection.send_error(
            msg["id"], "invalid_backup", "No backup was selected."
        )
        return
    diff = await fbackup.async_get_config_backup_diff(hass, backup_id, scope)
    if diff is None:
        connection.send_error(msg["id"], "not_found", "Backup not found.")
        return
    connection.send_result(msg["id"], diff)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/restore_config_backup",
        vol.Required("backup_id"): str,
        vol.Required("scope"): vol.In(sorted(fbackup.VALID_SCOPES)),
    }
)
@websocket_api.async_response
async def ws_restore_config_backup(hass, connection, msg):
    if not _require_ha_admin(connection):
        connection.send_error(msg["id"], "forbidden", "Only an administrator can do this.")
        return
    backup_id = str(msg.get("backup_id", "") or "").strip()
    scope = str(msg.get("scope", "") or "").strip()
    if not backup_id:
        connection.send_error(
            msg["id"], "invalid_backup", "No backup was selected."
        )
        return
    try:
        ok = await fbackup.async_restore_scoped_config(hass, backup_id, scope)
    except fbackup.SnapshotTooOldForScopeError:
        connection.send_error(
            msg["id"],
            "backup_too_old_for_partial_restore",
            "This backup is from before Finest kept each member in a folder of "
            "their own. Restore it in full, or choose a newer backup.",
        )
        return
    if not ok:
        connection.send_error(msg["id"], "not_found", "Backup not found.")
        return
    fbackup.invalidate_split_store_cache(hass)
    await _load_config_store(hass)
    hass.bus.async_fire("finest_app_config_backup_restored", {"scope": scope})
    connection.send_result(msg["id"], {"status": "success", "scope": scope})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/save_config_backup_settings",
        vol.Optional("enabled"): bool,
        vol.Optional("cloud_upload_enabled"): bool,
        vol.Optional("max_automated_backups"): vol.All(vol.Coerce(int), vol.Range(min=1, max=30)),
        vol.Optional("schedule_hour"): vol.All(vol.Coerce(int), vol.Range(min=0, max=23)),
        vol.Optional("schedule_minute"): vol.All(vol.Coerce(int), vol.Range(min=0, max=59)),
    }
)
@websocket_api.async_response
async def ws_save_config_backup_settings(hass, connection, msg):
    if not _require_ha_admin(connection):
        connection.send_error(msg["id"], "forbidden", "Only an administrator can do this.")
        return
    current = await fbackup.async_get_backup_settings(hass)
    updates = {
        k: msg[k]
        for k in (
            "enabled",
            "cloud_upload_enabled",
            "max_automated_backups",
            "schedule_hour",
            "schedule_minute",
        )
        if k in msg
    }
    saved = await fbackup.async_save_backup_settings(hass, {**current, **updates})
    await fbackup.async_configure_backup_scheduler(hass, async_track_time_change, callback)
    connection.send_result(msg["id"], {"status": "success", "settings": saved})


@websocket_api.websocket_command(
    {vol.Required("type"): "finest_app/create_config_backup"}
)
@websocket_api.async_response
async def ws_create_config_backup(hass, connection, msg):
    if not _require_ha_admin(connection):
        connection.send_error(msg["id"], "forbidden", "Only an administrator can do this.")
        return
    backup_id = await fbackup.async_create_manual_snapshot(hass)
    if not backup_id:
        connection.send_error(msg["id"], "create_failed", "Could not create backup.")
        return
    connection.send_result(msg["id"], {"status": "success", "backup_id": backup_id})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/delete_config_backup",
        vol.Required("backup_id"): str,
    }
)
@websocket_api.async_response
async def ws_delete_config_backup(hass, connection, msg):
    if not _require_ha_admin(connection):
        connection.send_error(msg["id"], "forbidden", "Only an administrator can do this.")
        return
    backup_id = str(msg.get("backup_id", "") or "").strip()
    if not backup_id:
        connection.send_error(
            msg["id"], "invalid_backup", "No backup was selected."
        )
        return
    ok = await fbackup.async_delete_manual_backup(hass, backup_id)
    if not ok:
        connection.send_error(
            msg["id"],
            "not_found",
            "This backup no longer exists or cannot be deleted.",
        )
        return
    connection.send_result(msg["id"], {"status": "success"})
