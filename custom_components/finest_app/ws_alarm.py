"""WS handlers for the alarm surface (`finest_app/alarm_*`).

The household face of :mod:`.alarm_engine` (vendored Alarmo): reads are
session-gated so any member can see the alarm's shape, writes are owner-gated
because which sensors arm the house and whether a PIN is demanded are
household-wide security decisions (`docs/roles-and-authorization.md` decision
table). Arming and disarming are still not here — the app calls the standard
``alarm_control_panel`` services on the panel entity, with Alarmo's code
requirement as the guard, exactly like a wall panel.

Handlers:
- `ws_alarm_get_overview` -- modes, delays, sensors, code flags, eligibility.
- `ws_alarm_set_sensor` -- add/update/remove one sensor on the alarm.
- `ws_alarm_set_mode` -- enable an arm mode, tune its delays.
- `ws_alarm_set_config` -- the household PIN and where it is required.

Registered via :func:`register_websocket_commands`; gated on
``CAPABILITY_ALARM_CONFIG``.
"""

from __future__ import annotations

import logging

import voluptuous as vol
from homeassistant.components import websocket_api

from . import alarm_engine as alarm
from .ws_auth import _authorize_owner_or_error, _authorize_session_user_or_error

_LOGGER = logging.getLogger(__name__)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/alarm_get_overview",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_alarm_get_overview(hass, connection, msg):
    ws_user, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, msg["username"]
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    from . import permissions as fperm  # noqa: PLC0415

    if await fperm.async_user_is_inactive(hass, ws_user):
        # Paused, ended or expired: which sensors guard the home and whether
        # a PIN is set are no longer theirs to ask (SEC-60).
        connection.send_error(msg["id"], "permission_denied", "Your access is paused.")
        return
    connection.send_result(msg["id"], await alarm.async_build_overview(hass))


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/alarm_set_sensor",
        vol.Required("username"): str,
        vol.Required("entity_id"): str,
        vol.Optional("modes"): [str],
        vol.Optional("sensor_type"): str,
        vol.Optional("always_on"): bool,
        vol.Optional("use_entry_delay"): bool,
        vol.Optional("use_exit_delay"): bool,
        vol.Optional("allow_open"): bool,
        vol.Optional("trigger_unavailable"): bool,
        # Per-sensor overrides; explicit null clears back to the mode's value.
        vol.Optional("entry_delay"): vol.Any(
            None, vol.All(vol.Coerce(int), vol.Range(min=0, max=600))
        ),
        vol.Optional("delay_on"): vol.Any(
            None, vol.All(vol.Coerce(int), vol.Range(min=0, max=600))
        ),
        vol.Optional("enabled"): bool,
        vol.Optional("remove"): bool,
    }
)
@websocket_api.async_response
async def ws_alarm_set_sensor(hass, connection, msg):
    _, code, err = await _authorize_owner_or_error(
        hass, connection, msg, msg["username"]
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    changes = {
        key: msg[key]
        for key in (
            "modes",
            "always_on",
            "use_entry_delay",
            "use_exit_delay",
            "allow_open",
            "trigger_unavailable",
            "entry_delay",
            "delay_on",
            "enabled",
            "remove",
        )
        if key in msg
    }
    if "sensor_type" in msg:
        changes["type"] = msg["sensor_type"]
    try:
        await alarm.async_set_sensor(hass, msg["entity_id"], changes)
    except ValueError as exc:
        connection.send_error(msg["id"], "invalid_request", str(exc))
        return
    except KeyError:
        connection.send_error(
            msg["id"],
            "not_found",
            f"{msg['entity_id']} is not part of the alarm.",
        )
        return
    except Exception:
        _LOGGER.exception("Finest alarm: could not save the sensor settings")
        connection.send_error(
            msg["id"], "save_failed", "Could not save the change. Try again."
        )
        return
    connection.send_result(msg["id"], {"status": "success"})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/alarm_set_mode",
        vol.Required("username"): str,
        vol.Required("mode"): vol.In(alarm.ARM_MODES),
        vol.Optional("enabled"): bool,
        vol.Optional("exit_time"): vol.All(vol.Coerce(int), vol.Range(min=0, max=600)),
        vol.Optional("entry_time"): vol.All(vol.Coerce(int), vol.Range(min=0, max=600)),
        vol.Optional("trigger_time"): vol.All(
            vol.Coerce(int), vol.Range(min=30, max=7200)
        ),
    }
)
@websocket_api.async_response
async def ws_alarm_set_mode(hass, connection, msg):
    _, code, err = await _authorize_owner_or_error(
        hass, connection, msg, msg["username"]
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    changes = {
        key: msg[key]
        for key in ("enabled", "exit_time", "entry_time", "trigger_time")
        if key in msg
    }
    try:
        await alarm.async_set_mode(hass, msg["mode"], changes)
    except ValueError as exc:
        connection.send_error(msg["id"], "invalid_request", str(exc))
        return
    except Exception:
        _LOGGER.exception("Finest alarm: could not save the arm mode settings")
        connection.send_error(
            msg["id"], "save_failed", "Could not save the change. Try again."
        )
        return
    connection.send_result(msg["id"], {"status": "success"})


_CODE_CHANGE_TEXT = {
    "current_code_required": (
        "Enter the current alarm PIN. If the app doesn't ask for it, update the Finest app."
    ),
    "invalid_code": "The current alarm PIN is wrong.",
    "alarm_not_disarmed": "Disarm the alarm first. Without the PIN it can be changed only while the alarm is off.",
}


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/alarm_set_config",
        vol.Required("username"): str,
        vol.Optional("code"): str,
        vol.Optional("clear_code"): bool,
        vol.Optional("code_arm_required"): bool,
        vol.Optional("code_disarm_required"): bool,
        # Asked for when a PIN exists and is changed, removed or relaxed
        # (capability ``alarm_pin_current_code``).
        vol.Optional("current_code"): str,
        vol.Optional("forgot_code"): bool,
        # Retired: the lock-screen Disarm it consented to is gone. Accepted
        # and ignored, because an app build gated on the alarm_instant_disarm
        # capability still has the code that sends it.
        vol.Optional("instant_disarm"): bool,
    }
)
@websocket_api.async_response
async def ws_alarm_set_config(hass, connection, msg):
    _, code, err = await _authorize_owner_or_error(
        hass, connection, msg, msg["username"]
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    try:
        touches_code_config = (
            "code" in msg
            or bool(msg.get("clear_code"))
            or "code_arm_required" in msg
            or "code_disarm_required" in msg
        )
        if alarm.code_change_relaxes(hass, msg):
            # The owner's alone, not a co-owner's (the owner, 2026-12-13).
            from .stats_cloud import _caller_runs_the_home  # noqa: PLC0415

            if not await _caller_runs_the_home(hass, connection):
                connection.send_error(
                    msg["id"], "not_owner", "Only the home's owner can change the alarm PIN."
                )
                return
            refusal = await alarm.async_check_code_change(
                hass,
                current_code=msg.get("current_code"),
                forgot_code=bool(msg.get("forgot_code")),
                user_id=str(getattr(getattr(connection, "user", None), "id", "") or ""),
            )
            if refusal:
                connection.send_error(msg["id"], refusal, _CODE_CHANGE_TEXT[refusal])
                return
        if touches_code_config:
            await alarm.async_set_code_config(
                hass,
                code=msg.get("code"),
                clear_code=bool(msg.get("clear_code")),
                code_arm_required=msg.get("code_arm_required"),
                code_disarm_required=msg.get("code_disarm_required"),
            )
    except ValueError as exc:
        connection.send_error(msg["id"], "invalid_request", str(exc))
        return
    except Exception:
        _LOGGER.exception("Finest alarm: could not save the alarm settings")
        connection.send_error(
            msg["id"], "save_failed", "Could not save the change. Try again."
        )
        return
    connection.send_result(msg["id"], {"status": "success"})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/alarm_set_responses",
        vol.Required("username"): str,
        # [{trigger: {kind: "device_class"|"sensor", value}, targets: [...]}]
        vol.Required("responses"): list,
    }
)
@websocket_api.async_response
async def ws_alarm_set_responses(hass, connection, msg):
    """Owner-only: which devices answer which trip cause (leak → valve)."""
    _, code, err = await _authorize_owner_or_error(
        hass, connection, msg, msg["username"]
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    try:
        rules = await alarm.async_set_responses(hass, msg["responses"])
    except ValueError as exc:
        connection.send_error(msg["id"], "invalid_request", str(exc))
        return
    except Exception:
        _LOGGER.exception("Finest alarm: could not save the alarm responses")
        connection.send_error(
            msg["id"], "save_failed", "Could not save the change. Try again."
        )
        return
    connection.send_result(msg["id"], {"responses": rules})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/alarm_skip_next",
        vol.Required("username"): str,
        vol.Required("skip"): bool,
    }
)
@websocket_api.async_response
async def ws_alarm_skip_next(hass, connection, msg):
    """Hold off (or re-allow) the next presence auto-arm.

    Session-gated — any member may hold the door — but behind the
    ``alarm.skip_next`` permission: a guest leaving last must not be able
    to suppress arming, and the owner can withdraw it from anyone.
    """
    ws_user, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, msg["username"]
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    from . import permissions as fperm  # noqa: PLC0415

    if not await fperm.async_user_allowed(
        hass, ws_user, fperm.PERMISSION_ALARM_SKIP_NEXT
    ):
        connection.send_error(
            msg["id"],
            "permission_denied",
            "Skipping the auto-arm is switched off for you.",
        )
        return
    try:
        await alarm.async_set_skip_next_arm(hass, bool(msg["skip"]))
    except Exception:
        _LOGGER.exception("Finest alarm: could not skip the next automatic arming")
        connection.send_error(
            msg["id"], "save_failed", "Could not save the change. Try again."
        )
        return
    connection.send_result(msg["id"], {"status": "success"})


def register_websocket_commands(hass) -> None:
    for handler in (
        ws_alarm_get_overview,
        ws_alarm_set_sensor,
        ws_alarm_set_mode,
        ws_alarm_set_config,
        ws_alarm_set_responses,
        ws_alarm_skip_next,
    ):
        websocket_api.async_register_command(hass, handler)
