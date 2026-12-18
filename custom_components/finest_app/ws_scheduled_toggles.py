"""WS handlers for scheduled on/off timers (`finest_app/*_scheduled_toggle`).

Part of Phase 7 Stage 3 -- the first WS-handler domain group extracted, chosen
because it's small (4 handlers), self-contained (only depends on
`scheduled_toggle_storage` and the ordinary `_authorize_session_user_or_error`
gate), and physically contiguous in the original `__init__.py`, making it a
good first cut to validate the Stage-3 approach (a `register_websocket_commands`
wrapper was considered, but since `websocket_api.websocket_command` already
decorates each function with everything `async_register_command` needs, a
plain move-and-reimport is enough -- same pattern as Stages 0-2).

Handlers:
- `ws_list_scheduled_toggles` -- list a home's scheduled toggles.
- `ws_set_scheduled_toggle` -- schedule an entity on/off after a delay. A
  limited member may only schedule what their allowlist covers
  (`member_access`), since the timer runs with a system context. A pending
  timer for the same device and direction is replaced only by whoever set it,
  an owner or a co-owner (SEC-19).
- `ws_cancel_scheduled_toggle` -- cancel a pending scheduled toggle.
- `ws_subscribe_scheduled_toggles` -- push updates over the
  `scheduled_toggle_storage.EVENT_SCHEDULED_TOGGLES_UPDATED` HA event, so
  clients don't need the more permissive generic `subscribe_events`.

`__init__.py` re-imports these 4 names and registers them exactly as before.
"""

from __future__ import annotations

import logging

import voluptuous as vol
from homeassistant.components import websocket_api

from . import member_access as fmember
from . import scheduled_toggle_storage as sched
from .owner_resident_storage import norm_username as _norm_username
from .ws_auth import (
    _session_own_names,
    _authorize_owner_or_error,
    _authorize_session_user_or_error,
    _load_config_store,
)

_LOGGER = logging.getLogger(__name__)

#: The doorbell's "let the next visitor in" switch opens the door at the next
#: ring, so a timer on it needs the per-person unlock permission (SEC-11).
_PRE_ARM_PREFIX = "switch.finest_doorbell_"
_PRE_ARM_SUFFIX = "_let_next_in"


def _is_doorbell_pre_arm(entity_id: str) -> bool:
    eid = str(entity_id or "").strip().lower()
    return eid.startswith(_PRE_ARM_PREFIX) and eid.endswith(_PRE_ARM_SUFFIX)


def _ha_allows_control(user, entity_id: str) -> bool:
    """Home Assistant's own answer: may this user control the entity?"""
    if user is None or not getattr(user, "is_active", False):
        return False
    if getattr(user, "is_admin", False):
        return True
    from homeassistant.auth.permissions.const import POLICY_CONTROL  # noqa: PLC0415

    try:
        return bool(user.permissions.check_entity(entity_id, POLICY_CONTROL))
    except Exception:  # noqa: BLE001 - no answer is no
        return False


async def _member_may_schedule(hass, user, entity_id: str, action: str) -> bool:
    """Everything a timer for ``entity_id`` must pass, at save and at fire.

    The timer switches with nobody signed in, so Home Assistant never applies
    the setter's permissions on its own: Home Assistant's (a user an
    administrator made read-only stays read-only, WS-MODULES-3), Finest's
    allowlist and inactive state (INJECTION-2), and the doorbell unlock
    permission for "let the next visitor in" (WS-MODULES-2).
    """
    if not _ha_allows_control(user, entity_id):
        return False
    scope = fmember.session_scope(hass, await _load_config_store(hass), user)
    if not scope.may_control(hass, entity_id):
        return False
    if action == "on" and _is_doorbell_pre_arm(entity_id):
        from .ws_system_automations import (  # noqa: PLC0415
            _doorbell_for_pre_arm,
            _doorbell_unlock_allowed,
        )

        return await _doorbell_unlock_allowed(
            hass, user, _doorbell_for_pre_arm(hass, entity_id)
        )
    return True


async def _fire_guard(hass, task: dict):
    """Asked by scheduled_toggle_storage before a timer switches anything.

    Timers fire long after they were set: by then the setter's access may have
    ended or narrowed. The call then runs as that user, so Home Assistant
    applies their permissions too and names them in the logbook.
    """
    from homeassistant.core import Context  # noqa: PLC0415

    from .ws_auth import _get_ha_user_for_username  # noqa: PLC0415

    user = None
    user_id = str(task.get("created_by_user_id") or "").strip()
    if user_id:
        user = await hass.auth.async_get_user(user_id)
    elif task.get("created_by"):
        # A timer saved before the user id was recorded.
        try:
            user = await _get_ha_user_for_username(hass, str(task["created_by"]))
        except Exception:  # noqa: BLE001
            user = None
    if user is None:
        return False, None
    entity_id = str(task.get("target_entity_id") or "")
    action = str(task.get("action") or "")
    if not await _member_may_schedule(hass, user, entity_id, action):
        return False, None
    return True, Context(user_id=user.id)


