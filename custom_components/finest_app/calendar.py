"""``calendar.finest_family``: the family calendar as a Home Assistant calendar.

The events live in Finest's store (:mod:`.family_calendar`); this entity is
how Home Assistant sees them — the Calendar panel, dashboard calendar cards,
calendar triggers in automations and ``calendar.get_events`` (scripts,
Assist). It is the same id the app's dashboard tile uses.

Two config-entry options decide what Home Assistant gets
(``docs/family-calendar.md``, "Design and reasoning"):

- ``family_calendar_ha_entity``: whether the entity exists. Default off on
  every home; the owner turns it on. Home Assistant cannot tell this
  entity who is asking, and every Finest member can read entities (limited
  members' own ``Finest:`` groups read everything, the rest are in
  ``system-users``), so
  while it exists every Home Assistant user — guests included — can read the
  calendar here, whatever their ``calendar.view`` says in Finest.
- ``family_calendar_ha_editing``: whether Home Assistant may create, change
  and delete events (``supported_features``). Default off. When on, every
  Home Assistant user who may control this entity can edit, whatever their
  ``calendar.edit`` says; a limited member can only when their allowlist
  covers ``calendar.finest_family``. Edits
  go through the same writer as the app, so attendees and the creator of an
  existing event are kept, and Home Assistant's "this event" / "this and
  future events" map onto skipped dates and a repeat end.

Both are read live: switching them takes effect without a restart
(:data:`SIGNAL_FAMILY_CALENDAR_OPTIONS`).
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any

from homeassistant.components.calendar import (
    CalendarEntity,
    CalendarEntityFeature,
    CalendarEvent,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from . import family_calendar as fcal

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"

ENTITY_ID = "calendar.finest_family"
UNIQUE_ID = "finest_family_calendar"
#: Fired by the options listener in ``__init__.py`` after the entry's
#: options change.
SIGNAL_FAMILY_CALENDAR_OPTIONS = "finest_app_family_calendar_options"
#: How far ahead ``event`` (the entity state) looks for the next occurrence.
_NEXT_EVENT_HORIZON = timedelta(days=400)
_THIS_AND_FUTURE = "THISANDFUTURE"

_ENTITY_KEY = "family_calendar_entity"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add the entity when Home Assistant should show the calendar, and add
    or remove it when the owner changes that option."""
    root = hass.data.setdefault(DOMAIN, {})

    @callback
    def _sync() -> None:
        enabled = fcal.ha_entity_enabled(hass, dict(entry.options))
        entity: FinestFamilyCalendarEntity | None = root.get(_ENTITY_KEY)
        if enabled and entity is None:
            entity = FinestFamilyCalendarEntity(entry)
            root[_ENTITY_KEY] = entity
            async_add_entities([entity])
        elif enabled and entity is not None:
            entity.async_options_changed()
        else:
            root.pop(_ENTITY_KEY, None)
            # Removed from the registry, so Home Assistant does not keep an
            # "unavailable" calendar the owner chose to hide; the registry
            # removal also takes the live entity down.
            registry = er.async_get(hass)
            registered = registry.async_get_entity_id("calendar", DOMAIN, UNIQUE_ID)
            if registered:
                registry.async_remove(registered)
            elif entity is not None:
                hass.async_create_task(entity.async_remove(force_remove=True))

    _sync()
    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_FAMILY_CALENDAR_OPTIONS, _sync)
    )

    @callback
    def _forget() -> None:
        root.pop(_ENTITY_KEY, None)

    entry.async_on_unload(_forget)


def _local_tz():
    return dt_util.get_default_time_zone()


def _now_wall_clock() -> datetime:
    return dt_util.now().astimezone(_local_tz()).replace(tzinfo=None)


def _to_wall_clock(value: date | datetime) -> tuple[datetime, bool]:
    """``(wall-clock datetime, all_day)`` for a value from Home Assistant."""
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(_local_tz())
        return value.replace(tzinfo=None, microsecond=0), False
    return datetime(value.year, value.month, value.day), True


