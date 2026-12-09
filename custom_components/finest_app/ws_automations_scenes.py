"""Automation config and scene config WebSocket handlers.

Phase 7 Stage 3e-iv extraction from ``__init__.py``.

11 of the 15 handlers in this domain are cleanly self-contained (only
touching ``owner_ha_proxy``/``automation_notification_storage``/
``scene_bootstrap`` plus the already-standalone authorization helpers in
``ws_auth``), so they moved here.

Four handlers stayed behind in ``__init__.py`` because they depend on
helpers that are themselves resident in ``__init__.py`` and either used
broadly by not-yet-migrated regions, or coupled to the shared config store
in a way that would force a circular import if moved:

- ``ws_set_automation_notification_mutes`` touches ``_load_merged_config``/
  ``_store_merged_config``/``_resolve_storage_key_from_candidates`` — the
  same config-core helpers deferred throughout Stage 3e (see
  ``ws_entity_labels_photos.py`` for the identical reasoning).
- ``ws_upsert_automation_config`` calls
  ``_ensure_related_visibility_for_wizard_automation``, which reads/writes
  the shared ``__global__`` config-store entry's related-devices allowlist
  (``_normalize_related_device_ids`` et al. have call sites well outside
  this domain).
- ``ws_list_wizard_automation_summaries`` calls the sibling
  ``_ensure_related_visibility_for_all_wizard_automations`` for the same
  reason.
- ``ws_upsert_scene_config`` calls ``_resolve_session_slot_person`` and
  ``_user_type_for_person_from_storage``, both of which have call sites in
  the not-yet-migrated people/access (Stage 3e-vii) and config-core
  (Stage 3e-viii) regions.

All four are expected to land when Stage 3e-viii extracts the remaining
config-core helpers, at which point they can move here (or a sibling
module) without a circular import.
"""

from __future__ import annotations

import logging

from homeassistant.components import websocket_api
import voluptuous as vol

from . import automation_notification_storage as anotif
from . import automation_scope
from . import owner_ha_proxy as ohp
from . import scene_bootstrap
from . import owner_resident_storage as ors
from .ws_auth import (
    _authorize_owner_or_error,
    _authorize_scene_upsert_or_error,
    _authorize_session_user_or_error,
    _find_slot_storage_key_for_session,
    _get_user_entry,
    _load_config_store,
    scene_creator_user_id,
    set_scene_creator_user_id,
)
from .session_storage import _persist_config_store
from .ws_common import _is_guest_username

DOMAIN = "finest_app"
_LOGGER = logging.getLogger(__name__)


#: Who an automation's push goes to: the owner's business. Install ids in
#: particular fed WS-INIT-A-4 and LEADS-INTEGRATION-8 (LEADS-INTEGRATION-10).
_ROUTING_KEYS = ("target_usernames", "target_device_ids")


