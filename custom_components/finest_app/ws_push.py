"""WS handler(s) for the push-notification device registry.

Part of Phase 7 Stage 3d. Only `ws_list_household_push_targets` moves here.
`ws_register_push_token` and `ws_unregister_push_token` were the other two
handlers originally scoped for this stage, but closure-checking them (the
same check that split Stage 3c's backups into "storage-only" vs.
"config-coupled") found they are not push-storage-only: registering fires
`_async_clear_layout_sync_push_disconnect` and unregistering calls
`_persist_dashboard_layout_session_end_cleanup`, both of which read/write the
live per-device dashboard config via `_load_config_store`/`_load_merged_config`/
`_store_merged_config`/`_persist_config_store` -- the same config/dashboard
internals `ws_get_config`/`ws_save_config`/`ws_restore_dashboard_backup`
depend on. That coupling exists because a push token's lifecycle doubles as
the signal for "this device's dashboard-sync-group membership is still
alive" (see `LAYOUT_SYNC_PUSH_DISCONNECT_GRACE_SEC`), so registering/
unregistering push and touching dashboard-layout state happen in the same
transaction. Moving just the WS-handler shell without its config dependency
would either duplicate that logic or import back into `__init__.py` -- both
worse than leaving these two handlers with the config/dashboard domain they
are actually entangled with, to be extracted together in Stage 3e.

`ws_list_household_push_targets` has no such coupling: it only reads the
in-memory `push_tokens` registry HA already holds in `hass.data[DOMAIN]`, so
it moves cleanly on its own.

`__init__.py` re-imports and registers it exactly as before.
"""

from __future__ import annotations

import logging

import voluptuous as vol
from homeassistant.components import websocket_api

from .ws_auth import _authorize_owner_or_error
from .ws_common import _norm_username

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/list_household_push_targets",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_list_household_push_targets(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return

    tokens = hass.data.get(DOMAIN, {}).get("push_tokens", {}) or {}
    seen: set[str] = set()
    devices: list[dict] = []
    usernames: set[str] = set()
    for info in tokens.values():
        if not isinstance(info, dict):
            continue
        did = str(info.get("device_id") or "").strip()
        if not did or did in seen:
            continue
        apns = str(info.get("apns_token") or "").strip()
        fcm = str(info.get("fcm_token") or "").strip()
        if not apns and not fcm:
            continue
        seen.add(did)
        uname = _norm_username(str(info.get("username") or ""))
        if uname:
            usernames.add(uname)
        devices.append(
            {
                "device_id": did,
                "device_name": str(info.get("device_name") or ""),
                "platform": str(info.get("platform") or ""),
                "username": uname,
                "push_display_name": str(info.get("push_display_name") or ""),
            }
        )
    devices.sort(
        key=lambda row: (
            str(row.get("username") or ""),
            str(row.get("device_name") or "").lower(),
        )
    )
    connection.send_result(
        msg["id"],
        {
            "devices": devices,
            "usernames": sorted(usernames),
        },
    )
