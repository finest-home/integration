"""The household's shared family calendar: model, storage and recurrence.

One calendar the whole household shares (``docs/family-calendar.md``). The
app's ``FamilyCalendarEvent`` (``app/lib/services/family_calendar/
family_calendar_models.dart``) is the wire shape; this module owns the stored
copy and is the only writer. The ``finest_app/calendar_*`` commands
(:mod:`.ws_family_calendar`) and the ``calendar.finest_family`` entity
(:mod:`.calendar`) both go through :func:`async_save_event`,
:func:`async_delete_event`, :func:`async_exclude_occurrence` and
:func:`async_split_series`, so every change fires the same bus event, entity
signal and phone push whichever side made it.

Times are wall-clock local times without a zone, as the app sends them: the
household agrees on local time, and a dentist at 9:00 stays at 9:00 across a
DST change. Only ``updated_at`` and tombstones are UTC.

- ``finest/family_calendar`` — ``{"events": {id: event}, "tombstones": {id: deleted_at}}``

The store is written ``private=True`` (0600): household events are personal.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from typing import Any

from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"

STORAGE_SUBDIR_FINEST = "finest"
STORAGE_KEY_FAMILY_CALENDAR = f"{STORAGE_SUBDIR_FINEST}/family_calendar"
STORAGE_VERSION = 1

#: Fired on the bus after every change; ``finest_app/subscribe_calendar``
#: forwards it. Data: ``{"action": "saved", "event": {...}}`` or
#: ``{"action": "deleted", "id": "..."}``.
EVENT_FAMILY_CALENDAR_UPDATED = "finest_app_family_calendar_updated"
#: Dispatcher signal for the ``calendar.finest_family`` entity (no payload).
SIGNAL_FAMILY_CALENDAR_UPDATED = "finest_app_family_calendar_changed"

REPEAT_NONE = "none"
REPEATS = (REPEAT_NONE, "daily", "weekly", "biweekly", "monthly")
_STEP_DAYS = {"daily": 1, "weekly": 7, "biweekly": 14}

MAX_EVENTS = 5000
MAX_TITLE = 200
MAX_LOCATION = 200
MAX_NOTES = 2000
MAX_ATTENDEES = 50
MAX_EXDATES = 500
#: Alerts are minutes before the start (``alert_minutes`` for everyone,
#: ``person_alerts`` per ``person.*``); -1 means no alert. Absent means the
#: app's default. See :func:`_merged_alerts` for who may change which.
ALERT_NONE = -1
MAX_ALERT_MINUTES = 4 * 7 * 24 * 60
MAX_PERSON_ALERTS = 50
#: ``alert_editor`` of an owner or co-owner: every alert on the event.
ALERT_EDITOR_ALL = "*"
#: ``async_set_alert`` target for the alert everyone gets.
ALERT_TARGET_EVERYONE = "everyone"
MAX_EVENT_LENGTH = timedelta(days=400)
#: Longest window ``calendar_list`` answers for ``from``/``to``.
MAX_LIST_WINDOW = timedelta(days=400)
#: How long a deletion is remembered for incremental phone sync. A phone
#: whose cursor is older than this is told to fetch everything again.
TOMBSTONE_HORIZON = timedelta(days=90)
#: Deletions remembered at once. Only time pruned them, so adding an event
#: and deleting it, repeated, grew the store for 90 days (SEC-63). Past this
#: the oldest go, and a phone syncing from before them is told to start over
#: (``tombstone_floor``), exactly as one syncing from before the horizon is.
MAX_TOMBSTONES = 5000
#: Guard for expansion loops; no real window gets near it.
_MAX_EXPANSION_STEPS = 20000

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_PERSON_RE = re.compile(r"^person\.[a-z0-9_]+$")
_WALL_CLOCK_FMT = "%Y-%m-%dT%H:%M:%S"

_STATE_KEY = "family_calendar_state"


#: Config-entry options, set on the panel Home tab
#: (``finest_app/save_integration_admin_settings``). Unset means off on every
#: home: Home Assistant cannot tell the calendar entity who is asking, so
#: while it exists every Home Assistant user -- guests included -- can read
#: the calendar there, whatever Finest says. An owner turns it on. Editing
#: from HA is off unless the owner switches it on too.
#:
#: Own homes used to default to on; :func:`async_migrate_default_off`
#: turns it off once on a home that never chose and says so.
CONF_HA_ENTITY = "family_calendar_ha_entity"
CONF_HA_EDITING = "family_calendar_ha_editing"


def _entry_options(hass) -> dict:
    from . import nestfi_access as nestfi  # noqa: PLC0415

    try:
        options = nestfi.entry_options(hass, DOMAIN)
    except Exception:  # noqa: BLE001 - no entry yet means defaults
        return {}
    return options if isinstance(options, dict) else {}


def ha_entity_default(hass) -> bool:
    """Off on every home: the owner turns the copy in Home Assistant on."""
    del hass
    return False


async def async_migrate_default_off(hass, entry) -> bool:
    """Once: a home that never chose and has ``calendar.finest_family`` (the
    old own-home default) gets it turned off, with a notification and a
    panel note saying where to turn it back on. Returns whether it did."""
    from homeassistant.helpers import entity_registry as er  # noqa: PLC0415

    from . import ha_changes  # noqa: PLC0415
    from .calendar import UNIQUE_ID  # noqa: PLC0415

    options = dict(entry.options or {})
    if CONF_HA_ENTITY in options:
        return False
    registry = er.async_get(hass)
    if not registry.async_get_entity_id("calendar", DOMAIN, UNIQUE_ID):
        return False
    options[CONF_HA_ENTITY] = False
    options[CONF_HA_EDITING] = False
    hass.config_entries.async_update_entry(entry, options=options)
    await ha_changes.async_notice(
        hass,
        ha_changes.NOTICE_CALENDAR_DEFAULT,
        "Family calendar in Home Assistant",
        ha_changes.CALENDAR_DEFAULT_MESSAGE,
    )
    return True


def ha_entity_enabled(hass, options: dict | None = None) -> bool:
    """Whether ``calendar.finest_family`` exists in Home Assistant."""
    opts = _entry_options(hass) if options is None else options
    if CONF_HA_ENTITY in opts:
        return bool(opts[CONF_HA_ENTITY])
    return ha_entity_default(hass)


def ha_editing_enabled(hass, options: dict | None = None) -> bool:
    """Whether Home Assistant may create, change and delete events."""
    opts = _entry_options(hass) if options is None else options
    return ha_entity_enabled(hass, opts) and bool(opts.get(CONF_HA_EDITING, False))


# --------------------------------------------------------------------------
# Parsing and normalisation
# --------------------------------------------------------------------------


def parse_wall_clock(raw: Any) -> datetime | None:
    """A zone-less local time, or None when it is not one.

    Accepts what Dart's ``DateTime.toIso8601String`` sends for a local time
    (``2026-11-10T09:00:00.000``) and a bare date. A value carrying a zone or
    offset is refused: the calendar is wall-clock by design, and silently
    converting would move events across DST.
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    try:
        if len(text) == 10:
            parsed_date = date.fromisoformat(text)
            return datetime(parsed_date.year, parsed_date.month, parsed_date.day)
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        return None
    return parsed.replace(microsecond=0)