def _aware(wall: datetime) -> datetime:
    """``wall`` in the home's zone. A time inside the spring-forward gap
    (02:30 on the night clocks jump to 03:00) does not exist; the UTC round
    trip moves it forward to the time the clock actually shows (03:30)."""
    tz = _local_tz()
    return wall.replace(tzinfo=tz).astimezone(timezone.utc).astimezone(tz)


def _aware_span(start: datetime, end: datetime) -> tuple[datetime, datetime]:
    """Aware start and end; an end the gap pushed before its start keeps the
    event's wall-clock length instead, so the end trigger never fires before
    the start one."""
    aware_start, aware_end = _aware(start), _aware(end)
    if aware_end <= aware_start:
        aware_end = aware_start + (end - start)
    return aware_start, aware_end


def _ha_event(event: dict, start: datetime, end: datetime) -> CalendarEvent:
    all_day = bool(event.get("all_day"))
    repeating = (event.get("repeat") or fcal.REPEAT_NONE) != fcal.REPEAT_NONE
    if all_day:
        ha_start: date | datetime = start.date()
        ha_end: date | datetime = end.date()
    else:
        ha_start, ha_end = _aware_span(start, end)
    return CalendarEvent(
        start=ha_start,
        end=ha_end,
        summary=event.get("title") or "",
        description=event.get("notes") or None,
        location=event.get("location") or None,
        uid=event.get("id"),
        recurrence_id=fcal.recurrence_id_for(start, all_day) if repeating else None,
        rrule=fcal.repeat_to_rrule(event),
    )


def _raw_from_ha(values: dict[str, Any], base: dict | None) -> dict:
    """A save payload from Home Assistant's event fields, keeping what Home
    Assistant cannot express (attendees, skipped dates) from ``base``."""
    if "dtstart" not in values or "dtend" not in values:
        raise HomeAssistantError("The event needs a start and an end.")
    start, all_day = _to_wall_clock(values["dtstart"])
    end, _ = _to_wall_clock(values["dtend"])
    try:
        repeat, until = fcal.rrule_to_repeat(
            values.get("rrule"), start, all_day=all_day, local_tz=_local_tz()
        )
    except ValueError as err:
        raise HomeAssistantError(str(err)) from err
    raw: dict[str, Any] = {
        "title": values.get("summary") or "",
        "start": fcal.format_wall_clock(start),
        "end": fcal.format_wall_clock(end),
        "all_day": all_day,
        "attendees": list((base or {}).get("attendees") or []),
        "location": values.get("location") or "",
        "notes": values.get("description") or "",
        "repeat": repeat,
    }
    if until is not None:
        raw["until"] = fcal.format_wall_clock(until)
    if base is not None and repeat == base.get("repeat"):
        raw["exdates"] = list(base.get("exdates") or [])
    return raw


def _occurrence(recurrence_id: str) -> datetime:
    parsed = fcal.parse_recurrence_id(recurrence_id)
    if parsed is None:
        raise HomeAssistantError("That occurrence is not valid.")
    return parsed


