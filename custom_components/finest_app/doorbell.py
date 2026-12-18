"""Doorbell ring policy: what a ring means, before anything is done about it.

Four questions, none of which a Home Assistant condition answers well:

1. **Was that actually a ring?** An ``event.*`` entity holds the timestamp of
   its last event as its state and the event type as an attribute, and its
   restore data carries the type and attributes but *not* the timestamp. So
   whenever the doorbell power-cycles — or Home Assistant restarts, or the
   Protect integration reloads — the entity reappears with ``event_type: ring``
   still attached. A condition on that attribute is true, and a naive trigger
   fires. Telling a replay from a ring needs the timestamp, and needs memory of
   the last one acted on, which is why it lives here.
2. **Is this inside the auto-unlock window?** Days and a time range, with the
   range allowed to cross midnight.
3. **Has the allowance been spent?** Keyed by local date, so it resets without a
   midnight trigger and cannot drift when Home Assistant is down at midnight.
4. **Did someone pre-arm it?** "Let the next visitor in", set ahead of time,
   with an expiry — an arm left on overnight must not admit whoever rings the
   next morning.

Deliberately free of Home Assistant: it takes states, a clock and settings, and
returns a decision. :mod:`.system_automations` wires it to a real doorbell.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from typing import Any

from .appliance_cycle import (
    normalize_language,
    normalize_message_templates,
    normalize_slug,
)

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"

# --- Ring classification -----------------------------------------------------

#: The event type a doorbell press produces. Home Assistant's own
#: ``DoorbellEventType.RING``; matched case-insensitively because integrations
#: are not consistent about it.
RING_EVENT_TYPE = "ring"

#: States an event entity shows when it has no event to report. A transition
#: *to* one of these is never a ring; a transition *from* one can be.
_NON_EVENT_STATES = frozenset({"", "unknown", "unavailable", "none"})


def is_ring(
    *,
    new_state: Any,
    event_type: Any,
    last_handled_timestamp: Any = None,
) -> bool:
    """Whether this state change is a doorbell press worth acting on.

    Note what is *not* checked: the previous state. A restart leaves the entity
    at ``unknown``, so the first genuine ring afterwards is an
    ``unknown -> timestamp`` transition — guarding on the old state would throw
    that ring away. Guarding on the new state is enough, because the state a
    power-cycle restores *to* is ``unknown``: the timestamp is not part of the
    restore data.
    """
    if str(event_type or "").strip().lower() != RING_EVENT_TYPE:
        return False

    timestamp = str(new_state or "").strip()
    if timestamp.lower() in _NON_EVENT_STATES:
        return False

    # Belt and braces for a reload that replays the same event: the timestamp is
    # the event's identity, so one already acted on is not a new ring.
    if timestamp == str(last_handled_timestamp or "").strip():
        return False
    return True


# --- Outcomes ----------------------------------------------------------------

#: Not a ring at all. Nothing happens and nothing is recorded.
OUTCOME_IGNORED = "ignored"
#: Inside the window with allowance left: unlock without asking anyone.
OUTCOME_AUTO = "auto"
#: Someone armed "let the next visitor in" beforehand.
OUTCOME_PRE_ARMED = "pre_armed"
#: Outside the window: tell the household and wait for one of them to say yes.
OUTCOME_ASK = "ask"
#: Nothing is sent. No decision produces this any more — a ring always asks
#: somebody — but rings recorded under it are still in histories, and reading
#: one back has to mean what it meant when it was written.
OUTCOME_SILENT = "silent"

#: Outcomes that unlock the door without waiting for anyone.
UNLOCKING_OUTCOMES = frozenset({OUTCOME_AUTO, OUTCOME_PRE_ARMED})


# --- Settings ----------------------------------------------------------------


def _parse_time(raw: Any, fallback: time) -> time:
    text = str(raw or "").strip()
    if not text:
        return fallback
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.strptime(text, fmt).time()
        except ValueError:
            continue
    return fallback


@dataclass(frozen=True)
class DoorbellSettings:
    """Everything a household or installer can decide about one doorbell."""

    #: The master switch. Off means the schedule below is inert, whatever it
    #: says — a door that opens itself is opt-in, and "every day unticked" was
    #: too quiet a way to say no.
    auto_unlock_enabled: bool = False
    #: Weekdays auto-unlock may happen on, Monday = 0. Empty means never.
    auto_unlock_days: tuple[int, ...] = ()
    #: A quarter of an hour in the morning: narrow enough that the default is
    #: not a door standing open, wide enough to be a real answer to "when do you
    #: expect the delivery".
    auto_unlock_start: time = time(9, 0, 0)
    auto_unlock_end: time = time(9, 15, 0)
    #: Auto-unlocks permitted per local day. 0 disables auto-unlock entirely
    #: while leaving the schedule intact, which is a reasonable "pause" state.
    daily_allowance: int = 1
    #: How long a ring waits for someone to say yes before giving up.
    confirm_window_seconds: int = 60
    #: An arm that is never used expires rather than admitting tomorrow's caller.
    pre_arm_ttl_seconds: int = 3600
    #: Long enough for a camera to answer, short enough not to delay the push.
    snapshot_timeout_seconds: int = 5
    #: Proof the unlock worked. Nothing is recorded if the door never opened.
    door_open_timeout_seconds: int = 5
    #: Whether a door that opened *on its own* says so. A ring that waits for
    #: an answer always notifies — asking nobody is a doorbell that does
    #: nothing, and a person who does not want to hear it mutes it for
    #: themselves. What is genuinely optional is being told after the fact.
    notify_on_auto_unlock: bool = True

    def validated(self) -> DoorbellSettings:
        days = tuple(
            sorted({int(day) for day in self.auto_unlock_days if 0 <= int(day) <= 6})
        )
        return replace(
            self,
            auto_unlock_days=days,
            auto_unlock_enabled=bool(self.auto_unlock_enabled),
            daily_allowance=max(0, int(self.daily_allowance)),
            confirm_window_seconds=max(5, min(600, int(self.confirm_window_seconds))),
            pre_arm_ttl_seconds=max(60, min(24 * 3600, int(self.pre_arm_ttl_seconds))),
            snapshot_timeout_seconds=max(1, min(30, int(self.snapshot_timeout_seconds))),
            door_open_timeout_seconds=max(
                0, min(120, int(self.door_open_timeout_seconds))
            ),
            notify_on_auto_unlock=bool(self.notify_on_auto_unlock),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "auto_unlock_enabled": self.auto_unlock_enabled,
            "auto_unlock_days": list(self.auto_unlock_days),
            "auto_unlock_start": self.auto_unlock_start.strftime("%H:%M:%S"),
            "auto_unlock_end": self.auto_unlock_end.strftime("%H:%M:%S"),
            "daily_allowance": self.daily_allowance,
            "confirm_window_seconds": self.confirm_window_seconds,
            "pre_arm_ttl_seconds": self.pre_arm_ttl_seconds,
            "snapshot_timeout_seconds": self.snapshot_timeout_seconds,
            "door_open_timeout_seconds": self.door_open_timeout_seconds,
            "notify_on_auto_unlock": self.notify_on_auto_unlock,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> DoorbellSettings:
        base = cls()
        if not isinstance(raw, dict):
            return base

        days: tuple[int, ...] = base.auto_unlock_days
        raw_days = raw.get("auto_unlock_days")
        if isinstance(raw_days, (list, tuple)):
            parsed: list[int] = []
            for day in raw_days:
                try:
                    parsed.append(int(day))
                except (TypeError, ValueError):
                    continue
            days = tuple(parsed)

        def _int(key: str, fallback: int) -> int:
            try:
                return int(raw[key])
            except (KeyError, TypeError, ValueError):
                return fallback

        return replace(
            base,
            auto_unlock_enabled=bool(raw.get("auto_unlock_enabled", False)),
            auto_unlock_days=days,
            auto_unlock_start=_parse_time(
                raw.get("auto_unlock_start"), base.auto_unlock_start
            ),
            auto_unlock_end=_parse_time(
                raw.get("auto_unlock_end"), base.auto_unlock_end
            ),
            daily_allowance=_int("daily_allowance", base.daily_allowance),
            confirm_window_seconds=_int(
                "confirm_window_seconds", base.confirm_window_seconds
            ),
            pre_arm_ttl_seconds=_int("pre_arm_ttl_seconds", base.pre_arm_ttl_seconds),
            snapshot_timeout_seconds=_int(
                "snapshot_timeout_seconds", base.snapshot_timeout_seconds
            ),
            door_open_timeout_seconds=_int(
                "door_open_timeout_seconds", base.door_open_timeout_seconds
            ),
            notify_on_auto_unlock=bool(
                raw.get("notify_on_auto_unlock", base.notify_on_auto_unlock)
            ),
        ).validated()

    def window_contains(self, moment: time) -> bool:
        """Whether [moment] falls in the auto-unlock time range.

        A range whose end is before its start crosses midnight — 22:00 to 06:00
        is one window, not an empty one.
        """
        start, end = self.auto_unlock_start, self.auto_unlock_end
        if start <= end:
            return start <= moment <= end
        return moment >= start or moment <= end


# --- State -------------------------------------------------------------------

#: Allowance counts older than this are dropped on write. Long enough to be
#: useful if anyone ever wants to show a history, short enough not to grow.
HISTORY_DAYS = 30


#: How many rings are kept. A doorbell rings a handful of times a day, so this
#: is a few weeks of history -- what the household's history page shows -- and
#: it is capped by count rather than by age so storage cannot grow. The
#: installer's panel shows only the newest :data:`DIAGNOSTIC_RING_COUNT`: the
#: question it answers, "what did the last ring actually do?", is asked right
#: after a ring that went wrong.
MAX_RING_HISTORY = 100
DIAGNOSTIC_RING_COUNT = 20

#: What became of the snapshot attempt for one ring.
SNAPSHOT_NOT_ATTEMPTED = "not_attempted"
SNAPSHOT_NO_CAMERA = "no_camera"
SNAPSHOT_OK = "ok"
#: A picture, but only because a frame was decoded from the live stream after
#: the camera's own snapshot API refused. Worth naming separately: the household
#: sees the same picture, while the installer sees a camera to look at.
SNAPSHOT_FROM_STREAM = "from_stream"
SNAPSHOT_TIMEOUT = "timeout"
SNAPSHOT_FAILED = "failed"


@dataclass(frozen=True)
class RingRecord:
    """One ring, and what each surface managed to do about it.

    This exists because every interesting doorbell failure is silent. A ring
    that was never classified, a classification that never notified, and a
    notification that reached no device all look identical from the outside --
    a doorbell nobody answered. Recording the three separately is what tells
    them apart.
    """

    #: Local ISO timestamp of when the ring was handled.
    at: str = ""
    #: ``event_entity``, ``webhook``, or ``test`` for a ring the panel staged.
    source: str = ""
    #: The raw entity state seen, kept verbatim: for an event entity this is
    #: the event's own timestamp, and it is the thing that proves a replay.
    state: str = ""
    #: The ``event_type`` attribute seen, verbatim. A doorbell that reports
    #: something other than ``ring`` shows up here and nowhere else.
    event_type: str = ""
    outcome: str = ""
    reason: str = ""
    unlocked: bool = False
    snapshot: str = SNAPSHOT_NOT_ATTEMPTED
    #: Whether the household notification was sent. A bool rather than a
    #: device count on purpose: it goes through the service that knows about
    #: per-person mutes, which does not report back how many phones it reached.
    #: How many phones *could* be reached is a property of the home, not of one
    #: ring, and is reported separately.
    notified: bool = False
    #: The id issued for this ring (``DoorbellState.last_ring_id`` at the time),
    #: so an unlock arriving after the window lapsed can find its own ring.
    ring_id: str = ""
    #: Who opened the door, by display name. Empty for an automatic unlock,
    #: and for anything recorded before this field existed.
    opened_by: str = ""
    #: When the door was opened, local ISO. For a ring answered a minute late
    #: this is not :attr:`at`, and the history says both.
    opened_at: str = ""
    #: Whether this ring's still was kept on disk (``ring_snapshots``). It is
    #: pruned after ``ring_snapshots.RETENTION_DAYS``; the history checks age.
    has_picture: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "at": self.at,
            "source": self.source,
            "state": self.state,
            "event_type": self.event_type,
            "outcome": self.outcome,
            "reason": self.reason,
            "unlocked": self.unlocked,
            "snapshot": self.snapshot,
            "notified": self.notified,
            "ring_id": self.ring_id,
            "opened_by": self.opened_by,
            "opened_at": self.opened_at,
            "has_picture": self.has_picture,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> RingRecord | None:
        if not isinstance(raw, dict):
            return None

        return cls(
            at=str(raw.get("at") or ""),
            source=str(raw.get("source") or ""),
            state=str(raw.get("state") or ""),
            event_type=str(raw.get("event_type") or ""),
            outcome=str(raw.get("outcome") or ""),
            reason=str(raw.get("reason") or ""),
            unlocked=bool(raw.get("unlocked")),
            snapshot=str(raw.get("snapshot") or SNAPSHOT_NOT_ATTEMPTED),
            notified=bool(raw.get("notified")),
            ring_id=str(raw.get("ring_id") or ""),
            opened_by=str(raw.get("opened_by") or ""),
            opened_at=str(raw.get("opened_at") or ""),
            has_picture=bool(raw.get("has_picture")),
        )


@dataclass
class DoorbellState:
    """What this doorbell remembers between rings."""

    #: Identity of the last ring acted on, so a replay is not a second ring.
    last_handled_timestamp: str = ""
    #: Opaque id of the most recent ring, quoted back by anything asking to
    #: unlock. A phone holds notifications from every home it belongs to, and a
    #: slug comes from the doorbell's *name* — "front door" in two homes is the
    #: same slug in both. Without something only this appliance issued, a
    #: notification from one home, answered while another is open, addresses a
    #: real doorbell on the wrong home. The next ring replaces it, which is what
    #: bounds how long one stays good for.
    last_ring_id: str = ""
    #: ``{local ISO date: unlocks}``. Keyed by date rather than reset by a
    #: midnight timer, so it cannot drift and survives a restart for free.
    unlocks_by_date: dict[str, int] = field(default_factory=dict)
    #: When the standing "let the next visitor in" arm lapses.
    pre_armed_until: datetime | None = None
    #: Armed with no deadline: the arm lasts until a caller is let in or
    #: someone turns it off. Its own flag rather than a far-off date, so that
    #: everything showing an arm can say "until someone rings" instead of
    #: printing a time nobody chose.
    pre_armed_until_used: bool = False
    #: The Home Assistant user who armed it, or "" when nobody did (the
    #: schedule, an arm from before this was recorded). A ring honours the arm
    #: only while that person may still open this door (SEC-61).
    pre_armed_by_user_id: str = ""
    #: Newest first, capped at :data:`MAX_RING_HISTORY`. Newest first because
    #: every reader wants the last ring and none of them page backwards.
    recent_rings: list[RingRecord] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "last_handled_timestamp": self.last_handled_timestamp,
            "last_ring_id": self.last_ring_id,
            "unlocks_by_date": dict(self.unlocks_by_date),
            "pre_armed_until": (
                self.pre_armed_until.isoformat() if self.pre_armed_until else None
            ),
            "pre_armed_until_used": self.pre_armed_until_used,
            "pre_armed_by_user_id": self.pre_armed_by_user_id,
            "recent_rings": [record.as_dict() for record in self.recent_rings],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> DoorbellState:
        data = raw if isinstance(raw, dict) else {}
        counts: dict[str, int] = {}
        for key, value in (data.get("unlocks_by_date") or {}).items():
            try:
                counts[str(key)] = max(0, int(value))
            except (TypeError, ValueError):
                continue

        armed: datetime | None = None
        raw_armed = data.get("pre_armed_until")
        if raw_armed:
            try:
                armed = datetime.fromisoformat(str(raw_armed))
            except (TypeError, ValueError):
                armed = None

        rings = [
            record
            for record in (
                RingRecord.from_dict(item)
                for item in (data.get("recent_rings") or [])
            )
            if record is not None
        ]

        return cls(
            last_handled_timestamp=str(data.get("last_handled_timestamp") or ""),
            last_ring_id=str(data.get("last_ring_id") or ""),
            unlocks_by_date=counts,
            pre_armed_until=armed,
            pre_armed_until_used=bool(data.get("pre_armed_until_used")),
            pre_armed_by_user_id=str(data.get("pre_armed_by_user_id") or ""),
            recent_rings=rings[:MAX_RING_HISTORY],
        )

    def prune(self, today: date) -> None:
        cutoff = today - timedelta(days=HISTORY_DAYS)
        for key in [key for key in self.unlocks_by_date if _as_date(key) < cutoff]:
            del self.unlocks_by_date[key]
        del self.recent_rings[MAX_RING_HISTORY:]

    def record_ring(self, record: RingRecord) -> None:
        """Remember one ring, dropping the oldest once the cap is reached."""
        self.recent_rings.insert(0, record)
        del self.recent_rings[MAX_RING_HISTORY:]


def _as_date(key: str) -> date:
    try:
        return date.fromisoformat(key)
    except (TypeError, ValueError):
        # Unparseable keys sort oldest so pruning removes them.
        return date.min


# --- The policy --------------------------------------------------------------


@dataclass(frozen=True)
class RingDecision:
    outcome: str
    reason: str = ""

    @property
    def unlocks_immediately(self) -> bool:
        return self.outcome in UNLOCKING_OUTCOMES


class DoorbellPolicy:
    """Decides what to do about a ring. Holds no Home Assistant objects."""

    def __init__(self, settings: DoorbellSettings, state: DoorbellState) -> None:
        self.settings = settings.validated()
        self.state = state

    # -- Queries ------------------------------------------------------------

    def unlocks_today(self, now: datetime) -> int:
        return self.state.unlocks_by_date.get(now.date().isoformat(), 0)

    def allowance_remaining(self, now: datetime) -> int:
        return max(0, self.settings.daily_allowance - self.unlocks_today(now))

    def is_pre_armed(self, now: datetime) -> bool:
        if self.state.pre_armed_until_used:
            return True
        armed = self.state.pre_armed_until
        return armed is not None and armed > now

    def in_auto_window(self, now: datetime) -> bool:
        # The master switch first: a schedule left behind by someone who has
        # since turned the whole thing off must not open anything.
        if not self.settings.auto_unlock_enabled:
            return False
        moment = now.time()
        if not self.settings.window_contains(moment):
            return False
        day = now.weekday()
        start, end = self.settings.auto_unlock_start, self.settings.auto_unlock_end
        if start > end and moment <= end:
            # Past midnight the window is still the evening before's: "Friday,
            # 22:00 to 02:00" opened on the night from Thursday (INTF-11).
            day = (day - 1) % 7
        return day in self.settings.auto_unlock_days

    # -- The decision -------------------------------------------------------

    def decide(
        self,
        *,
        now: datetime,
        new_state: Any,
        event_type: Any,
    ) -> RingDecision:
        """Classify a ring and choose what happens next.

        ``now`` must be local time — the schedule, the weekday and the allowance
        are all things a household reasons about in their own clock.
        """
        if not is_ring(
            new_state=new_state,
            event_type=event_type,
            last_handled_timestamp=self.state.last_handled_timestamp,
        ):
            return RingDecision(OUTCOME_IGNORED, "not a new ring")

        # Claim the timestamp whatever happens next: a ring that was seen and
        # deliberately ignored is still a ring that has been seen.
        self.state.last_handled_timestamp = str(new_state).strip()

        if self.is_pre_armed(now):
            # Checked before the schedule so that arming deliberately overrides
            # a spent allowance -- that is the whole point of arming.
            return RingDecision(OUTCOME_PRE_ARMED, "armed for the next visitor")

        if self.in_auto_window(now):
            if self.allowance_remaining(now) > 0:
                return RingDecision(OUTCOME_AUTO, "inside the auto-unlock window")
            return RingDecision(OUTCOME_ASK, "allowance spent for today")

        # Always asked, never silenced here. A ring that reaches nobody is a
        # doorbell that does nothing, and "do not tell me" is already answered
        # per person by muting rather than for the whole household by a switch.
        return RingDecision(OUTCOME_ASK, "outside the auto-unlock window")

    # -- Recording ----------------------------------------------------------

    def record_unlock(self, now: datetime, *, spend_allowance: bool) -> None:
        """Note that the door actually opened.

        ``spend_allowance`` is false for an unlock someone asked for by hand:
        confirming a caller yourself is not the same as the house letting one in
        unattended, and should not use up the day's automatic allowance.
        """
        self.disarm()
        if not spend_allowance:
            return
        key = now.date().isoformat()
        self.state.unlocks_by_date[key] = self.state.unlocks_by_date.get(key, 0) + 1
        self.state.prune(now.date())

    def give_back_unlock(self, when: datetime) -> None:
        """Nobody walked through the door opened at ``when``: not counted."""
        key = when.date().isoformat()
        left = self.state.unlocks_by_date.get(key, 0) - 1
        if left > 0:
            self.state.unlocks_by_date[key] = left
        else:
            self.state.unlocks_by_date.pop(key, None)

    #: Bounds on an arm somebody chose by hand. A minute is the shortest that
    #: is any use to a person walking to the door; a day is where "let the next
    #: visitor in" stops meaning that at all.
    ARM_MIN_SECONDS = 60
    ARM_MAX_SECONDS = 24 * 3600

    def arm(
        self,
        now: datetime,
        seconds: int | None = None,
        *,
        until_used: bool = False,
        armed_by_user_id: str = "",
    ) -> datetime | None:
        """Arm "let the next visitor in", returning when it lapses.

        ``armed_by_user_id`` is who asked. The door opens for a stranger on
        that person's say-so, so the say-so ends when their access to the door
        does (``doorbell_runtime`` asks at the ring).

        ``seconds`` is what somebody asked for; the configured TTL is the
        default for anything that cannot ask — the switch entity, an
        automation. Clamped either way, because this decides how long a front
        door will open for a stranger.

        ``until_used`` has no deadline and returns None: the next caller is let
        in whenever they come. Only a person can ask for it, by choosing it in
        the app — nothing that arms without asking reaches this.
        """
        self.state.pre_armed_by_user_id = str(armed_by_user_id or "")
        if until_used:
            self.state.pre_armed_until = None
            self.state.pre_armed_until_used = True
            return None
        self.state.pre_armed_until_used = False
        ttl = self.settings.pre_arm_ttl_seconds if seconds is None else int(seconds)
        ttl = max(self.ARM_MIN_SECONDS, min(self.ARM_MAX_SECONDS, ttl))
        until = now + timedelta(seconds=ttl)
        self.state.pre_armed_until = until
        return until

    def disarm(self) -> None:
        self.state.pre_armed_until = None
        self.state.pre_armed_until_used = False
        self.state.pre_armed_by_user_id = ""


# --- Notification copy -------------------------------------------------------

#: Resolved from ``hass.config.language`` at compile time, for the same reason
#: the appliance's is: the ring is handled on the appliance, and by then there
#: is no client in the conversation to ask what language the household reads.
MESSAGES_BY_LANGUAGE: dict[str, dict[str, str]] = {
    "en": {
        "ring": "Someone is at the door.",
        "auto_unlocked": "Someone is at the door. Opened automatically.",
        "unlocked": "Opened.",
    },
    "sr": {
        "ring": "Neko zvoni na vratima.",
        "auto_unlocked": "Neko zvoni. Automatski otvoreno.",
        "unlocked": "Otvoreno.",
    },
}

MESSAGE_KINDS = ("ring", "auto_unlocked", "unlocked")

#: A doorbell push is read from a lock screen among other pushes.
TITLE_EMOJI = "🛎️"


def messages_for(language: Any, templates: Any = None) -> dict[str, str]:
    """Doorbell copy in the household's language, installer overrides applied."""
    tag = normalize_language(language, MESSAGES_BY_LANGUAGE)
    resolved = dict(MESSAGES_BY_LANGUAGE[tag])
    overrides = normalize_message_templates(
        templates, MESSAGES_BY_LANGUAGE, MESSAGE_KINDS
    ).get(tag, {})
    for kind in MESSAGE_KINDS:
        if overrides.get(kind):
            resolved[kind] = overrides[kind]
    return resolved