def _without_webhook_ids(value):
    if isinstance(value, dict):
        return {
            k: ("" if k == "webhook_id" else _without_webhook_ids(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_without_webhook_ids(v) for v in value]
    return value


def _without_routing(row):
    if not isinstance(row, dict):
        return row
    return {k: v for k, v in row.items() if k not in _ROUTING_KEYS}


async def _session_is_owner(hass, connection, msg, username: str) -> bool:
    _, owner_code, _err = await _authorize_owner_or_error(hass, connection, msg, username)
    return not owner_code


async def _session_is_guest(hass, connection, msg, ws_user, username: str) -> bool:
    """A guest by their row's type, not by name (WS-MODULES-4).

    The check used to be the name pattern ``guestN``, which no guest has: a
    guest's login is the name the owner chose. An owner or co-owner is never
    refused.
    """
    data = await _load_config_store(hass)
    key = _find_slot_storage_key_for_session(hass, data, ws_user)
    entry = _get_user_entry(data, key) if key else None
    is_guest = _is_guest_username(username) or (
        isinstance(entry, dict) and ors.infer_slot_user_type(key, entry) == "guest"
    )
    if not is_guest:
        return False
    _, owner_code, _err = await _authorize_owner_or_error(hass, connection, msg, username)
    return bool(owner_code)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/get_automation_config",
        vol.Required("username"): str,
        vol.Optional("automation_id"): str,
        vol.Optional("entity_id"): str,
    }
)
@websocket_api.async_response
async def ws_get_automation_config(hass, connection, msg):
    username = msg["username"]
    # Read-only: residents and owners may view automation configs (the app
    # renders a read-only editor for non-owners). Guests may not: a full
    # automation config names every entity, trigger and notification text in
    # the house, more than a visitor needs (SEC-19). Mutations (upsert/delete)
    # remain owner-only.
    ws_user, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    if await _session_is_guest(hass, connection, msg, ws_user, username):
        connection.send_error(
            msg["id"], "forbidden", "Guests cannot view automation settings."
        )
        return

    automation_id = str(msg.get("automation_id") or "").strip() or None
    entity_id = str(msg.get("entity_id") or "").strip().lower() or None
    if not automation_id and not entity_id:
        connection.send_error(
            msg["id"], "invalid_request", "No automation was selected."
        )
        return

    config = await ohp.get_automation_config(
        hass, automation_id=automation_id, entity_id=entity_id
    )
    if config is None:
        connection.send_error(msg["id"], "not_found", "This automation no longer exists.")
        return
    if not await _session_is_owner(hass, connection, msg, username):
        # A webhook id is the whole credential for its trigger: a member at
        # home who read it rang a webhook doorbell at will, unlocking inside
        # the auto-unlock window (LEADS-INTEGRATION-7).
        config = _without_webhook_ids(config)
    connection.send_result(msg["id"], {"config": config})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/upsert_automation_notification_config",
        vol.Required("username"): str,
        vol.Required("automation_key"): str,
        vol.Required("config"): dict,
    }
)
@websocket_api.async_response
async def ws_upsert_automation_notification_config(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return
    try:
        saved = await anotif.upsert_config(
            hass, msg["automation_key"], dict(msg.get("config") or {})
        )
    except ValueError as exc:
        connection.send_error(msg["id"], "invalid_request", str(exc))
        return
    except Exception:
        _LOGGER.exception("Finest: could not save the automation's notification settings")
        connection.send_error(
            msg["id"], "save_failed", "Could not save the change. Try again."
        )
        return
    connection.send_result(
        msg["id"],
        {
            "automation_key": anotif.normalize_automation_key(msg["automation_key"]),
            "config": saved,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/get_automation_notification_config",
        vol.Required("username"): str,
        vol.Required("automation_key"): str,
    }
)
@websocket_api.async_response
async def ws_get_automation_notification_config(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    key = anotif.normalize_automation_key(msg["automation_key"])
    stored = await anotif.get_config(hass, key)
    config = stored or anotif.normalize_config({})
    if not await _session_is_owner(hass, connection, msg, username):
        config = _without_routing(config)
    connection.send_result(msg["id"], {"automation_key": key, "config": config})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/list_notification_sounds_in_use",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_list_notification_sounds_in_use(hass, connection, msg):
    """The sounds the household's automations use, per platform, for any
    signed-in member: an iPhone copies the ones it lacks so a push plays them."""
    _, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, msg["username"]
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    connection.send_result(msg["id"], await anotif.sounds_in_use(hass))


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/subscribe_notification_sounds",
    }
)
@websocket_api.async_response
async def ws_subscribe_notification_sounds(hass, connection, msg):
    """Tells an open app when the sounds in use may have changed, so it can
    re-read them; generic subscribe_events is restricted for most users."""

    @websocket_api.callback
    def _forward(event):
        connection.send_message(
            websocket_api.event_message(
                msg["id"], {"event_type": anotif.SOUNDS_CHANGED_EVENT, "data": {}}
            )
        )

    connection.subscriptions[msg["id"]] = hass.bus.async_listen(
        anotif.SOUNDS_CHANGED_EVENT, _forward
    )
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/list_automation_notification_configs",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_list_automation_notification_configs(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    rows = await anotif.list_merged_configs(hass)
    if not await _session_is_owner(hass, connection, msg, username):
        rows = [_without_routing(r) for r in rows]
    connection.send_result(msg["id"], {"automations": rows})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/list_wizard_automation_entity_ids",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_list_wizard_automation_entity_ids(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    entity_ids = await ohp.list_wizard_automation_entity_ids(hass)
    connection.send_result(msg["id"], {"entity_ids": entity_ids})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/delete_automation_notification_config",
        vol.Required("username"): str,
        vol.Required("automation_key"): str,
    }
)
@websocket_api.async_response
async def ws_delete_automation_notification_config(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return
    deleted = await anotif.delete_config(hass, msg["automation_key"])
    if not deleted:
        connection.send_error(msg["id"], "not_found", "These notification settings no longer exist.")
        return
    connection.send_result(msg["id"], {"status": "success"})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/get_scene_config",
        vol.Required("username"): str,
        vol.Optional("scene_id"): str,
        vol.Optional("entity_id"): str,
    }
)
@websocket_api.async_response
async def ws_get_scene_config(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return

    scene_id = str(msg.get("scene_id") or "").strip() or None
    entity_id = str(msg.get("entity_id") or "").strip().lower() or None
    if not scene_id and not entity_id:
        connection.send_error(
            msg["id"], "invalid_request", "No scene was selected."
        )
        return

    config = await scene_bootstrap.get_scene_config(
        hass, scene_id=scene_id, entity_id=entity_id
    )
    if config is None:
        connection.send_error(msg["id"], "not_found", "This scene no longer exists.")
        return
    connection.send_result(msg["id"], {"config": config})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/list_scene_configs",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_list_scene_configs(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return

    scene_ids = await scene_bootstrap.list_finest_custom_scene_config_ids(hass)
    scenes = await scene_bootstrap.list_finest_custom_scene_configs(hass)
    connection.send_result(
        msg["id"],
        {
            "scene_ids": scene_ids,
            "entity_ids": [f"scene.{sid}" for sid in scene_ids],
            "scenes": scenes,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/delete_scene_config",
        vol.Required("username"): str,
        vol.Required("scene_id"): str,
    }
)
@websocket_api.async_response
async def ws_delete_scene_config(hass, connection, msg):
    username = msg["username"]
    scene_id = str(msg.get("scene_id") or "").strip().lower()
    if not scene_id:
        connection.send_error(msg["id"], "invalid_request", "No scene was selected.")
        return
    if not scene_bootstrap.is_finest_custom_scene_config_id(scene_id):
        connection.send_error(
            msg["id"],
            "forbidden",
            "Only your own Finest scenes can be deleted here.",
        )
        return

    _, code, err = await _authorize_scene_upsert_or_error(
        hass, connection, msg, username, scene_id
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return

    try:
        await scene_bootstrap.delete_scene_config(hass, scene_id)
        data = await _load_config_store(hass)
        if scene_creator_user_id(data, scene_id):
            set_scene_creator_user_id(data, scene_id, None)
            await _persist_config_store(hass, data)
    except KeyError:
        connection.send_error(msg["id"], "not_found", "This scene no longer exists.")
        return
    except ValueError as exc:
        connection.send_error(msg["id"], "forbidden", str(exc))
        return
    except Exception:
        _LOGGER.exception("Finest: could not delete scene %s", scene_id)
        connection.send_error(
            msg["id"], "delete_failed", "Could not delete it. Try again."
        )
        return

    connection.send_result(
        msg["id"],
        {
            "status": "success",
            "scene_id": scene_id,
            "entity_id": f"scene.{scene_id}",
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/delete_automation_config",
        vol.Required("username"): str,
        vol.Required("automation_id"): str,
    }
)
@websocket_api.async_response
async def ws_delete_automation_config(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return

    automation_id = str(msg.get("automation_id") or "").strip()
    if not automation_id:
        connection.send_error(msg["id"], "invalid_request", "No automation was selected.")
        return
    if automation_scope.is_system_automation_id(automation_id):
        # The alarm's, the doorbell's: removed with their own commands, which
        # also clear what they own. Nothing rebuilt one deleted here (SEC-59).
        connection.send_error(
            msg["id"],
            "forbidden",
            "This automation belongs to Finest and cannot be deleted here.",
        )
        return

    try:
        await ohp.delete_automation_config(hass, automation_id)
        await anotif.delete_config(hass, automation_id)
    except KeyError:
        connection.send_error(msg["id"], "not_found", "This automation no longer exists.")
        return
    except Exception:
        _LOGGER.exception("Finest: could not delete automation %s", automation_id)
        connection.send_error(
            msg["id"], "delete_failed", "Could not delete it. Try again."
        )
        return

    connection.send_result(msg["id"], {"status": "success", "automation_id": automation_id})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/validate_automation_config",
        vol.Required("username"): str,
        vol.Optional("triggers"): object,
        vol.Optional("conditions"): object,
        vol.Optional("actions"): object,
    }
)
@websocket_api.async_response
async def ws_validate_automation_config(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return

    result = await ohp.validate_automation_config_sections(
        hass,
        triggers=msg.get("triggers"),
        conditions=msg.get("conditions"),
        actions=msg.get("actions"),
    )
    connection.send_result(msg["id"], result)
