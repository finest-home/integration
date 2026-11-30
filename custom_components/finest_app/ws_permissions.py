"""Owner-facing surface for per-member feature permissions.

``finest_app/get_member_permissions`` lists every household member with the
owner's overrides and the effective answer per key; ``set_member_permissions``
flips switches on one member. Both are owner-gated — the map governs members,
so members do not get to read each other's, let alone edit their own.

Enforcement itself lives in :mod:`permissions`; this module only moves the
stored map. The payload ``username`` is a routing hint under the invariant in
``docs/roles-and-authorization.md`` — identity always comes from the session.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api

from . import config_storage as fcfg
from . import owner_resident_storage as ors
from . import permissions as fperm
from . import session_storage as sess
from .ws_auth import _authorize_owner_or_error, _load_config_store

_LOGGER = logging.getLogger(__name__)


def _member_wire_row(hass, data: dict, storage_key: str, entry: dict) -> dict:
    return {
        "username": storage_key,
        "display_name": str(entry.get("display_name") or "").strip(),
        "user_type": ors.infer_slot_user_type(storage_key, entry),
        "overrides": fperm.normalize_feature_permissions(
            entry.get("feature_permissions")
        ),
        "effective": {
            key: fperm.allowed_for_entry(entry, storage_key, key)
            for key in fperm.ALL_PERMISSIONS
        },
    }


def _member_rows(hass, data: dict) -> list[dict]:
    rows: list[dict] = []
    for storage_key, entry in data.items():
        if not isinstance(storage_key, str) or not fcfg.is_user_storage_key(
            storage_key
        ):
            continue
        if not isinstance(entry, dict):
            continue
        # Owners are not rows here: their answer is always yes and the map
        # deliberately cannot say otherwise.
        if sess._username_is_configured_owner_or_co_owner(
            data, hass, storage_key
        ):
            continue
        rows.append(_member_wire_row(hass, data, storage_key, entry))
    rows.sort(key=lambda row: (row["user_type"], row["username"]))
    return rows


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/get_member_permissions",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_get_member_permissions(hass, connection, msg):
    _, code, err = await _authorize_owner_or_error(
        hass, connection, msg, msg["username"]
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    data = await _load_config_store(hass)
    connection.send_result(
        msg["id"],
        {
            "keys": list(fperm.ALL_PERMISSIONS),
            "members": _member_rows(hass, data),
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/set_member_permissions",
        vol.Required("username"): str,
        vol.Required("target_username"): str,
        # key -> bool sets an override; key -> None clears it back to the
        # role default. Validated by hand below: unknown keys are refused
        # rather than silently dropped, so a typo'd app cannot believe it
        # locked something.
        vol.Required("permissions"): dict,
    }
)
@websocket_api.async_response
async def ws_set_member_permissions(hass, connection, msg):
    _, code, err = await _authorize_owner_or_error(
        hass, connection, msg, msg["username"]
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return

    changes: dict[str, Any] = {
        # An older app may still send a removed key: ignored, not refused.
        key: value
        for key, value in msg["permissions"].items()
        if key not in fperm.RETIRED_PERMISSIONS
    }
    for key, value in changes.items():
        if key not in fperm.ALL_PERMISSIONS:
            connection.send_error(
                msg["id"], "invalid_request", f"Unknown permission: {key}."
            )
            return
        if value is not None and not isinstance(value, bool):
            connection.send_error(
                msg["id"], "invalid_request", f"Permission {key} must be on or off."
            )
            return

    data = await _load_config_store(hass)
    target = str(msg["target_username"] or "").strip()
    storage_key, entry = sess._resolve_user_storage_key_and_entry(
        data, hass, target
    )
    if entry is None:
        connection.send_error(msg["id"], "not_found", "This member no longer exists.")
        return
    if sess._username_is_configured_owner_or_co_owner(data, hass, storage_key):
        connection.send_error(
            msg["id"], "invalid_request", "Owners always hold every permission."
        )
        return

    overrides = fperm.normalize_feature_permissions(
        entry.get("feature_permissions")
    )
    for key, value in changes.items():
        if value is None:
            overrides.pop(key, None)
        else:
            overrides[key] = bool(value)
    entry["feature_permissions"] = overrides
    entry["updated_at"] = time.time()
    data[storage_key] = entry
    await sess._persist_config_store(hass, data)
    # Open family calendar subscriptions re-check calendar.view on this.
    from .ws_family_calendar import EVENT_MEMBER_PERMISSIONS_UPDATED  # noqa: PLC0415

    hass.bus.async_fire(EVENT_MEMBER_PERMISSIONS_UPDATED, {"username": storage_key})
    if fperm.PERMISSION_VOICE in changes:
        from .ws_voice import notify_member_voice_changed  # noqa: PLC0415

        notify_member_voice_changed(hass)
    connection.send_result(
        msg["id"], {"member": _member_wire_row(hass, data, storage_key, entry)}
    )


def register_websocket_commands(hass) -> None:
    websocket_api.async_register_command(hass, ws_get_member_permissions)
    websocket_api.async_register_command(hass, ws_set_member_permissions)
