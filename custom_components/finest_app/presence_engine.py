"""Household occupancy, and what the alarm does about it.

Two halves, the appliance-cycle split (`docs/system-automations.md`):

**Sensing** — :class:`HouseholdPresenceMachine`, a pure state machine (no
Home Assistant imports) turning per-person state readings into one
"anyone home" verdict. It exists because YAML state triggers cannot express
the one hazard that matters here: ``home → unavailable → not_home``. A
tracker going quiet is *absence of evidence*, so the machine holds each
person's last-known answer through it — the same move the appliance cycle
makes for a plug that stops reporting. `binary_sensor.py` bridges it onto
``binary_sensor.finest_household_occupancy`` over the members of
``group.finest_residents`` (owners + residents; guests deliberately do not hold
the house's arming state in their pockets).

**Acting** — the four presence definitions' runtime,
:func:`async_handle_presence_event`, called by their generated automations
through ``finest_app.alarm_presence_event``. All arming and disarming goes
through :mod:`alarm_engine`'s PIN-free helpers; the household PIN exists
nowhere outside the Alarmo store.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, time as time_of_day
from typing import Any

_LOGGER = logging.getLogger(__name__)

#: The one occupancy entity, pinned like every Finest entity id.
OCCUPANCY_ENTITY_ID = "binary_sensor.finest_household_occupancy"
OCCUPANCY_UNIQUE_ID = "finest_household_occupancy"

#: The household roster group session_storage keeps in sync (owners +
#: residents; active guests live in group.finest_guests and are excluded here).
RESIDENTS_GROUP_ENTITY_ID = "group.finest_residents"

#: Definition ids (registered in system_automations.DEFINITIONS).
DEFINITION_AUTO_AWAY = "alarm_auto_away"
DEFINITION_DISARMED_AWAY = "alarm_disarmed_while_away"
DEFINITION_NIGHT = "alarm_night_schedule"
DEFINITION_ARRIVAL = "alarm_auto_disarm_on_arrival"

#: The presence pushes carry no buttons. Arm Away (on the skipped-auto-arm
#: push) and Arm Anyway (on the couldn't-arm push) armed over HTTP from the
#: lock screen with the app group's access token, which expires thirty minutes
#: after the app was last opened — so they failed for most presses. Tapping
#: the push opens the panel (the ``finest_alarm`` block), where arming, with a
#: bypass where the member may, happens in the app. No category is sent, so an
#: app build still registering those buttons shows none.

#: How long the re-arm waits for the door contact to close before giving up.
REARM_CONTACT_TIMEOUT_SECONDS = 600


# --- Sensing: the pure machine ------------------------------------------------


class HouseholdPresenceMachine:
    """Per-person last-known presence, sticky through unavailability.

    ``observe`` takes raw Home Assistant person states. ``home`` means home;
    any named zone or ``not_home`` means away; ``unknown``/``unavailable``/
    empty is *no evidence* and changes nothing — the person keeps their
    last-known answer. A person never seen has no answer at all, and a house
    where nobody has an answer reports ``anyone_home() is None`` so the
    bridge can go unavailable rather than assert an empty house.
    """

    _NO_EVIDENCE = ("", "unknown", "unavailable", "none")

    def __init__(self, last_known: dict[str, str] | None = None) -> None:
        self._last_known: dict[str, str] = {
            str(pid): ("home" if verdict == "home" else "away")
            for pid, verdict in (last_known or {}).items()
        }

    def observe(self, person_id: str, state: Any) -> bool:
        """Feed one reading; True when the household verdict may have moved."""
        pid = str(person_id or "").strip().lower()
        if not pid:
            return False
        raw = str(state or "").strip().lower()
        if raw in self._NO_EVIDENCE:
            return False
        verdict = "home" if raw == "home" else "away"
        if self._last_known.get(pid) == verdict:
            return False
        self._last_known[pid] = verdict
        return True

    def keep_only(self, person_ids: list[str]) -> None:
        """Forget people no longer in the household roster."""
        keep = {str(pid).strip().lower() for pid in person_ids}
        for pid in [p for p in self._last_known if p not in keep]:
            del self._last_known[pid]

    def anyone_home(self) -> bool | None:
        if not self._last_known:
            return None
        return any(v == "home" for v in self._last_known.values())

    def as_dict(self) -> dict[str, Any]:
        return {"last_known": dict(self._last_known)}

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> HouseholdPresenceMachine:
        raw = raw or {}
        last = raw.get("last_known")
        return cls(last if isinstance(last, dict) else None)


# --- The four instances -------------------------------------------------------


def _parse_hms(raw: Any, fallback: time_of_day) -> time_of_day:
    text = str(raw or "").strip()
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.strptime(text, fmt).time()
        except ValueError:
            continue
    return fallback


def _days_tuple(raw: Any) -> tuple[int, ...]:
    if not isinstance(raw, (list, tuple)):
        return tuple(range(7))
    days = sorted({int(d) for d in raw if isinstance(d, (int, float)) and 0 <= int(d) <= 6})
    return tuple(days) if days else tuple(range(7))


@dataclass(frozen=True)
class AutoAwayInstance:
    """Arm Away once the house has been empty for the grace period."""

    slug: str
    name: str
    grace_minutes: int = 5
    notify_scope: str = "all_household"

    def as_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "name": self.name,
            "grace_minutes": self.grace_minutes,
            "notify_scope": self.notify_scope,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> AutoAwayInstance | None:
        raw = raw or {}
        try:
            grace = int(raw.get("grace_minutes") or 5)
        except (TypeError, ValueError):
            grace = 5
        return cls(
            slug="auto_away",
            name=str(raw.get("name") or "Auto-Arm When Empty").strip(),
            grace_minutes=min(max(grace, 1), 120),
            notify_scope=str(raw.get("notify_scope") or "all_household"),
        )

    @property
    def automation_id(self) -> str:
        return "finest_system_alarm_auto_away"

    @property
    def automation_entity_id(self) -> str:
        return f"automation.{self.automation_id}"


@dataclass(frozen=True)
class DisarmedAwayInstance:
    """Warn when the alarm is disarmed while nobody is home."""

    slug: str
    name: str
    panel_entity_id: str
    rearm_contact_entity_id: str = ""
    rearm_enabled: bool = False
    notify_scope: str = "all_household"

    def as_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "name": self.name,
            "panel_entity_id": self.panel_entity_id,
            "rearm_contact_entity_id": self.rearm_contact_entity_id,
            "rearm_enabled": self.rearm_enabled,
            "notify_scope": self.notify_scope,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> DisarmedAwayInstance | None:
        raw = raw or {}
        panel = str(raw.get("panel_entity_id") or "").strip()
        if not panel.startswith("alarm_control_panel."):
            return None
        return cls(
            slug="disarmed_while_away",
            name=str(raw.get("name") or "Disarmed While Away").strip(),
            panel_entity_id=panel,
            rearm_contact_entity_id=str(
                raw.get("rearm_contact_entity_id") or ""
            ).strip(),
            rearm_enabled=bool(raw.get("rearm_enabled")),
            notify_scope=str(raw.get("notify_scope") or "all_household"),
        )

    @property
    def automation_id(self) -> str:
        return "finest_system_alarm_disarmed_while_away"

    @property
    def automation_entity_id(self) -> str:
        return f"automation.{self.automation_id}"


@dataclass(frozen=True)
class NightScheduleInstance:
    """Arm Night on a schedule; disarm (or arm Home) in the morning."""

    slug: str
    name: str
    night_at: time_of_day = time_of_day(22, 30)
    morning_at: time_of_day = time_of_day(7, 0)
    days: tuple[int, ...] = tuple(range(7))
    morning_action: str = "disarm"
    notify_scope: str = "all_household"

    def as_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "name": self.name,
            "night_at": self.night_at.strftime("%H:%M:%S"),
            "morning_at": self.morning_at.strftime("%H:%M:%S"),
            "days": list(self.days),
            "morning_action": self.morning_action,
            "notify_scope": self.notify_scope,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> NightScheduleInstance | None:
        raw = raw or {}
        morning_action = str(raw.get("morning_action") or "disarm").strip()
        if morning_action not in ("disarm", "armed_home"):
            morning_action = "disarm"
        return cls(
            slug="night_schedule",
            name=str(raw.get("name") or "Night Schedule").strip(),
            night_at=_parse_hms(raw.get("night_at"), time_of_day(22, 30)),
            morning_at=_parse_hms(raw.get("morning_at"), time_of_day(7, 0)),
            days=_days_tuple(raw.get("days")),
            morning_action=morning_action,
            notify_scope=str(raw.get("notify_scope") or "all_household"),
        )

    @property
    def automation_id(self) -> str:
        return "finest_system_alarm_night_schedule"

    @property
    def automation_entity_id(self) -> str:
        return f"automation.{self.automation_id}"


@dataclass(frozen=True)
class ArrivalInstance:
    """Disarm when the first resident arrives. Provisioned disabled: it
    converts phone presence into disarming a security system, and only the
    owner's explicit enable makes that trade."""

    slug: str
    name: str
    notify_scope: str = "all_household"

    def as_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "name": self.name,
            "notify_scope": self.notify_scope,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> ArrivalInstance | None:
        raw = raw or {}
        return cls(
            slug="auto_disarm",
            name=str(raw.get("name") or "Auto-Disarm On Arrival").strip(),
            notify_scope=str(raw.get("notify_scope") or "all_household"),
        )

    @property
    def automation_id(self) -> str:
        return "finest_system_alarm_auto_disarm"

    @property
    def automation_entity_id(self) -> str:
        return f"automation.{self.automation_id}"