class FinestFamilyCalendarEntity(CalendarEntity):
    """The household's family calendar."""

    _attr_has_entity_name = False
    _attr_name = "Finest Family"
    _attr_icon = "mdi:calendar-account"
    _attr_should_poll = False

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = UNIQUE_ID
        self.entity_id = ENTITY_ID
        self._events: list[dict] = []

    @property
    def supported_features(self) -> CalendarEntityFeature:
        if fcal.ha_editing_enabled(self.hass, dict(self._entry.options)):
            return (
                CalendarEntityFeature.CREATE_EVENT
                | CalendarEntityFeature.UPDATE_EVENT
                | CalendarEntityFeature.DELETE_EVENT
            )
        return CalendarEntityFeature(0)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._events = await fcal.async_list_events(self.hass)
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, fcal.SIGNAL_FAMILY_CALENDAR_UPDATED, self._async_changed
            )
        )

    @callback
    def _async_changed(self) -> None:
        self.hass.async_create_task(self._async_reload())

    async def _async_reload(self) -> None:
        self._events = await fcal.async_list_events(self.hass)
        if self.hass is not None and self.entity_id:
            self.async_write_ha_state()

    @callback
    def async_options_changed(self) -> None:
        """Editing switched on or off: the features change, nothing else."""
        if self.hass is not None:
            self.async_write_ha_state()

    @property
    def event(self) -> CalendarEvent | None:
        """The current or next occurrence."""
        now = _now_wall_clock()
        best: tuple[datetime, datetime, dict] | None = None
        for event in self._events:
            first = next(
                fcal.iter_occurrences(event, now, now + _NEXT_EVENT_HORIZON), None
            )
            if first is None:
                continue
            if best is None or first[0] < best[0]:
                best = (first[0], first[1], event)
        if best is None:
            return None
        return _ha_event(best[2], best[0], best[1])

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        frm, _ = _to_wall_clock(start_date)
        to, _ = _to_wall_clock(end_date)
        # The app's own list is held to this window; Home Assistant's
        # calendar.get_events and its REST view were not (SEC-63), and every
        # repeating event is expanded across whatever is asked for.
        if to - frm > fcal.MAX_LIST_WINDOW:
            to = frm + fcal.MAX_LIST_WINDOW
        out: list[CalendarEvent] = []
        for event in await fcal.async_list_events(hass):
            for occ_start, occ_end in fcal.iter_occurrences(event, frm, to):
                out.append(_ha_event(event, occ_start, occ_end))
        out.sort(key=lambda e: (e.start_datetime_local, e.uid or ""))
        return out

    def _require_editing(self) -> None:
        if not fcal.ha_editing_enabled(self.hass, dict(self._entry.options)):
            raise HomeAssistantError(
                "Editing the family calendar from Home Assistant is switched off."
            )

    async def async_create_event(self, **kwargs: Any) -> None:
        self._require_editing()
        try:
            await fcal.async_save_event(self.hass, _raw_from_ha(kwargs, None), creator=None)
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err

    async def async_update_event(
        self,
        uid: str,
        event: dict[str, Any],
        recurrence_id: str | None = None,
        recurrence_range: str | None = None,
    ) -> None:
        self._require_editing()
        existing = await fcal.async_get_event(self.hass, uid)
        if existing is None:
            raise HomeAssistantError("This event no longer exists.")
        try:
            if not recurrence_id:
                raw = _raw_from_ha(event, existing)
                raw["id"] = uid
                await fcal.async_save_event(self.hass, raw, creator=None)
                return
            occurrence = _occurrence(recurrence_id)
            if recurrence_range == _THIS_AND_FUTURE:
                raw = _raw_from_ha(event, existing)
                raw.pop("exdates", None)
                await fcal.async_split_series(
                    self.hass, uid, occurrence, raw, creator=existing.get("created_by")
                )
                return
            # This occurrence only: skip it in the series and save the
            # edited copy as its own one-off event, in one validated step.
            single = _raw_from_ha({**event, "rrule": None}, existing)
            single.pop("exdates", None)
            await fcal.async_replace_occurrence(
                self.hass, uid, occurrence, single, creator=existing.get("created_by")
            )
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err

    async def async_delete_event(
        self,
        uid: str,
        recurrence_id: str | None = None,
        recurrence_range: str | None = None,
    ) -> None:
        self._require_editing()
        try:
            if not recurrence_id:
                if not await fcal.async_delete_event(self.hass, uid):
                    raise HomeAssistantError("This event no longer exists.")
                return
            occurrence = _occurrence(recurrence_id)
            if recurrence_range == _THIS_AND_FUTURE:
                if not await fcal.async_end_series(self.hass, uid, occurrence):
                    raise HomeAssistantError("This event no longer exists.")
                return
            if await fcal.async_exclude_occurrence(self.hass, uid, occurrence) is None:
                raise HomeAssistantError("This event no longer exists.")
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err