def default_title_for(name: Any) -> str:
    label = str(name or "").strip()
    return f"{TITLE_EMOJI} {label}".strip() if label else TITLE_EMOJI


# --- Instance ----------------------------------------------------------------

TRIGGER_EVENT_ENTITY = "event_entity"
TRIGGER_WEBHOOK = "webhook"
TRIGGER_SOURCES = (TRIGGER_EVENT_ENTITY, TRIGGER_WEBHOOK)


@dataclass(frozen=True)
class DoorbellInstance:
    """One doorbell a home has asked Finest to answer."""

    slug: str
    name: str
    trigger_source: str = TRIGGER_EVENT_ENTITY
    #: The Protect (or other) ``event.*`` entity, for the default source.
    event_entity_id: str = ""
    #: Per-instance webhook id, for the webhook source. Generated on save.
    webhook_id: str = ""
    #: Prefer the low-resolution channel: it is the difference between a
    #: one-second snapshot and a six-second one.
    camera_entity_id: str = ""
    #: A ``lock.*`` or ``script.*`` — see ``doorbell_runtime.UNLOCK_ALLOWED_DOMAINS``.
    unlock_entity_id: str = ""
    #: Proof the unlock worked. Optional; without it an unlock is assumed good.
    door_contact_entity_id: str = ""
    settings: DoorbellSettings = field(default_factory=DoorbellSettings)
    message_templates: dict[str, dict[str, str]] = field(default_factory=dict)
    notify_scope: str = "all_household"
    notify_target_usernames: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "name": self.name,
            "trigger_source": self.trigger_source,
            "event_entity_id": self.event_entity_id,
            "webhook_id": self.webhook_id,
            "camera_entity_id": self.camera_entity_id,
            "unlock_entity_id": self.unlock_entity_id,
            "door_contact_entity_id": self.door_contact_entity_id,
            "settings": self.settings.as_dict(),
            "message_templates": {
                language: dict(kinds)
                for language, kinds in self.message_templates.items()
            },
            "notify_scope": self.notify_scope,
            "notify_target_usernames": list(self.notify_target_usernames),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> DoorbellInstance | None:
        if not isinstance(raw, dict):
            return None
        slug = normalize_slug(raw.get("slug")) or normalize_slug(raw.get("name"))
        if not slug:
            return None

        def _entity(key: str) -> str:
            return str(raw.get(key) or "").strip().lower()

        source = str(raw.get("trigger_source") or "").strip()
        return cls(
            slug=slug,
            name=str(raw.get("name") or slug.replace("_", " ").title()).strip(),
            trigger_source=(
                source if source in TRIGGER_SOURCES else TRIGGER_EVENT_ENTITY
            ),
            event_entity_id=_entity("event_entity_id"),
            webhook_id=str(raw.get("webhook_id") or "").strip(),
            camera_entity_id=_entity("camera_entity_id"),
            unlock_entity_id=_entity("unlock_entity_id"),
            door_contact_entity_id=_entity("door_contact_entity_id"),
            settings=DoorbellSettings.from_dict(raw.get("settings")),
            message_templates=normalize_message_templates(
                raw.get("message_templates"), MESSAGES_BY_LANGUAGE, MESSAGE_KINDS
            ),
            notify_scope=(
                str(raw.get("notify_scope") or "").strip() or "all_household"
            ),
            notify_target_usernames=tuple(
                str(item).strip()
                for item in (raw.get("notify_target_usernames") or [])
                if str(item or "").strip()
            ),
        )

    def messages(self, language: Any) -> dict[str, str]:
        return messages_for(language, self.message_templates)

    @property
    def automation_id(self) -> str:
        return f"finest_system_doorbell_{self.slug}"

    @property
    def automation_entity_id(self) -> str:
        return f"automation.{self.automation_id}"

    # -- The entities that represent this doorbell in the house --------------
    #
    # Two, because they answer two different questions. "Is someone at the
    # door right now" is a state a household reads; "let the next visitor in"
    # is a thing they do, ahead of time, and a state they can leave switched
    # on. Collapsing them into one entity would make the tile mean whichever
    # of the two the reader happened to assume.

    @property
    def ringing_unique_id(self) -> str:
        return f"finest_doorbell_{self.slug}_ringing"

    @property
    def ringing_entity_id(self) -> str:
        return f"binary_sensor.{self.ringing_unique_id}"

    @property
    def pre_arm_unique_id(self) -> str:
        return f"finest_doorbell_{self.slug}_let_next_in"

    @property
    def pre_arm_entity_id(self) -> str:
        return f"switch.{self.pre_arm_unique_id}"


