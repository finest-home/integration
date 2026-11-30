"""WS handlers for the family calendar (``finest_app/calendar_*``).

The app's calendar backend (``docs/family-calendar.md``). Every command is
session-gated — the payload ``username`` is a routing hint, identity comes
from the session — and then checked against the member permissions
``calendar.view`` (reads, the subscription, the export) or ``calendar.edit``
(writes). Owners and co-owners always pass; guests see but do not edit by
default; the owner can change both per person (``ws_permissions``) or at
invite time.

This is the only place the permissions are enforced. The
``calendar.finest_family`` entity (:mod:`.calendar`) is Home Assistant's,
and Home Assistant lets every user read it, and every user who may control
it edit it when the owner switched HA editing on (a limited member only when
their allowlist covers it) — see the doc's "Design and reasoning".

Handlers:
- ``ws_calendar_list`` -- events in a window, all events, or changes since a
  cursor (phone mirrors).
- ``ws_calendar_save`` -- create or replace one event.
- ``ws_calendar_delete`` -- delete an event, or skip one occurrence.
- ``ws_calendar_split`` -- "this and future events".
- ``ws_calendar_subscribe`` -- forward changes; stops when view is withdrawn.
- ``ws_calendar_set_alert`` -- one alert: your own (anyone who can see the
  calendar), or everyone's / another person's (owners and co-owners).
- ``ws_calendar_get_settings`` -- what this member may do, and whether Home
  Assistant shows or edits the calendar.
- ``ws_calendar_export_ics`` -- the calendar as an .ics file.

Registered via :func:`register_websocket_commands`; gated on
``CAPABILITY_FAMILY_CALENDAR``.
"""

from __future__ import annotations

import asyncio
import logging

import voluptuous as vol
from homeassistant.components import websocket_api

from . import family_calendar as fcal
from . import permissions as fperm
from .ws_auth import (
    _authorize_session_user_or_error,
    _find_guest_slot_person_id_for_session,
    _load_config_store,
    _resolve_person_entity_for_session_user,
)

_LOGGER = logging.getLogger(__name__)

#: Fired by ``ws_permissions`` (and the invite flow) after a member's
#: feature permissions change, so open calendar subscriptions re-check.
EVENT_MEMBER_PERMISSIONS_UPDATED = "finest_app_member_permissions_updated"
EVENT_CALENDAR_REVOKED = "finest_app_family_calendar_revoked"

_SAVE_FAILED = "Could not save the change. Try again."
_VIEW_DENIED = "The family calendar is switched off for you."
_EDIT_DENIED = "You can see the family calendar but not change it."
_ALERTS_DENIED = "Only the home's owners can set alerts for other people."


def _required(permission: str | None) -> tuple[str, ...]:
    """Editing needs seeing as well: a member the owner hid the calendar
    from must not write into it blind, even with ``calendar.edit`` left on."""
    if permission is None:
        return ()
    if permission == fperm.PERMISSION_CALENDAR_EDIT:
        return (fperm.PERMISSION_CALENDAR_VIEW, fperm.PERMISSION_CALENDAR_EDIT)
    return (permission,)


async def _gate(hass, connection, msg, permission: str | None):
    """Session gate, then ``permission`` (edit implies view); sends the
    error itself and returns None when refused."""
    ws_user, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, msg["username"]
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return None
    for key in _required(permission):
        if not await fperm.async_user_allowed(hass, ws_user, key):
            connection.send_error(
                msg["id"],
                "permission_denied",
                _VIEW_DENIED if key == fperm.PERMISSION_CALENDAR_VIEW else _EDIT_DENIED,
            )
            return None
    return ws_user


async def _creator_person(hass, ws_user) -> str | None:
    """The session's ``person.*`` for ``created_by`` (never the payload)."""
    try:
        person = await _resolve_person_entity_for_session_user(hass, ws_user)
        if not person:
            data = await _load_config_store(hass)
            person = _find_guest_slot_person_id_for_session(hass, data, ws_user)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - an unknown creator is not an error
        _LOGGER.debug("Finest calendar: could not resolve the creator", exc_info=True)
        return None
    person = str(person or "").strip().lower()
    return person if person.startswith("person.") else None