# --- Acting: the runtime ------------------------------------------------------


def _panel_state(hass) -> str:
    from . import alarm_engine as falarm  # noqa: PLC0415

    entity_id = falarm.alarm_entity_id(hass)
    if not entity_id:
        return ""
    state = hass.states.get(entity_id)
    return str(getattr(state, "state", "") or "")


def _occupancy_is_off(hass) -> bool:
    state = hass.states.get(OCCUPANCY_ENTITY_ID)
    return str(getattr(state, "state", "") or "") == "off"


def _finest_alarm_block(hass) -> dict[str, str]:
    from . import alarm_engine as falarm  # noqa: PLC0415

    return {"panel_entity_id": falarm.alarm_entity_id(hass), "slug": "alarm"}


async def _notify(
    hass,
    instance,
    *,
    fallback_message: str,
    extra: dict[str, Any] | None = None,
) -> None:
    """Through the service that knows about mutes, blank text + fallbacks —
    the same shape every Finest-authored automation uses."""
    data: dict[str, Any] = {
        "tag": f"finest_{instance.slug}",
        "push": {"interruption-level": "time-sensitive", "sound": "default"},
        "finest_alarm": _finest_alarm_block(hass),
    }
    if extra:
        data.update(extra)
    await hass.services.async_call(
        "finest_app",
        "notify",
        {
            "title": "",
            "message": "",
            "fallback_title": instance.name,
            "fallback_message": fallback_message,
            "automation_entity_id": instance.automation_entity_id,
            "data": data,
        },
        blocking=False,
    )