# --- Is this doorbell wired up at all? ---------------------------------------
#
# Everything above decides what a ring means. This decides whether a ring can
# reach us in the first place, which is a different question and the one that
# actually goes wrong during an install. A doorbell whose entity reports
# ``doorbell_press`` instead of ``ring`` behaves exactly like a doorbell nobody
# has pressed, and no amount of waiting distinguishes them.
#
# Same shape as :mod:`.lan_dns_check`: a pure judge returning a machine
# ``status`` and a human ``summary`` that names the fix, so the panel is a
# lookup table rather than a ladder of special cases.

#: Configured, reporting, and it supports ``ring``.
PROBE_OK = "ok"
#: Nothing picked yet. Not a fault -- a half-finished install.
PROBE_NOT_CONFIGURED = "not_configured"
#: An entity id is configured but no such entity exists.
PROBE_ENTITY_MISSING = "entity_missing"
#: The entity exists but its integration is not reporting it.
PROBE_ENTITY_UNAVAILABLE = "entity_unavailable"
#: The entity exists and works, but ``ring`` is not among the event types it
#: says it can produce. The most common real fault, and the quietest.
PROBE_NO_RING_EVENT = "no_ring_event"
#: Configured and capable, but it has not fired since Home Assistant started.
#: Expected on a fresh appliance; suspicious a week later.
PROBE_NEVER_FIRED = "never_fired"
#: Webhook source, and something has posted to it.
PROBE_WEBHOOK_OK = "webhook_ok"
#: Webhook source, nothing has ever posted. Says the URL is not wired up yet
#: without anyone having to press the button and guess.
PROBE_WEBHOOK_WAITING = "webhook_waiting"
#: Could not judge. Never rendered as a failure.
PROBE_UNKNOWN = "unknown"