async def _alert_editor(hass, ws_user, creator: str | None) -> str | None:
    """Whose alerts this session's save may change (``fcal._merged_alerts``):
    all of them for an owner or co-owner, otherwise only the member's own."""
    if await fperm.async_user_runs_household(hass, ws_user):
        return fcal.ALERT_EDITOR_ALL
    return creator


def _wall_clock_or_error(connection, msg, key: str):
    value = fcal.parse_wall_clock(msg.get(key))
    if value is None:
        connection.send_error(
            msg["id"], "invalid_request", f"The {key.replace('_', ' ')} time is not valid."
        )
    return value


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/calendar_list",
        vol.Required("username"): str,
        vol.Optional("from"): str,
        vol.Optional("to"): str,
        vol.Optional("changed_since"): str,
    }
)
@websocket_api.async_response
async def ws_calendar_list(hass, connection, msg):
    if await _gate(hass, connection, msg, fperm.PERMISSION_CALENDAR_VIEW) is None:
        return
    has_from, has_to = "from" in msg, "to" in msg
    try:
        # Before reading: anything saved meanwhile is newer than the cursor.
        cursor = await fcal.async_cursor(hass)
        now = fcal.utc_now()
        if "changed_since" in msg:
            since = fcal.parse_utc(msg["changed_since"])
            if since is None:
                connection.send_error(
                    msg["id"], "invalid_request", "The sync cursor is not valid."
                )
                return
            events, deleted, full = await fcal.async_changes_since(hass, since, now)
            connection.send_result(
                msg["id"],
                {
                    "events": events,
                    "deleted_ids": deleted,
                    "full_resync": full,
                    "server_time": cursor.isoformat(),
                },
            )
            return
        if has_from != has_to:
            connection.send_error(
                msg["id"], "invalid_request", "Send both the start and the end of the range."
            )
            return
        events = await fcal.async_list_events(hass)
        if has_from:
            frm = _wall_clock_or_error(connection, msg, "from")
            if frm is None:
                return
            to = _wall_clock_or_error(connection, msg, "to")
            if to is None:
                return
            if to <= frm or to - frm > fcal.MAX_LIST_WINDOW:
                connection.send_error(
                    msg["id"],
                    "invalid_request",
                    "The range has to end after it starts and span at most 400 days.",
                )
                return
            events = fcal.events_in_range(events, frm, to)
    except asyncio.CancelledError:
        raise
    except Exception:
        _LOGGER.exception("Finest calendar: could not list events")
        connection.send_error(msg["id"], "save_failed", "Could not load the calendar. Try again.")
        return
    connection.send_result(
        msg["id"],
        {"events": events, "full_resync": False, "server_time": cursor.isoformat()},
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/calendar_save",
        vol.Required("username"): str,
        vol.Required("event"): dict,
    }
)
@websocket_api.async_response
async def ws_calendar_save(hass, connection, msg):
    ws_user = await _gate(hass, connection, msg, fperm.PERMISSION_CALENDAR_EDIT)
    if ws_user is None:
        return
    creator = await _creator_person(hass, ws_user)
    editor = await _alert_editor(hass, ws_user, creator)
    try:
        event = await fcal.async_save_event(
            hass, msg["event"], creator=creator, alert_editor=editor
        )
    except ValueError as err:
        connection.send_error(msg["id"], "invalid_request", str(err))
        return
    except asyncio.CancelledError:
        raise
    except Exception:
        _LOGGER.exception("Finest calendar: could not save an event")
        connection.send_error(msg["id"], "save_failed", _SAVE_FAILED)
        return
    connection.send_result(msg["id"], {"event": event})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/calendar_delete",
        vol.Required("username"): str,
        # Not "id": Home Assistant reserves that for the message number.
        vol.Required("event_id"): str,
        vol.Optional("occurrence_start"): str,
        # "This event only" edits: the occurrence is skipped and this one-off
        # copy saved in one step, so a refused copy never loses it.
        vol.Optional("replacement"): dict,
    }
)
@websocket_api.async_response
async def ws_calendar_delete(hass, connection, msg):
    ws_user = await _gate(hass, connection, msg, fperm.PERMISSION_CALENDAR_EDIT)
    if ws_user is None:
        return
    event_id = str(msg["event_id"])
    try:
        if "occurrence_start" in msg:
            occurrence = _wall_clock_or_error(connection, msg, "occurrence_start")
            if occurrence is None:
                return
            if "replacement" in msg:
                creator = await _creator_person(hass, ws_user)
                replaced = await fcal.async_replace_occurrence(
                    hass,
                    event_id,
                    occurrence,
                    msg["replacement"],
                    creator=creator,
                    alert_editor=await _alert_editor(hass, ws_user, creator),
                )
                if replaced is None:
                    connection.send_error(msg["id"], "not_found", "This event no longer exists.")
                    return
                series, single = replaced
                connection.send_result(msg["id"], {"event": series, "replacement": single})
                return
            event = await fcal.async_exclude_occurrence(hass, event_id, occurrence)
            if event is None:
                connection.send_error(msg["id"], "not_found", "This event no longer exists.")
                return
            connection.send_result(msg["id"], {"event": event})
            return
        if not await fcal.async_delete_event(hass, event_id):
            connection.send_error(msg["id"], "not_found", "This event no longer exists.")
            return
    except ValueError as err:
        connection.send_error(msg["id"], "invalid_request", str(err))
        return
    except asyncio.CancelledError:
        raise
    except Exception:
        _LOGGER.exception("Finest calendar: could not delete an event")
        connection.send_error(msg["id"], "save_failed", _SAVE_FAILED)
        return
    connection.send_result(msg["id"], {"id": event_id, "deleted": True})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/calendar_split",
        vol.Required("username"): str,
        vol.Required("event_id"): str,
        vol.Required("occurrence_start"): str,
        vol.Required("event"): dict,
    }
)
@websocket_api.async_response
async def ws_calendar_split(hass, connection, msg):
    ws_user = await _gate(hass, connection, msg, fperm.PERMISSION_CALENDAR_EDIT)
    if ws_user is None:
        return
    occurrence = _wall_clock_or_error(connection, msg, "occurrence_start")
    if occurrence is None:
        return
    creator = await _creator_person(hass, ws_user)
    editor = await _alert_editor(hass, ws_user, creator)
    try:
        result = await fcal.async_split_series(
            hass,
            str(msg["event_id"]),
            occurrence,
            msg["event"],
            creator=creator,
            alert_editor=editor,
        )
    except ValueError as err:
        connection.send_error(msg["id"], "invalid_request", str(err))
        return
    except asyncio.CancelledError:
        raise
    except Exception:
        _LOGGER.exception("Finest calendar: could not split a repeating event")
        connection.send_error(msg["id"], "save_failed", _SAVE_FAILED)
        return
    if result is None:
        connection.send_error(msg["id"], "not_found", "This event no longer exists.")
        return
    old, new = result
    connection.send_result(msg["id"], {"old": old, "new": new})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/calendar_set_alert",
        vol.Required("username"): str,
        vol.Required("event_id"): str,
        # Minutes before the start, -1 for none; null clears it (a person
        # falls back to everyone's alert, everyone's to the app default).
        vol.Required("minutes"): vol.Any(None, int),
        # "everyone" or a person.*; absent means the signed-in member.
        vol.Optional("target"): str,
    }
)
@websocket_api.async_response
async def ws_calendar_set_alert(hass, connection, msg):
    """Set one alert without touching the event.

    Needs only ``calendar.view``: a guest who may not edit the calendar
    still decides when their own phone rings. Everyone's alert and other
    people's are for owners and co-owners. The target is checked against
    the session's own ``person.*``, never the payload's ``username``.
    """
    ws_user = await _gate(hass, connection, msg, fperm.PERMISSION_CALENDAR_VIEW)
    if ws_user is None:
        return
    me = await _creator_person(hass, ws_user)
    target = str(msg.get("target") or "").strip().lower() or me
    if not target:
        connection.send_error(
            msg["id"],
            "invalid_request",
            "Finest could not tell which person in this home you are.",
        )
        return
    if target != me and not await fperm.async_user_runs_household(hass, ws_user):
        connection.send_error(msg["id"], "permission_denied", _ALERTS_DENIED)
        return
    try:
        event = await fcal.async_set_alert(
            hass, str(msg["event_id"]), target, msg["minutes"]
        )
    except ValueError as err:
        connection.send_error(msg["id"], "invalid_request", str(err))
        return
    except asyncio.CancelledError:
        raise
    except Exception:
        _LOGGER.exception("Finest calendar: could not set an alert")
        connection.send_error(msg["id"], "save_failed", _SAVE_FAILED)
        return
    if event is None:
        connection.send_error(msg["id"], "not_found", "This event no longer exists.")
        return
    connection.send_result(msg["id"], {"event": event})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/subscribe_calendar",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_calendar_subscribe(hass, connection, msg):
    """Forward calendar changes until the member loses ``calendar.view``.

    Home Assistant's own ``subscribe_events`` refuses non-admin users custom
    event types, hence this command (the ``subscribe_voice_settings``
    pattern). Each permissions change is re-checked against the session; a
    withdrawn view sends one ``finest_app_family_calendar_revoked`` and
    forwards nothing more.
    """
    ws_user = await _gate(hass, connection, msg, fperm.PERMISSION_CALENDAR_VIEW)
    if ws_user is None:
        return
    state = {"allowed": True}

    @websocket_api.callback
    def _forward(event):
        if not state["allowed"]:
            return
        connection.send_message(
            websocket_api.event_message(
                msg["id"],
                {
                    "event_type": fcal.EVENT_FAMILY_CALENDAR_UPDATED,
                    "data": dict(event.data or {}),
                },
            )
        )

    async def _recheck() -> None:
        if not state["allowed"]:
            return
        if await fperm.async_user_allowed(hass, ws_user, fperm.PERMISSION_CALENDAR_VIEW):
            return
        state["allowed"] = False
        connection.send_message(
            websocket_api.event_message(msg["id"], {"event_type": EVENT_CALENDAR_REVOKED})
        )

    @websocket_api.callback
    def _on_permissions(_event):
        hass.async_create_task(_recheck())

    unsub_changes = hass.bus.async_listen(fcal.EVENT_FAMILY_CALENDAR_UPDATED, _forward)
    unsub_perms = hass.bus.async_listen(EVENT_MEMBER_PERMISSIONS_UPDATED, _on_permissions)

    def _unsubscribe() -> None:
        unsub_changes()
        unsub_perms()

    connection.subscriptions[msg["id"]] = _unsubscribe
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/calendar_get_settings",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_calendar_get_settings(hass, connection, msg):
    ws_user = await _gate(hass, connection, msg, None)
    if ws_user is None:
        return
    from . import install_mode  # noqa: PLC0415

    can_view = await fperm.async_user_allowed(
        hass, ws_user, fperm.PERMISSION_CALENDAR_VIEW
    )
    can_edit = can_view and await fperm.async_user_allowed(
        hass, ws_user, fperm.PERMISSION_CALENDAR_EDIT
    )
    runs_household = await fperm.async_user_runs_household(hass, ws_user)
    connection.send_result(
        msg["id"],
        {
            "ha_entity": fcal.ha_entity_enabled(hass),
            "ha_editing": fcal.ha_editing_enabled(hass),
            "can_view": can_view,
            "can_edit": can_edit,
            # Everyone's alert and other people's (ws_calendar_set_alert).
            "can_set_alerts_for_others": can_view and runs_household,
            # Whose entry in person_alerts is this member's own.
            "person": await _creator_person(hass, ws_user),
            "install_mode": install_mode.mode(hass),
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/calendar_export_ics",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_calendar_export_ics(hass, connection, msg):
    if await _gate(hass, connection, msg, fperm.PERMISSION_CALENDAR_VIEW) is None:
        return
    try:
        ics = fcal.export_ics(await fcal.async_list_events(hass))
    except asyncio.CancelledError:
        raise
    except Exception:
        _LOGGER.exception("Finest calendar: could not export the calendar")
        connection.send_error(msg["id"], "save_failed", "Could not export the calendar. Try again.")
        return
    connection.send_result(msg["id"], {"ics": ics})


HANDLERS = (
    ws_calendar_list,
    ws_calendar_save,
    ws_calendar_delete,
    ws_calendar_split,
    ws_calendar_set_alert,
    ws_calendar_subscribe,
    ws_calendar_get_settings,
    ws_calendar_export_ics,
)


def register_websocket_commands(hass) -> None:
    for handler in HANDLERS:
        websocket_api.async_register_command(hass, handler)
