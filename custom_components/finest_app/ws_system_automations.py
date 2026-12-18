"""WS handlers for Finest-authored system automations.

Every command here is **HA-admin gated**, not Finest-owner gated, because the
only caller is the integration's own admin panel (``www/panel.js``, registered
with ``require_admin=True``). That matches what the other panel-facing commands
already do -- see ``ws_backups.py`` -- and is why none of these take a
``username``: the panel authenticates as a Home Assistant admin, not as a
Finest household member.

The app deliberately has no part in this surface. It sees a system automation
the way it sees any other: a real ``automation.<id>`` filed under an HA
category, listed in the matching section of its Automations tab, where the
existing enable sheet already gives "cannot edit, may disable" and the
per-automation notification mutes already let one member silence it for
themselves.

Handlers:
- ``list_system_automations`` -- definitions, their settings schema, and the
  home's configured instances.
- ``upsert_system_automation`` -- create or reconfigure an instance.
- ``set_system_automation_enabled`` -- the on/off switch.
- ``delete_system_automation`` -- remove an instance and its automation.
- ``calibrate_appliance_power`` -- propose thresholds from the plug's own
  recorded history, so nobody has to guess two wattages.
- ``get_doorbell_diagnostics`` / ``test_doorbell_ring`` -- whether a doorbell
  can work at all, and a way to find out without waiting for a caller.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api

from homeassistant.util import dt as dt_util

from . import appliance_cycle as ac
from . import doorbell as db
from . import doorbell_runtime as dbrt
from . import member_access as fmember
from . import snapshot_access as fsnap
from . import system_automations as sysauto
from .ws_auth import _authorize_owner_or_error, _authorize_session_user_or_error
from .ws_common import _require_ha_admin

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"

#: How much plug history calibration reads. A week comfortably contains several
#: cycles in any household that runs the appliance at all.
CALIBRATION_WINDOW_HOURS = 24 * 7

#: Cap on states pulled from the recorder for one calibration.
CALIBRATION_MAX_SAMPLES = 20000


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/list_system_automations",
    }
)
@websocket_api.async_response
async def ws_list_system_automations(hass, connection, msg):
    if not _require_ha_admin(connection):
        connection.send_error(msg["id"], "forbidden", "Only an administrator can do this.")
        return
    connection.send_result(
        msg["id"],
        {
            "definitions": sysauto.list_definitions(),
            "automations": sysauto.list_wire_rows(hass),
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/upsert_system_automation",
        vol.Required("definition_id"): str,
        vol.Required("instance"): dict,
        vol.Optional("enabled"): bool,
        # The instance the editor was opened on: only the difference is saved.
        vol.Optional("base"): dict,
        # "Add": a name already in use is refused instead of replacing it.
        vol.Optional("create"): bool,
    }
)
@websocket_api.async_response
async def ws_upsert_system_automation(hass, connection, msg):
    if not _require_ha_admin(connection):
        connection.send_error(msg["id"], "forbidden", "Only an administrator can do this.")
        return
    try:
        row = await sysauto.upsert_instance(
            hass,
            msg["definition_id"],
            dict(msg.get("instance") or {}),
            enabled=msg.get("enabled"),
            base=msg.get("base"),
            create=bool(msg.get("create")),
        )
    except ValueError as exc:
        connection.send_error(msg["id"], "invalid_request", str(exc))
        return
    except Exception:
        _LOGGER.exception("Finest: could not save the Finest automation")
        connection.send_error(
            msg["id"], "save_failed", "Could not save the change. Try again."
        )
        return
    connection.send_result(msg["id"], {"automation": row})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/set_system_automation_enabled",
        vol.Required("definition_id"): str,
        vol.Required("slug"): str,
        vol.Required("enabled"): bool,
    }
)
@websocket_api.async_response
async def ws_set_system_automation_enabled(hass, connection, msg):
    if not _require_ha_admin(connection):
        connection.send_error(msg["id"], "forbidden", "Only an administrator can do this.")
        return
    try:
        row = await sysauto.set_instance_enabled(
            hass, msg["definition_id"], msg["slug"], bool(msg["enabled"])
        )
    except KeyError:
        connection.send_error(msg["id"], "not_found", "This Finest automation no longer exists.")
        return
    except ValueError as exc:
        connection.send_error(msg["id"], "invalid_request", str(exc))
        return
    except Exception:
        _LOGGER.exception("Finest: could not turn the Finest automation on or off")
        connection.send_error(
            msg["id"], "save_failed", "Could not save the change. Try again."
        )
        return
    connection.send_result(msg["id"], {"automation": row})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/delete_system_automation",
        vol.Required("definition_id"): str,
        vol.Required("slug"): str,
    }
)
@websocket_api.async_response
async def ws_delete_system_automation(hass, connection, msg):
    if not _require_ha_admin(connection):
        connection.send_error(msg["id"], "forbidden", "Only an administrator can do this.")
        return
    try:
        await sysauto.delete_instance(hass, msg["definition_id"], msg["slug"])
    except KeyError:
        connection.send_error(msg["id"], "not_found", "This Finest automation no longer exists.")
        return
    except ValueError as exc:
        connection.send_error(msg["id"], "invalid_request", str(exc))
        return
    except Exception:
        _LOGGER.exception("Finest: could not delete the Finest automation")
        connection.send_error(
            msg["id"], "delete_failed", "Could not delete the automation. Try again."
        )
        return
    connection.send_result(msg["id"], {"status": "success", "slug": msg["slug"]})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/reset_system_automation_notification_text",
        vol.Required("definition_id"): str,
        vol.Required("slug"): str,
    }
)
@websocket_api.async_response
async def ws_reset_system_automation_notification_text(hass, connection, msg):
    """Put a system automation's notification copy back to the configured default.

    Seeding deliberately never overwrites copy a household has reworded, so
    this is the explicit way back.
    """
    if not _require_ha_admin(connection):
        connection.send_error(msg["id"], "forbidden", "Only an administrator can do this.")
        return
    try:
        row = await sysauto.reset_notification_text(
            hass, msg["definition_id"], msg["slug"]
        )
    except KeyError:
        connection.send_error(msg["id"], "not_found", "This Finest automation no longer exists.")
        return
    except ValueError as exc:
        connection.send_error(msg["id"], "invalid_request", str(exc))
        return
    except Exception:
        _LOGGER.exception("Finest: could not reset the notification text")
        connection.send_error(
            msg["id"], "save_failed", "Could not save the change. Try again."
        )
        return
    connection.send_result(msg["id"], {"automation": row})


async def _recorded_power_samples(hass, entity_id: str, hours: int) -> list[float]:
    """Power readings for ``entity_id`` over the last ``hours``.

    Returns an empty list when the recorder is unavailable or excludes the
    entity, which the caller reports as "not enough history" rather than as an
    error — a home can always fall back to the appliance defaults.
    """
    try:
        from homeassistant.components.recorder import (  # noqa: PLC0415
            get_instance,
            history,
        )
    except ImportError:
        return []

    from homeassistant.util import dt as dt_util  # noqa: PLC0415

    end = dt_util.utcnow()
    start = end - ac.sample_window(hours)

    def _read() -> list[float]:
        rows = history.state_changes_during_period(
            hass,
            start,
            end,
            entity_id,
            no_attributes=True,
            limit=CALIBRATION_MAX_SAMPLES,
        )
        samples: list[float] = []
        for state in rows.get(entity_id, []):
            try:
                samples.append(float(state.state))
            except (TypeError, ValueError):
                continue
        return samples

    try:
        return await get_instance(hass).async_add_executor_job(_read)
    except Exception:  # noqa: BLE001 - calibration is advisory
        _LOGGER.debug("Finest: could not read history for %s", entity_id, exc_info=True)
        return []


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/calibrate_appliance_power",
        vol.Required("power_entity_id"): str,
        vol.Optional("appliance_type"): str,
        vol.Optional("hours"): vol.All(vol.Coerce(int), vol.Range(min=1, max=24 * 30)),
    }
)
@websocket_api.async_response
async def ws_calibrate_appliance_power(hass, connection, msg):
    """Derive start/stop thresholds from what the plug has actually recorded."""
    if not _require_ha_admin(connection):
        connection.send_error(msg["id"], "forbidden", "Only an administrator can do this.")
        return

    entity_id = str(msg.get("power_entity_id") or "").strip().lower()
    if not entity_id:
        connection.send_error(
            msg["id"], "invalid_request", "Choose a power sensor."
        )
        return

    appliance_type = ac.normalize_appliance_type(msg.get("appliance_type"))
    hours = int(msg.get("hours") or CALIBRATION_WINDOW_HOURS)
    samples = await _recorded_power_samples(hass, entity_id, hours)
    suggestion = ac.suggest_settings_from_samples(
        samples, appliance_type=appliance_type
    )

    current = hass.states.get(entity_id)
    payload: dict[str, Any] = {
        "power_entity_id": entity_id,
        "appliance_type": appliance_type,
        "hours": hours,
        "sample_count": len(samples),
        "current_power": current.state if current is not None else None,
        "defaults": ac.default_settings_for(appliance_type).as_dict(),
        "suggestion": suggestion,
    }
    if suggestion is None:
        # Not an error: a plug with no cycle in its history has nothing to say,
        # and the appliance defaults remain a perfectly good starting point.
        payload["reason"] = (
            "not_enough_history" if len(samples) < 20 else "no_cycle_observed"
        )
    connection.send_result(msg["id"], payload)


# --- App-facing surface ------------------------------------------------------
#
# The commands above are the installer's, gated on HA admin. These two are the
# household's, gated on the Finest session model, and can only reach fields the
# definition marks as theirs. Two surfaces rather than one because they answer
# to different people: an owner is not an administrator of the appliance.


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/list_system_automation_settings",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_list_system_automation_settings(hass, connection, msg):
    """Household-owned settings for every configured system automation."""
    username = msg["username"]
    ws_user, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    _, not_owner, _err = await _authorize_owner_or_error(hass, connection, msg, username)

    rows: list[dict[str, Any]] = []
    for row in sysauto.list_wire_rows(hass):
        definition_ = sysauto.definition(row["definition_id"])
        if definition_ is None:
            continue
        instance = definition_.parse_instance(row["instance"])
        if instance is None:
            continue
        if not await _may_read_settings(
            hass, ws_user, row["definition_id"], row["slug"], owner=not not_owner
        ):
            continue
        rows.append(
            {
                "definition_id": row["definition_id"],
                "slug": row["slug"],
                "enabled": row["enabled"],
                "automation_entity_id": row["automation_entity_id"],
                "schema": [
                    field.as_dict()
                    for field in definition_.settings_schema
                    if field.audience == sysauto.AUDIENCE_HOUSEHOLD
                ],
                "values": sysauto.household_settings_for(definition_, instance),
            }
        )
    connection.send_result(msg["id"], {"automations": rows})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/save_system_automation_settings",
        vol.Required("username"): str,
        vol.Required("definition_id"): str,
        vol.Required("slug"): str,
        vol.Required("values"): dict,
    }
)
@websocket_api.async_response
async def ws_save_system_automation_settings(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return
    try:
        row = await sysauto.update_household_settings(
            hass, msg["definition_id"], msg["slug"], dict(msg.get("values") or {})
        )
    except KeyError:
        connection.send_error(msg["id"], "not_found", "This Finest automation no longer exists.")
        return
    except ValueError as exc:
        connection.send_error(msg["id"], "invalid_request", str(exc))
        return
    except Exception:
        _LOGGER.exception("Finest: could not save the Finest automation settings")
        connection.send_error(
            msg["id"], "save_failed", "Could not save the change. Try again."
        )
        return
    connection.send_result(msg["id"], {"automation": row})


# --- Doorbell, live ----------------------------------------------------------


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/subscribe_doorbell",
    }
)
@websocket_api.async_response
async def ws_subscribe_doorbell(hass, connection, msg):
    """Push ring and resolution events, so the app need not poll.

    Wraps ``hass.bus.async_listen`` rather than leaning on the generic
    ``subscribe_events``, which is restricted for some users -- the same reason
    ``ws_subscribe_scheduled_toggles`` exists.
    """

    user = getattr(connection, "user", None)
    # One at a time, in the order they were fired: a ring's check awaits the
    # config store, and its resolution must not overtake it.
    order = asyncio.Lock()

    def _send(event) -> None:
        connection.send_message(
            websocket_api.event_message(
                msg["id"],
                {"event_type": event.event_type, "data": dict(event.data or {})},
            )
        )

    async def _forward_checked(event) -> None:
        async with order:
            if event.event_type == dbrt.EVENT_DOORBELL_RING:
                # The drawer is the app's ring notification, so it follows
                # the push: nobody hears a bell the push would not ring for.
                slug = str((event.data or {}).get("slug") or "")
                try:
                    reaches = await async_doorbell_ring_reaches_session(
                        hass, user, slug
                    )
                except Exception:  # noqa: BLE001 - a failed check stays silent
                    _LOGGER.exception(
                        "Finest doorbell %s: could not decide who hears the ring",
                        slug,
                    )
                    reaches = False
                if not reaches:
                    return
            _send(event)

    @websocket_api.callback
    def _forward(event):
        hass.async_create_task(_forward_checked(event))

    unsubs = [
        hass.bus.async_listen(dbrt.EVENT_DOORBELL_RING, _forward),
        hass.bus.async_listen(dbrt.EVENT_DOORBELL_RESOLVED, _forward),
    ]

    def _unsubscribe() -> None:
        for unsub in unsubs:
            unsub()

    connection.subscriptions[msg["id"]] = _unsubscribe
    connection.send_result(msg["id"])


async def _doorbell_unlock_allowed(hass, ws_user, instance) -> bool:
    """Whether this session may open ``instance``'s door, for every way of opening it.

    Confirming a ring, unlocking with nobody there and arming "let the next
    visitor in" all end with the door open, so they share one gate. One place,
    so a new way of opening the door cannot forget it. The ring history,
    ring pictures and who hears a ring follow it too.

    The door is a device like any other: the member may open it when their
    device list has the door itself (the doorbell's ringing sensor, which the
    app and the panel list under Doors) or the lock it opens. The door is
    what the owner gives: what it opens with (a lock, or a script the
    installer wrote) is the installer's business, and a script is not
    something handed to a person. The door counts only by name, never
    through a kind of device or a room, so giving "binary sensors" does not
    hand out every door. Owners, co-owners and members with Everything have
    every door. Home Assistant's own answer is asked as well, so a member it
    holds read-only is refused (``member_access.async_session_may_control``).

    The unlock runs as Finest, not as the member, so Home Assistant never
    applies a limited member's device list to it; without this a guest given
    only the doorbell's camera could open the door from its view. No doorbell,
    or one with no unlock target, opens for nobody.
    """
    if instance is None:
        return False
    target = str(getattr(instance, "unlock_entity_id", "") or "").strip().lower()
    if not target:
        return False
    doorbell = str(getattr(instance, "ringing_entity_id", "") or "").strip().lower()
    if doorbell and await fmember.async_session_may_control(
        hass, ws_user, doorbell, by_name_only=True
    ):
        return True
    return await fmember.async_session_may_control(hass, ws_user, target)


async def async_doorbell_openers_only(hass, slug: str, targets: list[dict]) -> list[dict]:
    """The push rows, out of ``targets``, whose account may open ``slug``'s door.

    For a ring sent to the whole household (``finest_app.notify`` with
    ``doorbell_slug``): a member who cannot open the door is told about a
    ring only when the owner named them under Selected people (a child at
    home, a friend minding the house). Rows are keyed by login name, so each
    name is looked up once and judged by :func:`_doorbell_unlock_allowed`; a
    name with no Home Assistant user is not told.
    """
    from .ws_auth import _get_ha_user_for_username  # noqa: PLC0415

    instance = sysauto.doorbell_instance(hass, slug)
    if instance is None:
        return []
    verdicts: dict[str, bool] = {}
    kept: list[dict] = []
    for row in targets:
        name = str(row.get("username") or "").strip()
        if name not in verdicts:
            allowed = False
            if name:
                try:
                    user = await _get_ha_user_for_username(hass, name)
                except ValueError:
                    user = None
                if user is not None:
                    allowed = await _doorbell_unlock_allowed(hass, user, instance)
            verdicts[name] = allowed
        if verdicts[name]:
            kept.append(row)
    return kept


async def async_doorbell_ring_reaches_session(hass, user, slug: str) -> bool:
    """Whether a ring of ``slug`` is announced to this session in the app.

    The same people as the push, seen from one session: whoever may open the
    door, and, when the doorbell sends to Selected people, whoever is named
    there. An opener who was not selected still gets the drawer, as before:
    they can act on it.
    """
    if user is None:
        return False
    instance = sysauto.doorbell_instance(hass, slug)
    if instance is None:
        return False
    if await _doorbell_unlock_allowed(hass, user, instance):
        return True
    from . import automation_notification_storage as anotif  # noqa: PLC0415

    config = anotif.normalize_config(
        await anotif.get_config(
            hass, anotif.normalize_automation_key(instance.automation_entity_id)
        )
    )
    if config.get("scope") != "selected_accounts":
        return False
    # Late: the package module holds the recipient matching the push uses.
    from . import (  # noqa: PLC0415
        _async_expand_target_usernames,
        _push_username_matches_targets,
    )
    from .ws_auth import _session_own_names  # noqa: PLC0415

    targets = await _async_expand_target_usernames(
        hass, config.get("target_usernames") or []
    )
    return bool(targets) and any(
        _push_username_matches_targets(name, targets)
        for name in await _session_own_names(hass, user)
    )


def _doorbell_for_pre_arm(hass, entity_id: str):
    """The doorbell whose "let the next visitor in" switch is ``entity_id``."""
    eid = str(entity_id or "").strip().lower()
    for instance in sysauto.doorbell_instances(hass).values():
        if instance.pre_arm_entity_id == eid:
            return instance
    return None


_UNLOCK_REFUSED = "You can't open this door."


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/confirm_doorbell",
        vol.Required("username"): str,
        vol.Required("slug"): str,
        # Optional so an app built before this still confirms a live ring. What
        # it cannot do without one is unlock a ring that has already lapsed —
        # see doorbell_runtime.async_confirm.
        vol.Optional("ring_id"): str,
    }
)
@websocket_api.async_response
async def ws_confirm_doorbell(hass, connection, msg):
    """Open the door for a ring, waiting or lapsed.

    Any household member, not just the owner: answering the door is what
    everyone living there does.
    """
    username = msg["username"]
    ws_user, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    # The owner's per-person switch, and the doorbell's lock on the member's
    # device list (_doorbell_unlock_allowed).
    if not await _doorbell_unlock_allowed(
        hass, ws_user, sysauto.doorbell_instance(hass, msg["slug"])
    ):
        connection.send_error(msg["id"], "permission_denied", _UNLOCK_REFUSED)
        return
    confirmed = await dbrt.async_confirm(
        hass,
        msg["slug"],
        str(msg.get("ring_id") or ""),
        by=await _display_name(hass, ws_user),
    )
    connection.send_result(
        msg["id"],
        # False means the door did not open — a bad unlock target, or a door
        # contact that never reported one. Not "you were too late": a lapsed
        # window unlocks here like any other confirmation.
        {"status": "success", "confirmed": confirmed},
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/unlock_doorbell",
        vol.Required("username"): str,
        vol.Required("slug"): str,
    }
)
@websocket_api.async_response
async def ws_unlock_doorbell(hass, connection, msg):
    """Open the door with nobody at it.

    Any household member, like answering a ring: everyone living there can
    already open their own front door, and a slide is what stops it happening
    in a pocket.
    """
    username = msg["username"]
    ws_user, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    # The owner's per-person unlock switch gates every way of opening the door,
    # not only answering a ring (SEC-11), and so does the door's lock being on
    # the member's device list.
    if not await _doorbell_unlock_allowed(
        hass, ws_user, sysauto.doorbell_instance(hass, msg["slug"])
    ):
        connection.send_error(msg["id"], "permission_denied", _UNLOCK_REFUSED)
        return
    opened = await dbrt.async_unlock_now(
        hass, msg["slug"], by=await _display_name(hass, ws_user)
    )
    connection.send_result(
        msg["id"], {"status": "success", "opened": opened}
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/arm_doorbell",
        vol.Required("username"): str,
        vol.Required("slug"): str,
        vol.Required("armed"): bool,
        # How long the household asked for. Absent means the configured
        # default, which is what the switch entity and any automation get.
        vol.Optional("seconds"): int,
        # No deadline: armed until the next caller is let in or someone turns
        # it off. Wins over seconds.
        vol.Optional("until_used"): bool,
    }
)
@websocket_api.async_response
async def ws_arm_doorbell(hass, connection, msg):
    """Arm or clear "let the next visitor in"."""
    username = msg["username"]
    ws_user, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    slug = str(msg.get("slug") or "").strip()
    instance = sysauto.doorbell_instance(hass, slug)
    # Arming lets the next visitor in: the same gate as unlocking (SEC-11).
    # Asked before saying whether the doorbell exists, so a refused member
    # learns nothing either way.
    if not await _doorbell_unlock_allowed(hass, ws_user, instance):
        connection.send_error(msg["id"], "permission_denied", _UNLOCK_REFUSED)
        return

    until_used = bool(msg.get("until_used"))
    until = await dbrt.async_arm(
        hass,
        instance,
        bool(msg["armed"]),
        msg.get("seconds"),
        until_used=until_used,
        # Who says so: the arm stands only while they may open this door (SEC-61).
        armed_by_user_id=str(getattr(ws_user, "id", "") or ""),
    )
    connection.send_result(
        msg["id"],
        {
            "slug": slug,
            "armed": bool(msg["armed"]),
            "armed_until": until.isoformat() if until else None,
            "armed_until_used": bool(msg["armed"]) and until_used,
        },
    )


# --- Diagnostics -------------------------------------------------------------
#
# Back on the installer's surface, and admin-gated with the rest of it. Every
# doorbell failure worth diagnosing is silent -- a wrong event type, a home
# where no phone has ever reported a push-to-start token, a webhook nobody
# pointed anything at -- and all three look identical from the outside: a
# doorbell that did not ring. These two commands are what tells them apart.


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/get_doorbell_diagnostics",
        vol.Required("slug"): str,
    }
)
@websocket_api.async_response
async def ws_get_doorbell_diagnostics(hass, connection, msg):
    """Everything known about whether one doorbell can work."""
    if not _require_ha_admin(connection):
        connection.send_error(msg["id"], "forbidden", "Only an administrator can do this.")
        return

    instance = sysauto.doorbell_instance(hass, msg["slug"])
    if instance is None:
        connection.send_error(msg["id"], "not_found", "Doorbell not found.")
        return

    connection.send_result(msg["id"], dbrt.collect_doorbell_status(hass, instance))


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/test_doorbell_ring",
        vol.Required("slug"): str,
    }
)
@websocket_api.async_response
async def ws_test_doorbell_ring(hass, connection, msg):
    """Stage a ring: every surface fires, the door stays shut.

    Not awaited. A ring nobody answers stays open for the whole confirm window
    -- ten minutes, at the top of the range -- and a WebSocket command must not
    sit there for it. So the ring runs in the background and the result lands
    in the history the diagnostics command reads.

    What comes back instead is the decision, computed against a copy of the
    stored state so that previewing a ring cannot consume the pre-arm or claim
    a timestamp. It answers the question worth answering before pressing
    anything: would this ring open the door, or ask?
    """
    if not _require_ha_admin(connection):
        connection.send_error(msg["id"], "forbidden", "Only an administrator can do this.")
        return

    instance = sysauto.doorbell_instance(hass, msg["slug"])
    if instance is None:
        connection.send_error(msg["id"], "not_found", "Doorbell not found.")
        return

    try:
        dbrt.validate_unlock_target(instance.unlock_entity_id)
    except ValueError as exc:
        # Worth failing the test for: a doorbell whose unlock target is not
        # allowed will notify perfectly and then never open the door, which is
        # the most misleading way for this to pass.
        connection.send_error(msg["id"], "invalid_unlock_target", str(exc))
        return

    preview = db.DoorbellPolicy(
        instance.settings,
        db.DoorbellState.from_dict(
            dbrt.state_for(hass, instance.slug).as_dict()
        ),
    ).decide(
        now=dt_util.now(),
        new_state=dt_util.now().isoformat(),
        event_type=db.RING_EVENT_TYPE,
    )

    hass.async_create_task(
        dbrt.async_handle_ring(
            hass,
            instance,
            force=True,
            skip_unlock=True,
            source=dbrt.RING_SOURCE_TEST,
        )
    )
    connection.send_result(
        msg["id"],
        {
            "slug": instance.slug,
            "outcome": preview.outcome,
            "reason": preview.reason,
            "surfaces": dbrt.push_surface_counts(hass),
        },
    )


async def _display_name(hass, user) -> str:
    """Who to write in the doorbell history: the name the owner knows them by.

    Home Assistant lets everyone rename themselves, and the history then said
    somebody else opened the door (INTA-11). A member's name in Finest is the
    owner's to set (SEC-38); a login without one keeps Home Assistant's.
    """
    from .ws_auth import (  # noqa: PLC0415
        _find_slot_storage_key_for_session,
        _get_user_entry,
        _load_config_store,
    )

    name = str(getattr(user, "name", "") or "").strip()
    try:
        data = await _load_config_store(hass)
        key = _find_slot_storage_key_for_session(hass, data, user)
        entry = _get_user_entry(data, key) if key else None
    except Exception:  # noqa: BLE001 - a name in a history must not keep a door shut
        return name
    if isinstance(entry, dict):
        return str(entry.get("display_name") or "").strip() or name
    return name


async def assert_member_scene_entities(hass, user, entities: Any) -> None:
    """Raise ValueError for what a member's scene may not hold (INTF-13).

    An automation applies a scene as nobody, so the checks on who is asking do
    not run: a resident without the door armed it for the next caller, and any
    member switched a Finest automation off, each time the owner's automation
    used their scene.
    """
    if not isinstance(entities, dict):
        return
    for raw in entities:
        eid = str(raw or "").strip().lower()
        if eid.startswith("automation."):
            raise ValueError("Only an owner can put an automation in a scene.")
        doorbell = _doorbell_for_pre_arm(hass, eid)
        if doorbell is not None and not await _doorbell_unlock_allowed(hass, user, doorbell):
            raise ValueError(_UNLOCK_REFUSED)


async def _may_read_settings(hass, user, definition_id: str, slug: str, *, owner: bool) -> bool:
    """Whether a member is told a Finest automation's household settings.

    They say at what times ringing the bell opens the door by itself. Owners
    and co-owners read all; a guest none; a resident all but the doorbell's,
    which are for those who may open that door (INTF-10)."""
    if owner:
        return True
    from . import permissions as fperm  # noqa: PLC0415
    from .ws_auth import (  # noqa: PLC0415
        _find_slot_storage_key_for_session,
        _get_user_entry,
        _load_config_store,
    )

    if await fperm.async_user_is_inactive(hass, user):
        return False
    data = await _load_config_store(hass)
    key = _find_slot_storage_key_for_session(hass, data, user)
    entry = _get_user_entry(data, key) if key else None
    if isinstance(entry, dict) and entry.get("user_type") == "guest":
        return False
    if definition_id == sysauto.DEFINITION_DOORBELL:
        return await _doorbell_unlock_allowed(
            hass, user, sysauto.doorbell_instance(hass, slug)
        )
    return True


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/get_doorbell_history",
        vol.Required("username"): str,
        vol.Required("slug"): str,
    }
)
@websocket_api.async_response
async def ws_get_doorbell_history(hass, connection, msg):
    """Rings and door openings, newest first, for the doorbell's own sheet.

    Gated like opening the door: whoever may let people in may see who came
    and who let them in. The installer's diagnostics -- snapshot status,
    trigger plumbing, ignored replays -- stay in get_doorbell_diagnostics.
    """
    ws_user, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, msg["username"]
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    instance = sysauto.doorbell_instance(hass, msg["slug"])
    # Asked before saying whether the doorbell exists, so a member without the
    # door learns nothing either way.
    if not await _doorbell_unlock_allowed(hass, ws_user, instance):
        connection.send_error(
            msg["id"], "permission_denied", "Doorbell history is off for you."
        )
        return
    state = dbrt.state_for(hass, instance.slug)
    connection.send_result(
        msg["id"],
        {"slug": instance.slug, "entries": db.history_entries(state, instance.slug)},
    )


# --- Snapshot device key -----------------------------------------------------


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/register_snapshot_device_key",
        vol.Required("device_id"): str,
        # Fingerprints (SHA-256 hex) of the keys this phone already holds, for
        # any home. One matching this home's record means nothing changes.
        vol.Optional("fingerprints", default=[]): [str],
    }
)
@websocket_api.async_response
async def ws_register_snapshot_device_key(hass, connection, msg):
    """Enrol this phone to open its own notifications' pictures.

    Any signed-in household member: a phone that receives a doorbell push is
    one that should be able to show its picture. The key is returned once and
    never again -- only its hash is kept. See snapshot_access.
    """
    user = getattr(connection, "user", None)
    refresh_token_id = str(getattr(connection, "refresh_token_id", "") or "")
    if user is None or not refresh_token_id:
        connection.send_error(
            msg["id"], "user_not_found", "You are not signed in."
        )
        return
    try:
        result = await fsnap.async_register(
            hass,
            user_id=str(user.id),
            device_id=msg["device_id"],
            refresh_token_id=refresh_token_id,
            fingerprints=msg.get("fingerprints") or [],
        )
    except ValueError as exc:
        connection.send_error(msg["id"], "invalid_request", str(exc))
        return
    connection.send_result(msg["id"], result)


def register_websocket_commands(hass) -> None:
    for handler in (
        ws_list_system_automations,
        ws_upsert_system_automation,
        ws_set_system_automation_enabled,
        ws_delete_system_automation,
        ws_reset_system_automation_notification_text,
        ws_calibrate_appliance_power,
        ws_list_system_automation_settings,
        ws_save_system_automation_settings,
        ws_subscribe_doorbell,
        ws_confirm_doorbell,
        ws_unlock_doorbell,
        ws_arm_doorbell,
        ws_get_doorbell_diagnostics,
        ws_test_doorbell_ring,
        ws_register_snapshot_device_key,
        ws_get_doorbell_history,
    ):
        websocket_api.async_register_command(hass, handler)