def _event_type_list(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return ()
    return tuple(
        text for text in (str(item or "").strip() for item in raw) if text
    )


def evaluate_trigger(
    *,
    trigger_source: Any,
    event_entity_id: Any = "",
    state: Any = None,
    event_type: Any = None,
    event_types: Any = None,
    webhook_id: Any = "",
    last_webhook_at: Any = None,
) -> dict[str, Any]:
    """Judge whether a press on this doorbell can reach us.

    ``state`` is the event entity's current state, or ``None`` when there is no
    such entity — the two are different faults with different fixes, so they
    are not collapsed. Pure: the caller reads Home Assistant, this reads
    nothing.
    """
    entity_id = str(event_entity_id or "").strip()
    types = _event_type_list(event_types)
    result: dict[str, Any] = {
        "status": PROBE_UNKNOWN,
        "summary": "",
        "trigger_source": str(trigger_source or "").strip() or TRIGGER_EVENT_ENTITY,
        "event_entity_id": entity_id,
        "state": "" if state is None else str(state),
        "event_type": "" if event_type is None else str(event_type),
        "event_types": list(types),
        "webhook_id": str(webhook_id or "").strip(),
        "last_webhook_at": str(last_webhook_at or ""),
    }

    if result["trigger_source"] == TRIGGER_WEBHOOK:
        if result["last_webhook_at"]:
            result["status"] = PROBE_WEBHOOK_OK
            result["summary"] = (
                f"Last posted to at {result['last_webhook_at']}."
            )
        else:
            result["status"] = PROBE_WEBHOOK_WAITING
            result["summary"] = (
                "Nothing has posted to this webhook yet. Point the doorbell's "
                "integration at the URL below and press the button once."
            )
        return result

    if not entity_id:
        result["status"] = PROBE_NOT_CONFIGURED
        result["summary"] = "Pick the doorbell's event entity."
        return result

    if state is None:
        result["status"] = PROBE_ENTITY_MISSING
        result["summary"] = (
            f"There is no entity called {entity_id}. Check the doorbell's "
            "integration is loaded, then pick it again."
        )
        return result

    if str(state).strip().lower() == "unavailable":
        result["status"] = PROBE_ENTITY_UNAVAILABLE
        result["summary"] = (
            f"{entity_id} is unavailable, because its integration is not "
            "reporting it. The doorbell is offline, or the integration needs "
            "reloading."
        )
        return result

    # Only judgeable when the entity says what it can produce; an integration
    # that omits the attribute gets the benefit of the doubt rather than a
    # fabricated failure.
    if types and not any(
        text.strip().lower() == RING_EVENT_TYPE for text in types
    ):
        result["status"] = PROBE_NO_RING_EVENT
        result["summary"] = (
            f"{entity_id} reports {', '.join(types)}, but never "
            f"'{RING_EVENT_TYPE}', which is what Finest listens for. Pick the "
            "doorbell's press event instead, or switch to the webhook."
        )
        return result

    if str(state).strip().lower() in _NON_EVENT_STATES:
        result["status"] = PROBE_NEVER_FIRED
        result["summary"] = (
            f"{entity_id} is configured and supports '{RING_EVENT_TYPE}', but "
            "has not fired since Home Assistant last started. Press the "
            "doorbell once to confirm."
        )
        return result

    result["status"] = PROBE_OK
    result["summary"] = f"{entity_id} last fired at {str(state).strip()}."
    return result


#: Sent when the configured doorbells change, so the entity platforms can add
#: and drop entities without a restart. Same contract as the appliance one.
SIGNAL_DOORBELL_INSTANCES_UPDATED = f"{DOMAIN}_doorbell_instances_updated"

#: Fired when a doorbell's pre-arm changes by any route. The switch entity is
#: what the app reads, and it cannot see a state change made through the
#: WebSocket command — only its own turn_on/turn_off and the expiry timer.
#: Without this, arming for a chosen length left the toggle sitting off.
SIGNAL_DOORBELL_ARM_CHANGED = f"{DOMAIN}_doorbell_arm_changed"


#: What the household history calls each entry.
HISTORY_KIND_RING = "ring"
HISTORY_KIND_OPENED = "opened"
HISTORY_KIND_TEST = "test"

#: Ring sources that are not somebody at the door. Mirrors
#: ``doorbell_runtime.RING_SOURCE_MANUAL`` and the panel's test ring.
_SOURCE_MANUAL = "manual"
_SOURCE_TEST = "test"


def is_real_ring(record: RingRecord) -> bool:
    """Whether this entry is somebody pressing the bell.

    Not a replay the policy ignored, not the door opened from the app with
    nobody there, and not the installer's test. What "last rang" means.
    """
    return (
        record.outcome != OUTCOME_IGNORED
        and record.source not in (_SOURCE_MANUAL, _SOURCE_TEST)
    )


#: An unlock this soon after an unanswered ring is that ring being answered:
#: somebody saw the notification, opened the app a minute later, and slid the
#: door open with the ring's window already closed. The household thinks of
#: that as one event — who let the caller in — not as a ring and a separate
#: unlock.
ANSWER_FOLD_SECONDS = 600

#: Mirrors ``ring_snapshots.RETENTION_DAYS`` without importing it (this module
#: stays free of Home Assistant and the filesystem).
PICTURE_RETENTION_DAYS = 14


def _parse(at: str) -> datetime | None:
    try:
        return datetime.fromisoformat(str(at or ""))
    except (TypeError, ValueError):
        return None


def history_entries(
    state: DoorbellState, slug: str = "", now: datetime | None = None
) -> list[dict[str, Any]]:
    """The doorbell's history as the household sees it, newest first.

    Replays the policy ignored are left out: they are a diagnosis for the
    installer, not something that happened at the door. Snapshot status,
    notification and trigger plumbing stay in the panel for the same reason.

    What the household cares about is *who* let someone in, not which control
    they used: an unlock within :data:`ANSWER_FOLD_SECONDS` of a ring nobody
    had yet been named for is folded into that ring as its answer. An unlock
    with no ring before it stays its own entry.
    """
    from .ring_snapshots import url_path  # noqa: PLC0415 - path format only

    # Oldest first, so each unlock can look back at the ring before it.
    entries: list[dict[str, Any]] = []
    last_ring: dict[str, Any] | None = None
    for record in reversed(state.recent_rings):
        if record.outcome == OUTCOME_IGNORED:
            continue
        at = _parse(record.at)
        if record.source == _SOURCE_MANUAL:
            ring_at = _parse(last_ring["at"]) if last_ring else None
            if (
                last_ring is not None
                and not last_ring["opened_by"]
                and at is not None
                and ring_at is not None
                and 0 <= (at - ring_at).total_seconds() <= ANSWER_FOLD_SECONDS
                and record.unlocked
            ):
                last_ring["unlocked"] = True
                last_ring["opened_by"] = record.opened_by
                last_ring["opened_at"] = record.opened_at or record.at
                continue
            kind = HISTORY_KIND_OPENED
        elif record.source == _SOURCE_TEST:
            kind = HISTORY_KIND_TEST
        else:
            kind = HISTORY_KIND_RING
        picture = ""
        if record.has_picture and record.ring_id and slug and at is not None:
            current = now or datetime.now(at.tzinfo)
            if (current - at) <= timedelta(days=PICTURE_RETENTION_DAYS):
                picture = url_path(slug, record.ring_id)
        entry = {
            "kind": kind,
            "at": record.at,
            "outcome": record.outcome,
            "unlocked": record.unlocked,
            "opened_by": record.opened_by,
            "opened_at": record.opened_at or (record.at if record.unlocked else ""),
            "picture_path": picture,
            # What became of the camera's picture for this ring (SNAPSHOT_*),
            # so the app can say why a ring has none: the camera timed out or
            # errored, rather than the phone failing to download it.
            "picture_status": record.snapshot,
        }
        entries.append(entry)
        if kind == HISTORY_KIND_RING:
            last_ring = entry
    entries.reverse()
    return entries