async def _notify_could_not_arm(hass, instance, mode: str) -> None:
    """Arm refused — an open sensor, almost always. Loud about which one
    when Alarmo says, rather than silently leaving the house unguarded. The
    bypass retry is the app's (permissioned server-side), reached by tapping."""
    from . import alarm_engine as falarm  # noqa: PLC0415

    open_names: list[str] = []
    entity_id = falarm.alarm_entity_id(hass)
    state = hass.states.get(entity_id) if entity_id else None
    open_sensors = getattr(state, "attributes", {}).get("open_sensors") or {}
    if isinstance(open_sensors, dict):
        for sensor_id in open_sensors:
            sensor = hass.states.get(str(sensor_id))
            friendly = ""
            if sensor is not None:
                friendly = str(
                    sensor.attributes.get("friendly_name") or ""
                ).strip()
            open_names.append(friendly or str(sensor_id))
    what = ", ".join(open_names) if open_names else "a sensor is still open"
    await _notify(
        hass,
        instance,
        fallback_message=f"Couldn't arm: {what}.",
        extra={"finest_alarm_arm": {"mode": mode, "bypass": True}},
    )


async def _wait_for_contact_closed(hass, entity_id: str, timeout: int) -> bool:
    """The re-arm primitive: True once the contact reads closed ("off").

    The doorbell's wait-for-open, inverted — current state first (the door
    may already be shut), then an event-driven wait bounded by ``timeout``.
    """
    from homeassistant.helpers.event import (  # noqa: PLC0415
        async_track_state_change_event,
    )

    contact = str(entity_id or "").strip().lower()
    if not contact:
        return True
    current = hass.states.get(contact)
    if current is not None and current.state == "off":
        return True

    closed = asyncio.Event()

    def _on_change(event) -> None:
        new_state = event.data.get("new_state")
        if new_state is not None and new_state.state == "off":
            closed.set()

    unsub = async_track_state_change_event(hass, [contact], _on_change)
    try:
        await asyncio.wait_for(closed.wait(), timeout=timeout)
        return True
    except asyncio.TimeoutError:
        _LOGGER.info(
            "Finest alarm: %s stayed open, so the alarm was not armed again", contact
        )
        return False
    finally:
        unsub()