def format_wall_clock(value: datetime) -> str:
    return value.strftime(_WALL_CLOCK_FMT)


def parse_utc(raw: Any) -> datetime | None:
    """An ISO instant; a value without an offset is taken as UTC."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _text(raw: Any) -> str:
    return raw.strip() if isinstance(raw, str) else ""


def _alert_value(raw: Any) -> int:
    # bool is an int in Python; True must not mean "1 minute before".
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError("That alert is not valid.")
    if raw < ALERT_NONE or raw > MAX_ALERT_MINUTES:
        raise ValueError("That alert is not valid.")
    return raw


def _stored_alerts(base: dict | None) -> tuple[int | None, dict[str, int]]:
    """``(alert_minutes, person_alerts)`` of a stored event, tolerating
    anything malformed (it is dropped, not refused: it is already stored)."""
    if not isinstance(base, dict):
        return None, {}
    everyone = base.get("alert_minutes")
    try:
        everyone = None if everyone is None else _alert_value(everyone)
    except ValueError:
        everyone = None
    persons: dict[str, int] = {}
    raw_persons = base.get("person_alerts")
    if isinstance(raw_persons, dict):
        for person, minutes in raw_persons.items():
            try:
                value = _alert_value(minutes)
            except ValueError:
                continue
            key = _text(person).lower()
            if _PERSON_RE.match(key):
                persons[key] = value
    return everyone, persons


def _person_alerts_from(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict) or len(raw) > MAX_PERSON_ALERTS:
        raise ValueError("The alerts have to be minutes for people in this home.")
    out: dict[str, Any] = {}
    for person, minutes in raw.items():
        key = _text(person).lower()
        if not _PERSON_RE.match(key):
            raise ValueError("The alerts have to be minutes for people in this home.")
        out[key] = minutes
    return out


def _merged_alerts(
    raw: dict, base: dict | None, editor: str | None
) -> tuple[int | None, dict[str, int]]:
    """The alerts an event ends up with when ``editor`` saves ``raw`` over
    ``base`` (the stored event, or the series a copy is made from).

    - :data:`ALERT_EDITOR_ALL` (an owner or co-owner): ``alert_minutes``
      (everyone) and ``person_alerts`` (one per person) are taken as sent;
      ``null`` clears.
    - a ``person.*`` (any other member): only that person's own entry in
      ``person_alerts`` is taken; everyone's alert and the other people's
      stay as they were, whatever the payload says.
    - None (Home Assistant's calendar entity, internal rewrites): nothing
      is taken.

    A field missing from the payload always keeps what is stored, so an app
    that predates alerts never wipes them when it saves an event.
    """
    everyone, persons = _stored_alerts(base)
    if editor == ALERT_EDITOR_ALL:
        if "alert_minutes" in raw:
            value = raw["alert_minutes"]
            everyone = None if value is None else _alert_value(value)
        if "person_alerts" in raw:
            sent = raw["person_alerts"]
            persons = {}
            if sent is not None:
                for person, minutes in _person_alerts_from(sent).items():
                    if minutes is not None:
                        persons[person] = _alert_value(minutes)
    elif editor and _PERSON_RE.match(editor) and "person_alerts" in raw:
        sent = raw["person_alerts"]
        theirs = _person_alerts_from(sent).get(editor) if sent is not None else None
        if theirs is None:
            persons.pop(editor, None)
        else:
            persons[editor] = _alert_value(theirs)
    return everyone, persons


def normalize_event(
    raw: Any,
    *,
    existing: dict | None = None,
    creator: str | None = None,
    now: datetime | None = None,
    alert_editor: str | None = None,
    alert_base: dict | None = None,
) -> dict:
    """The stored (and wire) form of ``raw``, or ``ValueError`` with a
    message the app can show as is.

    ``created_by`` and ``updated_at`` are the server's: a payload value is
    ignored. A new event takes ``creator`` (the session's ``person.*``, or
    None for one made from Home Assistant); an update keeps whoever created
    it.

    Alerts follow :func:`_merged_alerts`: ``alert_editor`` says whose may
    change, and they start from ``alert_base`` (default ``existing``).
    """
    if not isinstance(raw, dict):
        raise ValueError("The event is missing.")

    raw_id = raw.get("id")
    if raw_id is None or raw_id == "":
        event_id = uuid.uuid4().hex
    else:
        event_id = str(raw_id)
        if not _ID_RE.match(event_id):
            raise ValueError("The event id is not valid.")

    title = _text(raw.get("title"))
    if not title:
        raise ValueError("Give the event a title.")
    if len(title) > MAX_TITLE:
        raise ValueError("The title is too long.")

    all_day = raw.get("all_day") is True
    start = parse_wall_clock(raw.get("start"))
    end = parse_wall_clock(raw.get("end"))
    if start is None:
        raise ValueError("The start time is not valid.")
    if end is None:
        raise ValueError("The end time is not valid.")
    if end <= start:
        raise ValueError("The event has to end after it starts.")
    if end - start > MAX_EVENT_LENGTH:
        raise ValueError("An event can last at most 400 days.")
    if all_day and (start.time() != datetime.min.time() or end.time() != datetime.min.time()):
        raise ValueError("An all-day event has to start and end at midnight.")

    raw_attendees = raw.get("attendees")
    if raw_attendees is None:
        raw_attendees = []
    if not isinstance(raw_attendees, list):
        raise ValueError("Who's going has to be a list of people in this home.")
    attendees: list[str] = []
    for item in raw_attendees:
        person = _text(item).lower()
        if not _PERSON_RE.match(person):
            raise ValueError("Who's going has to be a list of people in this home.")
        if person not in attendees:
            attendees.append(person)
    if len(attendees) > MAX_ATTENDEES:
        raise ValueError("Too many people on one event.")

    location = _text(raw.get("location"))
    if len(location) > MAX_LOCATION:
        raise ValueError("The location is too long.")
    notes = _text(raw.get("notes"))
    if len(notes) > MAX_NOTES:
        raise ValueError("The notes are too long.")

    repeat = raw.get("repeat") or REPEAT_NONE
    if repeat not in REPEATS:
        raise ValueError("That repeat is not supported.")

    until: datetime | None = None
    exdates: list[datetime] = []
    if repeat != REPEAT_NONE:
        if raw.get("until") not in (None, ""):
            until = parse_wall_clock(raw.get("until"))
            if until is None:
                raise ValueError("The repeat end is not valid.")
            if until <= start:
                raise ValueError("The repeat has to end after the first event.")
        raw_exdates = raw.get("exdates")
        if raw_exdates not in (None, ""):
            if not isinstance(raw_exdates, list):
                raise ValueError("The skipped dates are not valid.")
            parsed_all: list[datetime] = []
            for item in raw_exdates:
                parsed = parse_wall_clock(item)
                if parsed is None:
                    raise ValueError("The skipped dates are not valid.")
                parsed_all.append(parsed)
            parsed_all = _shifted_with_series(existing, parsed_all, start)
            exdates = sorted({x for x in parsed_all if x >= start})
            if len(exdates) > MAX_EXDATES:
                raise ValueError("Too many skipped dates on one event.")

    if existing is not None:
        created_by = existing.get("created_by")
    else:
        created_by = creator if creator and _PERSON_RE.match(creator) else None

    event: dict[str, Any] = {
        "id": event_id,
        "title": title,
        "start": format_wall_clock(start),
        "end": format_wall_clock(end),
        "all_day": all_day,
        "attendees": attendees,
    }
    if location:
        event["location"] = location
    if notes:
        event["notes"] = notes
    if repeat != REPEAT_NONE:
        event["repeat"] = repeat
        if until is not None:
            event["until"] = format_wall_clock(until)
        # A skipped date that is no longer an occurrence (the series moved,
        # or the repeat changed) would match nothing now and could match
        # something later; keep only real ones.
        exdates = [x for x in exdates if is_occurrence_start(event, x)]
        if exdates:
            event["exdates"] = [format_wall_clock(x) for x in exdates]
    everyone, persons = _merged_alerts(
        raw, alert_base if alert_base is not None else existing, alert_editor
    )
    if everyone is not None:
        event["alert_minutes"] = everyone
    if persons:
        event["person_alerts"] = dict(sorted(persons.items()))
    if created_by:
        event["created_by"] = created_by
    event["updated_at"] = (now or utc_now()).isoformat()
    return event


def _shifted_with_series(
    existing: dict | None, exdates: list[datetime], new_start: datetime
) -> list[datetime]:
    """When an update moves a repeating series' start and leaves its skipped
    dates as they were, move them with it: "Swimming moves from 17:00 to
    18:00" must keep last week's cancellation cancelled, not bring it back
    at 18:00 next to the one-off copy that replaced it."""
    if existing is None or (existing.get("repeat") or REPEAT_NONE) == REPEAT_NONE:
        return exdates
    old_start = parse_wall_clock(existing.get("start"))
    if old_start is None or old_start == new_start:
        return exdates
    stored = sorted(
        x for x in (parse_wall_clock(v) for v in existing.get("exdates") or []) if x
    )
    if sorted(exdates) != stored:
        return exdates
    delta = new_start - old_start
    return [x + delta for x in exdates]


# --------------------------------------------------------------------------
# Recurrence
# --------------------------------------------------------------------------


def _add_months_exact(value: datetime, months: int) -> datetime | None:
    """``value`` moved by whole months keeping the day, or None when the
    target month has no such day (31 January + 1 month) — Apple Calendar's
    rule, and the app's ``_addMonthsExact``."""
    total = value.month - 1 + months
    year = value.year + total // 12
    month = total % 12 + 1
    try:
        return value.replace(year=year, month=month)
    except ValueError:
        return None


def _event_bounds(event: dict) -> tuple[datetime, datetime] | None:
    start = parse_wall_clock(event.get("start"))
    end = parse_wall_clock(event.get("end"))
    if start is None or end is None or end <= start:
        return None
    return start, end


def iter_occurrences(
    event: dict, frm: datetime, to: datetime
) -> Iterator[tuple[datetime, datetime]]:
    """Every ``(start, end)`` of ``event`` that overlaps ``[frm, to)``.

    Wall-clock arithmetic throughout. ``until`` bounds occurrence starts
    (exclusive) and ``exdates`` drops single occurrences by their start.
    """
    bounds = _event_bounds(event)
    if bounds is None:
        return
    start, end = bounds
    duration = end - start
    repeat = event.get("repeat") or REPEAT_NONE
    if repeat == REPEAT_NONE:
        if start < to and end > frm:
            yield start, end
        return

    until = parse_wall_clock(event.get("until")) if event.get("until") else None
    limit = min(to, until) if until is not None else to
    skipped = {
        parsed
        for parsed in (parse_wall_clock(x) for x in event.get("exdates") or [])
        if parsed is not None
    }

    if repeat in _STEP_DAYS:
        step = timedelta(days=_STEP_DAYS[repeat])
        first = 0
        if frm - duration > start:
            first = max(0, (frm - duration - start) // step)
        index = first
        for _ in range(_MAX_EXPANSION_STEPS):
            occ_start = start + step * index
            if occ_start >= limit:
                return
            occ_end = occ_start + duration
            if occ_end > frm and occ_start not in skipped:
                yield occ_start, occ_end
            index += 1
        return

    if repeat == "monthly":
        months = 0
        if frm > start:
            months = max(
                0,
                (frm.year - start.year) * 12
                + (frm.month - start.month)
                - duration.days // 28
                - 2,
            )
        for _ in range(_MAX_EXPANSION_STEPS):
            # Months without the day are skipped, so the candidate can be
            # None; the month index still advances.
            occ_start = _add_months_exact(start, months)
            months += 1
            if occ_start is None:
                if months > 12 * 2000:
                    return
                continue
            if occ_start >= limit:
                return
            occ_end = occ_start + duration
            if occ_end > frm and occ_start not in skipped:
                yield occ_start, occ_end


def is_occurrence_start(event: dict, when: datetime) -> bool:
    """Whether ``when`` is the start of one of ``event``'s occurrences
    (exdates included as "not an occurrence")."""
    for occ_start, _ in iter_occurrences(event, when, when + timedelta(seconds=1)):
        if occ_start == when:
            return True
    return False


def has_occurrence_in(event: dict, frm: datetime, to: datetime) -> bool:
    return next(iter_occurrences(event, frm, to), None) is not None


def events_in_range(events: list[dict], frm: datetime, to: datetime) -> list[dict]:
    """The base events with any occurrence in ``[frm, to)``. The app expands
    them itself (``FamilyCalendarService.occurrences``)."""
    return [event for event in events if has_occurrence_in(event, frm, to)]


# --------------------------------------------------------------------------
# RRULE mapping (Home Assistant's calendar entity and .ics export)
# --------------------------------------------------------------------------

_WEEKDAY_CODES = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")


def _format_ical_datetime(value: datetime, all_day: bool) -> str:
    return value.strftime("%Y%m%d") if all_day else value.strftime("%Y%m%dT%H%M%S")


def repeat_to_rrule(event: dict) -> str | None:
    """RFC 5545 RRULE (without the ``RRULE:`` prefix) for ``event``'s repeat,
    or None. RFC 5545 skips monthly dates that do not exist, the same rule
    the app uses. ``until`` is exclusive here and inclusive in RFC 5545, so
    the last allowed start is one second earlier (one day for all-day)."""
    repeat = event.get("repeat") or REPEAT_NONE
    if repeat == REPEAT_NONE:
        return None
    parts = {
        "daily": ["FREQ=DAILY"],
        "weekly": ["FREQ=WEEKLY"],
        "biweekly": ["FREQ=WEEKLY", "INTERVAL=2"],
        "monthly": ["FREQ=MONTHLY"],
    }[repeat]
    until = parse_wall_clock(event.get("until")) if event.get("until") else None
    if until is not None:
        all_day = bool(event.get("all_day"))
        last = until - timedelta(seconds=1)
        parts.append(f"UNTIL={_format_ical_datetime(last, all_day)}")
    return ";".join(parts)


def _parse_ical_until(raw: str, *, all_day: bool, local_tz) -> datetime:
    """An RRULE ``UNTIL`` (inclusive) as the model's exclusive ``until``."""
    text = raw.strip().upper()
    if len(text) == 8:
        parsed_date = datetime.strptime(text, "%Y%m%d")
        return parsed_date + timedelta(days=1)
    if text.endswith("Z"):
        instant = datetime.strptime(text[:-1], "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
        if local_tz is not None:
            instant = instant.astimezone(local_tz)
        wall = instant.replace(tzinfo=None)
    else:
        wall = datetime.strptime(text, "%Y%m%dT%H%M%S")
    if all_day:
        return datetime(wall.year, wall.month, wall.day) + timedelta(days=1)
    return wall + timedelta(seconds=1)


def rrule_to_repeat(
    rrule: str | None, start: datetime, *, all_day: bool, local_tz=None
) -> tuple[str, datetime | None]:
    """``(repeat, until)`` for an RRULE from Home Assistant, or ValueError.

    Only what the app can show is accepted: daily, weekly, every two weeks
    and monthly on the start's day, optionally ending (UNTIL or COUNT). The
    BYDAY / BYMONTHDAY the HA frontend adds are accepted when they only
    restate the start's weekday or day of month.
    """
    if not rrule:
        return REPEAT_NONE, None
    text = rrule.strip()
    if text.upper().startswith("RRULE:"):
        text = text[6:]
    fields: dict[str, str] = {}
    for part in text.split(";"):
        if not part:
            continue
        if "=" not in part:
            raise ValueError("That repeat is not supported by the family calendar.")
        key, value = part.split("=", 1)
        fields[key.strip().upper()] = value.strip().upper()

    freq = fields.pop("FREQ", "")
    interval = fields.pop("INTERVAL", "1")
    fields.pop("WKST", None)
    byday = fields.pop("BYDAY", None)
    bymonthday = fields.pop("BYMONTHDAY", None)
    until_raw = fields.pop("UNTIL", None)
    count_raw = fields.pop("COUNT", None)
    unsupported = ValueError(
        "The family calendar repeats daily, weekly, every two weeks or monthly on "
        "the same day. Change the repeat or edit the event in Finest."
    )
    if fields:
        raise unsupported

    if freq == "DAILY" and interval == "1":
        repeat = "daily"
    elif freq == "WEEKLY" and interval in ("1", "2"):
        repeat = "weekly" if interval == "1" else "biweekly"
    elif freq == "MONTHLY" and interval == "1":
        repeat = "monthly"
    else:
        raise unsupported
    if byday is not None and not (
        repeat in ("weekly", "biweekly") and byday == _WEEKDAY_CODES[start.weekday()]
    ):
        raise unsupported
    if bymonthday is not None and not (repeat == "monthly" and bymonthday == str(start.day)):
        raise unsupported
    if until_raw and count_raw:
        raise unsupported

    until: datetime | None = None
    if until_raw:
        try:
            until = _parse_ical_until(until_raw, all_day=all_day, local_tz=local_tz)
        except ValueError as err:
            raise unsupported from err
    elif count_raw:
        try:
            count = int(count_raw)
        except ValueError as err:
            raise unsupported from err
        if count < 1:
            raise unsupported
        probe = {
            "start": format_wall_clock(start),
            "end": format_wall_clock(start + timedelta(seconds=1)),
            "repeat": repeat,
        }
        seen = 0
        for occ_start, _ in iter_occurrences(probe, start, datetime.max - timedelta(days=1)):
            seen += 1
            if seen == count:
                until = occ_start + timedelta(seconds=1)
                break
        if until is None:
            # Past the expansion guard: refusing beats a series that never ends.
            raise unsupported
    if until is not None and until <= start:
        raise unsupported
    return repeat, until


def recurrence_id_for(occurrence_start: datetime, all_day: bool) -> str:
    """The ``recurrence_id`` Home Assistant gets for one occurrence."""
    return _format_ical_datetime(occurrence_start, all_day)


def parse_recurrence_id(raw: str) -> datetime | None:
    text = (raw or "").strip()
    for fmt in ("%Y%m%dT%H%M%S", "%Y%m%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return parse_wall_clock(text)


# --------------------------------------------------------------------------
# .ics export
# --------------------------------------------------------------------------


def _ical_escape(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace("\r", "\\n")
    )


def _ical_fold(line: str) -> str:
    """Fold at 75 octets (RFC 5545 §3.1) without splitting a character."""
    out: list[str] = []
    current = ""
    current_len = 0
    for char in line:
        size = len(char.encode("utf-8"))
        limit = 75 if not out else 74
        if current_len + size > limit:
            out.append(current)
            current, current_len = "", 0
        current += char
        current_len += size
    out.append(current)
    return "\r\n ".join(out)


def export_ics(events: list[dict]) -> str:
    """The calendar as RFC 5545 text with floating (local) times.

    Attendees and the creator are ``person.*`` ids, which mean nothing
    outside this home, so they travel as ``X-FINEST-*`` properties that other
    calendars ignore and a later import can read back.
    """
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Finest//Family calendar//EN",
        "CALSCALE:GREGORIAN",
        "X-WR-CALNAME:Finest Family",
    ]
    for event in sorted(events, key=lambda e: (e.get("start", ""), e.get("id", ""))):
        bounds = _event_bounds(event)
        if bounds is None:
            continue
        start, end = bounds
        all_day = bool(event.get("all_day"))
        stamp = parse_utc(event.get("updated_at")) or utc_now()
        lines.append("BEGIN:VEVENT")
        lines.append(f"UID:{event['id']}@finest")
        lines.append(f"DTSTAMP:{stamp.strftime('%Y%m%dT%H%M%SZ')}")
        if all_day:
            lines.append(f"DTSTART;VALUE=DATE:{_format_ical_datetime(start, True)}")
            lines.append(f"DTEND;VALUE=DATE:{_format_ical_datetime(end, True)}")
        else:
            lines.append(f"DTSTART:{_format_ical_datetime(start, False)}")
            lines.append(f"DTEND:{_format_ical_datetime(end, False)}")
        lines.append(f"SUMMARY:{_ical_escape(event.get('title', ''))}")
        if event.get("location"):
            lines.append(f"LOCATION:{_ical_escape(event['location'])}")
        if event.get("notes"):
            lines.append(f"DESCRIPTION:{_ical_escape(event['notes'])}")
        rrule = repeat_to_rrule(event)
        if rrule:
            lines.append(f"RRULE:{rrule}")
            exdates = [parse_wall_clock(x) for x in event.get("exdates") or []]
            values = [_format_ical_datetime(x, all_day) for x in exdates if x is not None]
            if values:
                prefix = "EXDATE;VALUE=DATE" if all_day else "EXDATE"
                lines.append(f"{prefix}:{','.join(values)}")
        if event.get("attendees"):
            lines.append(f"X-FINEST-ATTENDEES:{','.join(event['attendees'])}")
        if event.get("created_by"):
            lines.append(f"X-FINEST-CREATED-BY:{event['created_by']}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(_ical_fold(line) for line in lines) + "\r\n"


# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------


class _CalendarState:
    def __init__(self, hass) -> None:
        self.store = Store(
            hass, STORAGE_VERSION, STORAGE_KEY_FAMILY_CALENDAR, private=True
        )
        self.lock = asyncio.Lock()
        self.events: dict[str, dict] = {}
        self.tombstones: dict[str, str] = {}
        #: Newest change stamp handed out. Stamps only move forward, even if
        #: the clock steps back (a Pi without an RTC syncing NTP after boot),
        #: so a phone's ``changed_since`` cursor can never skip a change.
        self.last_stamp: datetime | None = None
        #: Stamp of the newest deletion dropped for room; None when none was.
        self.tombstone_floor: datetime | None = None
        self.loaded = False


def _state(hass) -> _CalendarState:
    root = hass.data.setdefault(DOMAIN, {})
    state = root.get(_STATE_KEY)
    if state is None:
        state = _CalendarState(hass)
        root[_STATE_KEY] = state
    return state


async def _async_loaded(hass) -> _CalendarState:
    state = _state(hass)
    if state.loaded:
        return state
    async with state.lock:
        if state.loaded:
            return state
        data = await state.store.async_load()
        if isinstance(data, dict):
            raw_events = data.get("events")
            if isinstance(raw_events, dict):
                state.events = {
                    str(k): v
                    for k, v in raw_events.items()
                    if isinstance(v, dict) and _event_bounds(v) is not None
                }
            raw_tombs = data.get("tombstones")
            if isinstance(raw_tombs, dict):
                state.tombstones = {
                    str(k): str(v) for k, v in raw_tombs.items() if parse_utc(v)
                }
            state.tombstone_floor = parse_utc(data.get("tombstone_floor"))
        stamps = [parse_utc(e.get("updated_at")) for e in state.events.values()]
        stamps += [parse_utc(v) for v in state.tombstones.values()]
        stamps = [x for x in stamps if x is not None]
        state.last_stamp = max(stamps) if stamps else None
        state.loaded = True
    return state


def _stamp(state: _CalendarState) -> datetime:
    """A change stamp: now, or just after the last one if the clock is
    behind it."""
    now = utc_now()
    if state.last_stamp is not None and now <= state.last_stamp:
        now = state.last_stamp + timedelta(microseconds=1)
    state.last_stamp = now
    return now


async def async_cursor(hass) -> datetime:
    """The ``server_time`` a phone keeps as its next ``changed_since``:
    never behind a stamp already handed out. Take it *before* reading, so
    anything saved meanwhile is newer than it."""
    state = await _async_loaded(hass)
    now = utc_now()
    if state.last_stamp is not None and state.last_stamp > now:
        return state.last_stamp
    return now


def _prune_tombstones(state: _CalendarState, now: datetime) -> None:
    horizon = now - TOMBSTONE_HORIZON
    state.tombstones = {
        k: v
        for k, v in state.tombstones.items()
        if (parse_utc(v) or now) >= horizon
    }
    if state.tombstone_floor is not None and state.tombstone_floor < horizon:
        state.tombstone_floor = None
    extra = len(state.tombstones) - MAX_TOMBSTONES
    if extra > 0:
        oldest = sorted(
            state.tombstones.items(), key=lambda item: (parse_utc(item[1]) or now, item[0])
        )[:extra]
        for key, _stamp_text in oldest:
            state.tombstones.pop(key, None)
        dropped = parse_utc(oldest[-1][1]) or now
        if state.tombstone_floor is None or dropped > state.tombstone_floor:
            state.tombstone_floor = dropped


async def _async_persist(state: _CalendarState, now: datetime) -> None:
    _prune_tombstones(state, now)
    payload: dict[str, Any] = {"events": state.events, "tombstones": state.tombstones}
    if state.tombstone_floor is not None:
        payload["tombstone_floor"] = state.tombstone_floor.isoformat()
    await state.store.async_save(payload)


def _announce(hass, payloads: list[dict]) -> None:
    for payload in payloads:
        hass.bus.async_fire(EVENT_FAMILY_CALENDAR_UPDATED, payload)
    async_dispatcher_send(hass, SIGNAL_FAMILY_CALENDAR_UPDATED)
    from . import family_calendar_push as fpush  # noqa: PLC0415

    fpush.async_schedule_change_push(hass)


async def async_list_events(hass) -> list[dict]:
    state = await _async_loaded(hass)
    return [dict(e) for e in state.events.values()]


async def async_get_event(hass, event_id: str) -> dict | None:
    state = await _async_loaded(hass)
    event = state.events.get(event_id)
    return dict(event) if event is not None else None


async def async_changes_since(
    hass, since: datetime, now: datetime | None = None
) -> tuple[list[dict], list[str], bool]:
    """``(events, deleted_ids, full_resync)`` for a phone syncing from
    ``since``. Past the tombstone horizon the deletions are no longer known,
    so the answer is everything with ``full_resync``."""
    state = await _async_loaded(hass)
    now = now or utc_now()
    ceiling = max(now, state.last_stamp) if state.last_stamp else now
    # Older than the tombstone horizon, deletions are no longer known; newer
    # than anything this home ever handed out, the cursor is not ours (a
    # restored backup, a reset clock). Either way: everything.
    if (
        since < now - TOMBSTONE_HORIZON
        or since > ceiling
        # Deletions up to the floor were dropped for room (MAX_TOMBSTONES).
        or (state.tombstone_floor is not None and since <= state.tombstone_floor)
    ):
        return [dict(e) for e in state.events.values()], [], True
    events = [
        dict(e)
        for e in state.events.values()
        if (parse_utc(e.get("updated_at")) or now) > since
    ]
    deleted = sorted(
        k for k, v in state.tombstones.items() if (parse_utc(v) or now) > since
    )
    return events, deleted, False


async def async_save_event(
    hass, raw: Any, *, creator: str | None, alert_editor: str | None = None
) -> dict:
    """Create or replace one event. ``ValueError`` carries a user-facing
    message (validation, or the household is at :data:`MAX_EVENTS`).
    ``alert_editor``: see :func:`_merged_alerts`."""
    state = await _async_loaded(hass)
    async with state.lock:
        now = _stamp(state)
        raw_id = raw.get("id") if isinstance(raw, dict) else None
        existing = state.events.get(str(raw_id)) if raw_id else None
        event = normalize_event(
            raw, existing=existing, creator=creator, now=now, alert_editor=alert_editor
        )
        if existing is None and len(state.events) >= MAX_EVENTS:
            raise ValueError(
                "The family calendar is full. Delete some old events and try again."
            )
        state.events[event["id"]] = event
        state.tombstones.pop(event["id"], None)
        await _async_persist(state, now)
    _announce(hass, [{"action": "saved", "event": dict(event)}])
    return dict(event)


async def async_delete_event(hass, event_id: str) -> bool:
    """Delete one event; False when there is no such event."""
    state = await _async_loaded(hass)
    async with state.lock:
        if event_id not in state.events:
            return False
        now = _stamp(state)
        del state.events[event_id]
        state.tombstones[event_id] = now.isoformat()
        await _async_persist(state, now)
    _announce(hass, [{"action": "deleted", "id": event_id}])
    return True


async def async_set_alert(
    hass, event_id: str, target: str, minutes: int | None
) -> dict | None:
    """Set one alert on an event: everyone's (``target`` is
    :data:`ALERT_TARGET_EVERYONE`) or one person's (a ``person.*``).
    ``minutes`` None clears it, so that person falls back to everyone's
    alert. Who may set which is the caller's check
    (``ws_calendar_set_alert``). None when there is no such event."""
    target = _text(target).lower()
    if target != ALERT_TARGET_EVERYONE and not _PERSON_RE.match(target):
        raise ValueError("Choose whose alert to change.")
    if minutes is not None:
        _alert_value(minutes)
    state = await _async_loaded(hass)
    async with state.lock:
        existing = state.events.get(event_id)
        if existing is None:
            return None
        now = _stamp(state)
        raw = dict(existing)
        if target == ALERT_TARGET_EVERYONE:
            raw["alert_minutes"] = minutes
        else:
            persons = dict(_stored_alerts(existing)[1])
            if minutes is None:
                persons.pop(target, None)
            else:
                persons[target] = minutes
            raw["person_alerts"] = persons
        event = normalize_event(
            raw, existing=existing, now=now, alert_editor=ALERT_EDITOR_ALL
        )
        state.events[event_id] = event
        await _async_persist(state, now)
    _announce(hass, [{"action": "saved", "event": dict(event)}])
    return dict(event)


def _require_repeating_occurrence(event: dict, occurrence_start: datetime) -> None:
    if (event.get("repeat") or REPEAT_NONE) == REPEAT_NONE:
        raise ValueError("This event does not repeat.")
    if not is_occurrence_start(event, occurrence_start):
        raise ValueError("The event does not happen at that time.")


async def async_exclude_occurrence(
    hass, event_id: str, occurrence_start: datetime
) -> dict | None:
    """Skip one occurrence of a repeating event ("Delete this event only").
    None when there is no such event; ValueError when it does not repeat or
    has no occurrence then."""
    state = await _async_loaded(hass)
    async with state.lock:
        existing = state.events.get(event_id)
        if existing is None:
            return None
        _require_repeating_occurrence(existing, occurrence_start)
        now = _stamp(state)
        raw = dict(existing)
        raw["exdates"] = list(existing.get("exdates") or []) + [
            format_wall_clock(occurrence_start)
        ]
        event = normalize_event(raw, existing=existing, now=now)
        state.events[event_id] = event
        await _async_persist(state, now)
    _announce(hass, [{"action": "saved", "event": dict(event)}])
    return dict(event)


async def async_split_series(
    hass,
    event_id: str,
    occurrence_start: datetime,
    raw_new: Any,
    *,
    creator: str | None,
    alert_editor: str | None = None,
) -> tuple[dict | None, dict] | None:
    """"This and future events": end the old series before
    ``occurrence_start`` and save ``raw_new`` as a new series. When the split
    is at the first occurrence the old series is deleted. None when there is
    no such event. The new series starts from the old one's alerts."""
    state = await _async_loaded(hass)
    async with state.lock:
        existing = state.events.get(event_id)
        if existing is None:
            return None
        _require_repeating_occurrence(existing, occurrence_start)
        now = _stamp(state)
        new_raw = dict(raw_new) if isinstance(raw_new, dict) else raw_new
        if isinstance(new_raw, dict) and str(new_raw.get("id") or "") in ("", event_id):
            new_raw["id"] = uuid.uuid4().hex
        if isinstance(new_raw, dict) and new_raw.get("exdates") in (None, ""):
            new_raw["exdates"] = _exdates_after(existing, occurrence_start, new_raw)
        if isinstance(new_raw, dict) and new_raw.get("id") in state.events:
            raise ValueError("The event id is already in use.")
        new_event = normalize_event(
            new_raw,
            existing=None,
            creator=creator,
            now=now,
            alert_editor=alert_editor,
            alert_base=existing,
        )
        if len(state.events) >= MAX_EVENTS:
            raise ValueError(
                "The family calendar is full. Delete some old events and try again."
            )

        old_start = parse_wall_clock(existing["start"])
        payloads: list[dict] = []
        old_event: dict | None
        if old_start is not None and occurrence_start <= old_start:
            del state.events[event_id]
            state.tombstones[event_id] = now.isoformat()
            old_event = None
            payloads.append({"action": "deleted", "id": event_id})
        else:
            old_event = normalize_event(
                _ended_before(existing, occurrence_start), existing=existing, now=now
            )
            state.events[event_id] = old_event
            payloads.append({"action": "saved", "event": dict(old_event)})

        state.events[new_event["id"]] = new_event
        state.tombstones.pop(new_event["id"], None)
        payloads.append({"action": "saved", "event": dict(new_event)})
        await _async_persist(state, now)
    _announce(hass, payloads)
    return (dict(old_event) if old_event else None), dict(new_event)


async def async_end_series(hass, event_id: str, occurrence_start: datetime) -> bool:
    """"Delete this and future events": the series stops before
    ``occurrence_start`` (deleted outright when that is its first
    occurrence). False when there is no such event."""
    state = await _async_loaded(hass)
    async with state.lock:
        existing = state.events.get(event_id)
        if existing is None:
            return False
        _require_repeating_occurrence(existing, occurrence_start)
        now = _stamp(state)
        old_start = parse_wall_clock(existing["start"])
        if old_start is not None and occurrence_start <= old_start:
            del state.events[event_id]
            state.tombstones[event_id] = now.isoformat()
            payload: dict = {"action": "deleted", "id": event_id}
        else:
            event = normalize_event(
                _ended_before(existing, occurrence_start), existing=existing, now=now
            )
            state.events[event_id] = event
            payload = {"action": "saved", "event": dict(event)}
        await _async_persist(state, now)
    _announce(hass, [payload])
    return True


def _exdates_after(existing: dict, occurrence_start: datetime, new_raw: dict) -> list[str]:
    """The old series' skipped dates from the split on, moved by however far
    the new series starts from the split point. Without this, renaming a
    series from Home Assistant (whose editor only offers "this event" and
    "this and future") would bring every cancellation back."""
    new_start = parse_wall_clock(new_raw.get("start"))
    if new_start is None:
        return []
    delta = new_start - occurrence_start
    out: list[str] = []
    for value in existing.get("exdates") or []:
        parsed = parse_wall_clock(value)
        if parsed is not None and parsed >= occurrence_start:
            out.append(format_wall_clock(parsed + delta))
    return out


def _ended_before(existing: dict, occurrence_start: datetime) -> dict:
    """``existing`` with its repeat ending before ``occurrence_start`` and
    the skipped dates past it dropped."""
    raw = dict(existing)
    current = parse_wall_clock(existing.get("until")) if existing.get("until") else None
    raw["until"] = format_wall_clock(
        occurrence_start if current is None else min(current, occurrence_start)
    )
    raw["exdates"] = [
        x
        for x in existing.get("exdates") or []
        if (parse_wall_clock(x) or occurrence_start) < occurrence_start
    ]
    return raw


async def async_replace_occurrence(
    hass,
    event_id: str,
    occurrence_start: datetime,
    raw_single: Any,
    *,
    creator: str | None,
    alert_editor: str | None = None,
) -> tuple[dict, dict] | None:
    """"This event only": skip one occurrence and save its edited copy as a
    one-off, in one step. The copy is validated before anything is written,
    so a refused edit never loses the occurrence. None when there is no such
    event. The copy starts from the series' alerts."""
    state = await _async_loaded(hass)
    async with state.lock:
        existing = state.events.get(event_id)
        if existing is None:
            return None
        _require_repeating_occurrence(existing, occurrence_start)
        single_raw = dict(raw_single) if isinstance(raw_single, dict) else raw_single
        if isinstance(single_raw, dict):
            if str(single_raw.get("id") or "") in ("", event_id):
                single_raw["id"] = uuid.uuid4().hex
            if single_raw["id"] in state.events:
                raise ValueError("The event id is already in use.")
            single_raw["repeat"] = REPEAT_NONE
        now = _stamp(state)
        single = normalize_event(
            single_raw,
            existing=None,
            creator=creator,
            now=now,
            alert_editor=alert_editor,
            alert_base=existing,
        )
        if len(state.events) >= MAX_EVENTS:
            raise ValueError(
                "The family calendar is full. Delete some old events and try again."
            )
        raw = dict(existing)
        raw["exdates"] = list(existing.get("exdates") or []) + [
            format_wall_clock(occurrence_start)
        ]
        series = normalize_event(raw, existing=existing, now=now)
        state.events[event_id] = series
        state.events[single["id"]] = single
        state.tombstones.pop(single["id"], None)
        await _async_persist(state, now)
    _announce(
        hass,
        [
            {"action": "saved", "event": dict(series)},
            {"action": "saved", "event": dict(single)},
        ],
    )
    return dict(series), dict(single)