async def _tell_setter(hass, task: dict) -> None:
    """A timer that did not run, to the phones of whoever set it."""
    from . import _send_push_to_device_info  # noqa: PLC0415

    setter = _norm_username(str(task.get("created_by") or ""))
    tokens = hass.data.get(sched.DOMAIN, {}).get("push_tokens") or {}
    if not setter or not isinstance(tokens, dict):
        return
    entity_id = str(task.get("target_entity_id") or "")
    state = hass.states.get(entity_id)
    name = str((state.attributes if state else {}).get("friendly_name") or entity_id)
    for device in list(tokens.values()):
        if not isinstance(device, dict) or device.get("logged_out"):
            continue
        if _norm_username(str(device.get("username") or "")) != setter:
            continue
        await _send_push_to_device_info(
            hass,
            device,
            "Timer",
            f"{name} was not switched: it wasn't available when the timer ran out.",
            {"tag": f"finest_timer_{entity_id}"},
        )


def install_fire_guard(hass) -> None:
    root = hass.data.setdefault(sched.DOMAIN, {})
    root[sched.FIRE_GUARD_KEY] = _fire_guard
    root[sched.GAVE_UP_KEY] = _tell_setter


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/list_scheduled_toggles",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_list_scheduled_toggles(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    connection.send_result(msg["id"], {"tasks": sched.list_tasks(hass)})


async def _may_change_task(hass, connection, msg, ws_user, username: str) -> bool:
    """Whether this session may replace or cancel the pending timer.

    Yes when there is none, when they set it, or when they are an owner or
    co-owner (``_authorize_owner_or_error`` admits both). Timers from before
    ``created_by`` was recorded have no owner and stay open to everyone.
    """
    task = sched.get_task(
        hass, target_entity_id=msg["target_entity_id"], action=msg["action"]
    )
    created_by = _norm_username(str((task or {}).get("created_by") or ""))
    if not created_by:
        return True
    mine = await _session_own_names(hass, ws_user)
    if created_by in mine:
        return True
    _, owner_code, _owner_err = await _authorize_owner_or_error(
        hass, connection, msg, username
    )
    return not owner_code


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/set_scheduled_toggle",
        vol.Required("username"): str,
        vol.Required("target_entity_id"): str,
        vol.Required("action"): vol.In(("on", "off")),
        vol.Required("delay_seconds"): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=sched.MAX_DELAY_SECONDS)
        ),
    }
)
@websocket_api.async_response
async def ws_set_scheduled_toggle(hass, connection, msg):
    username = msg["username"]
    ws_user, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    # The timer fires with a system context, so a limited member's allowlist
    # (kinds of device, single devices, rooms) is checked here: Home Assistant
    # never sees who asked.
    entity_id = str(msg["target_entity_id"] or "").strip().lower()
    if hass.states.get(entity_id) is None:
        connection.send_error(
            msg["id"], "invalid_request", "There is no such device."
        )
        return
    if not await _member_may_schedule(hass, ws_user, entity_id, msg["action"]):
        connection.send_error(
            msg["id"],
            "not_allowed",
            "You can't control this device. Ask the home's owner to add it to "
            "what you can control.",
        )
        return
    # Setting a timer replaces the pending one for the same device and
    # direction, so it is held to the same rule as cancelling (SEC-19).
    if not await _may_change_task(hass, connection, msg, ws_user, username):
        connection.send_error(
            msg["id"],
            "forbidden",
            "Someone else set this timer. Only they, an owner or a co-owner can "
            "change it.",
        )
        return
    try:
        task = await sched.set_task(
            hass,
            target_entity_id=msg["target_entity_id"],
            action=msg["action"],
            delay_seconds=msg["delay_seconds"],
            created_by=username,
            created_by_user_id=str(getattr(ws_user, "id", "") or ""),
        )
    except ValueError as exc:
        connection.send_error(msg["id"], "invalid_request", str(exc))
        return
    except Exception:
        _LOGGER.exception("Finest: could not save the scheduled switch")
        connection.send_error(
            msg["id"], "save_failed", "Could not save the change. Try again."
        )
        return
    connection.send_result(msg["id"], {"task": task})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/cancel_scheduled_toggle",
        vol.Required("username"): str,
        vol.Required("target_entity_id"): str,
        vol.Required("action"): vol.In(("on", "off")),
    }
)
@websocket_api.async_response
async def ws_cancel_scheduled_toggle(hass, connection, msg):
    username = msg["username"]
    ws_user, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    # A timer belongs to whoever set it: they, an owner or a co-owner cancel
    # it, not any member who knows the entity (SEC-19).
    if not await _may_change_task(hass, connection, msg, ws_user, username):
        connection.send_error(
            msg["id"],
            "forbidden",
            "Only the person who set this timer, or an owner, can cancel it.",
        )
        return
    cancelled = await sched.cancel_task(
        hass,
        target_entity_id=msg["target_entity_id"],
        action=msg["action"],
    )
    connection.send_result(msg["id"], {"status": "success", "cancelled": cancelled})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/subscribe_scheduled_toggles",
    }
)
@websocket_api.async_response
async def ws_subscribe_scheduled_toggles(hass, connection, msg):
    """Push scheduled-toggle changes without the restricted generic subscribe_events."""

    @websocket_api.callback
    def _forward(event):
        connection.send_message(
            websocket_api.event_message(
                msg["id"],
                {
                    "event_type": getattr(
                        event,
                        "event_type",
                        sched.EVENT_SCHEDULED_TOGGLES_UPDATED,
                    ),
                    "data": dict(event.data or {}),
                },
            )
        )

    connection.subscriptions[msg["id"]] = hass.bus.async_listen(
        sched.EVENT_SCHEDULED_TOGGLES_UPDATED,
        _forward,
    )
    connection.send_result(msg["id"])