async def _arm_and_report(hass, instance, mode: str) -> None:
    """Arm, and say so when it did not take, at once or after the exit delay."""
    from . import alarm_engine as falarm  # noqa: PLC0415

    if not await falarm.async_arm(hass, mode):
        await _notify_could_not_arm(hass, instance, mode)
        return

    async def _follow() -> None:
        if await falarm.async_arming_failed(hass):
            await _notify_could_not_arm(hass, instance, mode)

    # Not awaited: the automation that called this would stay running.
    hass.async_create_background_task(_follow(), "finest alarm arming check")


async def async_handle_presence_event(
    hass, definition_id: str, instance, kind: str
) -> None:
    """One trip point for all four presence automations."""
    from . import alarm_engine as falarm  # noqa: PLC0415

    if definition_id == DEFINITION_AUTO_AWAY:
        if not _occupancy_is_off(hass):
            return  # someone came back during the grace period
        if _panel_state(hass) in ("armed_away", "arming"):
            return
        if await falarm.async_skip_next_arm(hass):
            await falarm.async_set_skip_next_arm(hass, False)
            await _notify(
                hass,
                instance,
                fallback_message=(
                    "The house is empty but auto-arm was skipped this once."
                ),
                extra={"finest_alarm_arm": {"mode": "armed_away", "bypass": False}},
            )
            return
        # No bypass, deliberately: arming over an open sensor leaves it
        # unguarded for the whole armed period. Failing loud beats that.
        await _arm_and_report(hass, instance, "armed_away")
        return

    if definition_id == DEFINITION_DISARMED_AWAY:
        if not _occupancy_is_off(hass):
            return
        await _notify(
            hass,
            instance,
            fallback_message="The alarm was disarmed while nobody is home.",
        )
        if instance.rearm_enabled and instance.rearm_contact_entity_id:
            closed = await _wait_for_contact_closed(
                hass,
                instance.rearm_contact_entity_id,
                REARM_CONTACT_TIMEOUT_SECONDS,
            )
            if closed and _panel_state(hass) == "disarmed":
                await falarm.async_arm(hass, "armed_home")
        return

    if definition_id == DEFINITION_NIGHT:
        from homeassistant.util import dt as dt_util  # noqa: PLC0415

        if dt_util.now().weekday() not in instance.days:
            return
        if kind == "night":
            if _panel_state(hass) in ("armed_night", "arming"):
                return
            await _arm_and_report(hass, instance, "armed_night")
            return
        if kind == "morning":
            state = _panel_state(hass)
            if instance.morning_action == "armed_home":
                if state not in ("armed_home",):
                    await falarm.async_arm(hass, "armed_home")
            elif state not in ("disarmed", ""):
                await falarm.async_disarm(hass)
        return

    if definition_id == DEFINITION_ARRIVAL:
        state = _panel_state(hass)
        if state in ("disarmed", ""):
            return
        if state == "triggered":
            # An arrival is a phone saying where it is, and a resident's phone
            # (or whoever holds its Mobile App registration) can say anything.
            # That is the feature's known price while the house is merely
            # armed; it must not also be a way to silence an alarm that is
            # going off (SEC-70). That takes the PIN or the app.
            _LOGGER.warning(
                "Finest alarm: somebody arrived while the alarm was going off; "
                "it was not disarmed automatically"
            )
            return
        await falarm.async_disarm(hass)
        return

    _LOGGER.debug("Finest alarm: unknown presence event %s/%s", definition_id, kind)
