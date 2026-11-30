"""Appliance cycle detection from a smart plug's power reading.

A washing machine, dryer or dishwasher on a metering plug is a state machine:
power rises when a cycle starts, falls when it ends, and dips to near zero
several times in between (soak, drain pause, the lull before a spin ramp).
Turning that into a reliable "the wash is done" signal is the whole problem,
and it is the part that is hard to express in an ``automations.yaml`` state
trigger, because the four concerns below want four different durations and a
single ``for:`` can only encode one of them:

1. **Hysteresis.** One threshold chatters at the boundary. Starting needs a
   clearly-higher bar (:attr:`ApplianceCycleSettings.start_watts`) than
   stopping (:attr:`ApplianceCycleSettings.stop_watts`).
2. **Start debounce.** A brief draw — the drum unlocking, a kettle sharing the
   circuit on a badly-wired plug — must not open a cycle.
3. **Stop debounce.** This is the one that bites. It has to exceed the machine's
   longest *quiet phase*, not merely its measurement noise; anything shorter
   announces "finished" partway through a wash.
4. **Minimum runtime.** Separately from (3), a cycle that only ever ran a couple
   of minutes was not a wash and must not notify at all.

Conflating (3) and (4) is exactly the failure mode this module exists to avoid:
with a 30-second stop debounce and a 30-minute runtime guard, every quiet phase
before minute 30 is absorbed and every one after it fires a false completion.

A fifth concern has no YAML expression at all: the plug going **unavailable**.
A state trigger written ``from: Washing to: Idle`` simply does not fire when the
sequence is ``Washing -> Unavailable -> Idle``, so the completion is lost
silently and the cycle flag stays stuck on. :class:`ApplianceCycleMachine`
treats an unavailable reading as *no evidence* rather than as evidence of
stopping: it holds the cycle open, and resolves it from the first real reading
that comes back.

The machine is deliberately free of Home Assistant: it takes readings and a
clock and returns events, so the awkward cases above are unit tests rather than
things to reproduce with a real washing machine. :mod:`.binary_sensor` wires it
to a live entity.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"

# --- Cycle states ------------------------------------------------------------

#: No cycle. Power is below the stop threshold.
CYCLE_IDLE = "idle"
#: Power has risen above the start threshold; the start debounce is running.
#: Not yet reported as running — a blip must not light up the dashboard.
CYCLE_STARTING = "starting"
#: A cycle is confirmed and in progress.
CYCLE_RUNNING = "running"
#: Power has fallen below the stop threshold; the stop debounce is running.
#: Still reported as running, because most such dips are mid-cycle quiet phases.
CYCLE_FINISHING = "finishing"
#: The power reading is unavailable. Whether this reads as running depends on
#: what the cycle was doing when the readings stopped.
CYCLE_UNKNOWN = "unknown"

CYCLE_STATES = (
    CYCLE_IDLE,
    CYCLE_STARTING,
    CYCLE_RUNNING,
    CYCLE_FINISHING,
    CYCLE_UNKNOWN,
)

# --- Cycle events ------------------------------------------------------------

#: A cycle was confirmed (start debounce satisfied).
EVENT_STARTED = "started"
#: A cycle ended and was long enough to be real. This is the notifying one.
EVENT_FINISHED = "finished"
#: A cycle ended before ``min_cycle_seconds``. Reported so the app can surface
#: it while calibrating — a run of these means ``start_watts`` is too low and is
#: catching standby draw — but it never notifies.
EVENT_ABORTED = "aborted"
#: A cycle has been running longer than ``max_cycle_seconds``. Fired once per
#: cycle; the cycle stays open.
EVENT_STUCK = "stuck"


@dataclass(frozen=True)
class CycleEvent:
    """Something worth telling Home Assistant about."""

    kind: str
    at: datetime
    started_at: datetime | None = None
    duration_seconds: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "at": self.at.isoformat(),
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "duration_seconds": self.duration_seconds,
        }


# --- Settings ----------------------------------------------------------------

APPLIANCE_WASHER = "washer"
APPLIANCE_DRYER = "dryer"
APPLIANCE_DISHWASHER = "dishwasher"
APPLIANCE_GENERIC = "generic"

APPLIANCE_TYPES = (
    APPLIANCE_WASHER,
    APPLIANCE_DRYER,
    APPLIANCE_DISHWASHER,
    APPLIANCE_GENERIC,
)


@dataclass(frozen=True)
class ApplianceCycleSettings:
    """Thresholds and durations for one appliance.

    Watt figures are appliance-specific enough that the defaults are a starting
    point, not an answer — see :func:`suggest_settings_from_samples`, which
    derives them from the plug's own history.
    """

    start_watts: float = 10.0
    stop_watts: float = 2.0
    start_debounce_seconds: int = 30
    #: Must exceed the appliance's longest quiet phase, not its noise floor.
    stop_debounce_seconds: int = 300
    min_cycle_seconds: int = 600
    max_cycle_seconds: int = 5 * 3600
    #: How long an outage may last and still have its duration credited toward
    #: a stop debounce that was already running when readings stopped.
    unavailable_grace_seconds: int = 300

    def validated(self) -> ApplianceCycleSettings:
        """Coerce into a self-consistent settings object.

        Settings arrive from the app, so a hostile or merely confused payload
        must not be able to produce a machine that never leaves a state.
        """
        stop_watts = max(0.0, float(self.stop_watts))
        start_watts = max(float(self.start_watts), stop_watts + 0.5)
        return ApplianceCycleSettings(
            start_watts=start_watts,
            stop_watts=stop_watts,
            start_debounce_seconds=max(0, int(self.start_debounce_seconds)),
            stop_debounce_seconds=max(0, int(self.stop_debounce_seconds)),
            min_cycle_seconds=max(0, int(self.min_cycle_seconds)),
            # A max below the min would fire "stuck" for every normal cycle.
            max_cycle_seconds=max(
                int(self.max_cycle_seconds), int(self.min_cycle_seconds) + 60
            ),
            unavailable_grace_seconds=max(0, int(self.unavailable_grace_seconds)),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "start_watts": self.start_watts,
            "stop_watts": self.stop_watts,
            "start_debounce_seconds": self.start_debounce_seconds,
            "stop_debounce_seconds": self.stop_debounce_seconds,
            "min_cycle_seconds": self.min_cycle_seconds,
            "max_cycle_seconds": self.max_cycle_seconds,
            "unavailable_grace_seconds": self.unavailable_grace_seconds,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> ApplianceCycleSettings:
        base = cls()
        if not isinstance(raw, dict):
            return base
        values: dict[str, Any] = {}
        for key in base.as_dict():
            if key not in raw or raw[key] is None:
                continue
            try:
                values[key] = (
                    float(raw[key]) if key.endswith("_watts") else int(raw[key])
                )
            except (TypeError, ValueError):
                continue
        return replace(base, **values).validated()


#: Per-appliance starting points. The dishwasher's long stop debounce is not a
#: typo: a passive drying phase draws almost nothing for a quarter of an hour.
APPLIANCE_PRESETS: dict[str, ApplianceCycleSettings] = {
    APPLIANCE_WASHER: ApplianceCycleSettings(
        start_watts=10.0,
        stop_watts=2.0,
        start_debounce_seconds=30,
        stop_debounce_seconds=300,
        min_cycle_seconds=600,
        max_cycle_seconds=5 * 3600,
    ),
    APPLIANCE_DRYER: ApplianceCycleSettings(
        start_watts=20.0,
        stop_watts=5.0,
        start_debounce_seconds=30,
        stop_debounce_seconds=300,
        min_cycle_seconds=600,
        max_cycle_seconds=4 * 3600,
    ),
    APPLIANCE_DISHWASHER: ApplianceCycleSettings(
        start_watts=15.0,
        stop_watts=3.0,
        start_debounce_seconds=30,
        stop_debounce_seconds=900,
        min_cycle_seconds=900,
        max_cycle_seconds=5 * 3600,
    ),
    APPLIANCE_GENERIC: ApplianceCycleSettings(),
}


def normalize_appliance_type(raw: Any) -> str:
    value = str(raw or "").strip().lower()
    return value if value in APPLIANCE_TYPES else APPLIANCE_GENERIC


def default_settings_for(appliance_type: str) -> ApplianceCycleSettings:
    return APPLIANCE_PRESETS[normalize_appliance_type(appliance_type)]


# --- The machine -------------------------------------------------------------

#: Guard against a transition rule that never settles. Reaching this is a bug.
_MAX_TRANSITIONS_PER_OBSERVATION = 8


class ApplianceCycleMachine:
    """Turns a stream of power readings into cycle events.

    Call :meth:`observe` on every reading *and* on a timer. The timer matters:
    a plug that only reports on change goes silent the moment power settles at
    zero, which is precisely when the stop debounce needs to expire. Passing the
    last known reading on each tick lets time advance the machine.
    """

    def __init__(
        self,
        settings: ApplianceCycleSettings,
        *,
        state: str = CYCLE_IDLE,
        started_at: datetime | None = None,
        pending_since: datetime | None = None,
        running_before_unknown: bool = False,
        stuck_notified: bool = False,
        last_power: float | None = None,
        last_finished_at: datetime | None = None,
    ) -> None:
        self.settings = settings.validated()
        self.state = state if state in CYCLE_STATES else CYCLE_IDLE
        self.started_at = started_at
        self.pending_since = pending_since
        self.running_before_unknown = running_before_unknown
        self.stuck_notified = stuck_notified
        self.last_power = last_power
        self.last_finished_at = last_finished_at

    # -- Reporting ----------------------------------------------------------

    @property
    def is_running(self) -> bool:
        """Whether to report the appliance as running.

        ``CYCLE_FINISHING`` counts: the overwhelming majority of sub-threshold
        dips are mid-cycle, so the honest reading during the stop debounce is
        still "running". ``CYCLE_STARTING`` does not, so a blip cannot flicker
        every dashboard in the house.
        """
        if self.state in (CYCLE_RUNNING, CYCLE_FINISHING):
            return True
        if self.state == CYCLE_UNKNOWN:
            return self.running_before_unknown
        return False

    def elapsed_seconds(self, now: datetime) -> int:
        if self.started_at is None:
            return 0
        return max(0, int((now - self.started_at).total_seconds()))

    def as_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "pending_since": (
                self.pending_since.isoformat() if self.pending_since else None
            ),
            "running_before_unknown": self.running_before_unknown,
            "stuck_notified": self.stuck_notified,
            "last_power": self.last_power,
            "last_finished_at": (
                self.last_finished_at.isoformat() if self.last_finished_at else None
            ),
        }

    @classmethod
    def from_dict(
        cls, settings: ApplianceCycleSettings, raw: dict[str, Any] | None
    ) -> ApplianceCycleMachine:
        data = raw if isinstance(raw, dict) else {}

        def _dt(key: str) -> datetime | None:
            value = data.get(key)
            if not value:
                return None
            try:
                return datetime.fromisoformat(str(value))
            except (TypeError, ValueError):
                return None

        power: float | None
        try:
            power = float(data["last_power"])  # type: ignore[arg-type]
        except (KeyError, TypeError, ValueError):
            power = None

        return cls(
            settings,
            state=str(data.get("state") or CYCLE_IDLE),
            started_at=_dt("started_at"),
            pending_since=_dt("pending_since"),
            running_before_unknown=bool(data.get("running_before_unknown")),
            stuck_notified=bool(data.get("stuck_notified")),
            last_power=power,
            last_finished_at=_dt("last_finished_at"),
        )

    # -- Transitions --------------------------------------------------------

    def observe(self, power: float | None, now: datetime) -> list[CycleEvent]:
        """Advance the machine. ``power`` is ``None`` when unavailable."""
        if power is not None:
            self.last_power = power

        events: list[CycleEvent] = []
        for _ in range(_MAX_TRANSITIONS_PER_OBSERVATION):
            before = self.state
            events.extend(self._step(power, now))
            if self.state == before:
                return events
        _LOGGER.debug(
            "Finest appliance cycle machine did not settle (state=%s power=%s)",
            self.state,
            power,
        )
        return events

    def _step(self, power: float | None, now: datetime) -> list[CycleEvent]:
        if power is None:
            return self._step_unavailable(now)
        if self.state == CYCLE_UNKNOWN:
            return self._step_recover(power, now)
        if self.state == CYCLE_IDLE:
            return self._step_idle(power, now)
        if self.state == CYCLE_STARTING:
            return self._step_starting(power, now)
        if self.state == CYCLE_RUNNING:
            return self._step_running(power, now)
        if self.state == CYCLE_FINISHING:
            return self._step_finishing(power, now)
        return []

    def _step_unavailable(self, now: datetime) -> list[CycleEvent]:
        if self.state != CYCLE_UNKNOWN:
            self.running_before_unknown = self.is_running
            self.state = CYCLE_UNKNOWN
            self.pending_since = now
            return []

        # An outage that outlasts the longest plausible cycle is a plug that is
        # not coming back. Abandon the cycle rather than reporting an appliance
        # as running indefinitely — but stay in CYCLE_UNKNOWN, because readings
        # are still missing and claiming "idle" would be its own fiction.
        if (
            self.running_before_unknown
            and self.started_at is not None
            and (now - self.started_at).total_seconds()
            >= self.settings.max_cycle_seconds
        ):
            self.running_before_unknown = False
            self.started_at = None
            self.stuck_notified = False
        return []

    def _step_recover(self, power: float, now: datetime) -> list[CycleEvent]:
        """First real reading after an outage decides what happened."""
        outage_since = self.pending_since or now
        outage = (now - outage_since).total_seconds()

        if not self.running_before_unknown:
            self.state = CYCLE_IDLE
            self.pending_since = None
            return []

        if power >= self.settings.stop_watts:
            # Still drawing: the cycle carried on through the blind spot.
            self.state = CYCLE_RUNNING
            self.pending_since = None
            return []

        # Found quiet. The appliance was quiet for at least this reading; for a
        # short outage, credit the blind window toward the stop debounce, since
        # a machine that is idle now was almost certainly idle a minute ago. A
        # long outage gets no such credit — start the debounce afresh.
        self.state = CYCLE_FINISHING
        if outage <= self.settings.unavailable_grace_seconds:
            self.pending_since = outage_since
        else:
            self.pending_since = now
        return []

    def _step_idle(self, power: float, now: datetime) -> list[CycleEvent]:
        if power >= self.settings.start_watts:
            self.state = CYCLE_STARTING
            self.started_at = now
            self.pending_since = now
            self.stuck_notified = False
        return []

    def _step_starting(self, power: float, now: datetime) -> list[CycleEvent]:
        if power < self.settings.start_watts:
            self._reset()
            return []
        since = self.pending_since or now
        if (now - since).total_seconds() >= self.settings.start_debounce_seconds:
            self.state = CYCLE_RUNNING
            self.pending_since = None
            return [CycleEvent(kind=EVENT_STARTED, at=now, started_at=self.started_at)]
        return []

    def _step_running(self, power: float, now: datetime) -> list[CycleEvent]:
        if power < self.settings.stop_watts:
            self.state = CYCLE_FINISHING
            self.pending_since = now
            return []
        if (
            not self.stuck_notified
            and self.started_at is not None
            and (now - self.started_at).total_seconds()
            >= self.settings.max_cycle_seconds
        ):
            self.stuck_notified = True
            return [
                CycleEvent(
                    kind=EVENT_STUCK,
                    at=now,
                    started_at=self.started_at,
                    duration_seconds=self.elapsed_seconds(now),
                )
            ]
        return []

    def _step_finishing(self, power: float, now: datetime) -> list[CycleEvent]:
        if power >= self.settings.stop_watts:
            # A quiet phase, not the end. This is the dip that a naive
            # 30-second state trigger mistakes for a finished wash.
            self.state = CYCLE_RUNNING
            self.pending_since = None
            return []

        since = self.pending_since or now
        if (now - since).total_seconds() < self.settings.stop_debounce_seconds:
            return []

        # The cycle ended when power dropped, not when the debounce expired.
        ended_at = since
        started_at = self.started_at
        duration = (
            max(0, int((ended_at - started_at).total_seconds()))
            if started_at is not None
            else 0
        )
        long_enough = duration >= self.settings.min_cycle_seconds
        self._reset()
        if long_enough:
            self.last_finished_at = ended_at
        return [
            CycleEvent(
                kind=EVENT_FINISHED if long_enough else EVENT_ABORTED,
                at=now,
                started_at=started_at,
                duration_seconds=duration,
            )
        ]

    def _reset(self) -> None:
        self.state = CYCLE_IDLE
        self.started_at = None
        self.pending_since = None
        self.running_before_unknown = False
        self.stuck_notified = False


# --- Calibration -------------------------------------------------------------

#: Below this, a reading is the plug's own standby draw rather than the
#: appliance doing anything.
_NOISE_FLOOR_WATTS = 0.5


def _percentile(sorted_values: list[float], fraction: float) -> float:
    if not sorted_values:
        return 0.0
    index = int(round(fraction * (len(sorted_values) - 1)))
    return sorted_values[max(0, min(index, len(sorted_values) - 1))]


def suggest_settings_from_samples(
    samples: list[float],
    *,
    appliance_type: str = APPLIANCE_GENERIC,
) -> dict[str, Any] | None:
    """Propose thresholds from observed power readings.

    Asking a household to guess two wattages is a poor question — but the plug
    has already answered it. The idle baseline is the high end of the quiet
    readings, and the running level is what the appliance draws when it is
    actually working; the thresholds go either side of the gap between them.

    Returns ``None`` when the history shows no cycle at all (everything quiet),
    since inventing thresholds from noise is worse than keeping the defaults.
    """
    values = sorted(
        float(value)
        for value in samples
        if isinstance(value, (int, float)) and float(value) >= 0
    )
    if len(values) < 20:
        return None

    quiet = [value for value in values if value <= max(_NOISE_FLOOR_WATTS, values[0])]
    idle_baseline = _percentile(sorted(quiet), 0.95) if quiet else _percentile(values, 0.05)
    active = [value for value in values if value > idle_baseline + 1.0]
    if len(active) < max(5, len(values) // 100):
        # Nothing in this window ever ran; the defaults are the better guess.
        return None

    running_level = _percentile(sorted(active), 0.25)

    stop_watts = round(max(idle_baseline * 2.0, idle_baseline + 1.0, 1.0), 1)
    start_watts = round(max(stop_watts + 2.0, min(running_level * 0.5, 50.0)), 1)

    defaults = default_settings_for(appliance_type)
    suggested = replace(
        defaults, start_watts=start_watts, stop_watts=stop_watts
    ).validated()
    return {
        **suggested.as_dict(),
        "observed_idle_watts": round(idle_baseline, 2),
        "observed_running_watts": round(running_level, 2),
        "sample_count": len(values),
    }


def sample_window(hours: int = 24 * 7) -> timedelta:
    return timedelta(hours=max(1, int(hours)))


# --- Instances ---------------------------------------------------------------

#: Dispatcher signal raised when the provisioned instance set changes, so the
#: binary_sensor platform can add and drop entities without a restart.
SIGNAL_APPLIANCE_INSTANCES_UPDATED = f"{DOMAIN}_appliance_instances_updated"

#: Bus events. The generated automation triggers on ``..._finished``, never on
#: the binary sensor turning off: a cycle too short to count also turns the
#: sensor off, and that one must stay silent.
EVENT_BUS_CYCLE_FINISHED = f"{DOMAIN}_appliance_cycle_finished"
EVENT_BUS_CYCLE_STARTED = f"{DOMAIN}_appliance_cycle_started"
EVENT_BUS_CYCLE_STUCK = f"{DOMAIN}_appliance_cycle_stuck"

EVENT_BUS_BY_KIND = {
    EVENT_STARTED: EVENT_BUS_CYCLE_STARTED,
    EVENT_FINISHED: EVENT_BUS_CYCLE_FINISHED,
    EVENT_STUCK: EVENT_BUS_CYCLE_STUCK,
    # EVENT_ABORTED deliberately has no bus event — nothing should react to it.
}


#: Push copy, resolved from ``hass.config.language``. It lives here rather than
#: in the app because the automation runs on the appliance: by the time it
#: fires, there is no client in the conversation to ask what language the
#: household reads. English is the fallback for any language not listed.
MESSAGES_BY_LANGUAGE: dict[str, dict[str, Any]] = {
    "en": {
        "finished": {
            APPLIANCE_WASHER: "The wash is done.",
            APPLIANCE_DRYER: "The drying is done.",
            APPLIANCE_DISHWASHER: "The dishes are done.",
            APPLIANCE_GENERIC: "The cycle has finished.",
        },
        "reminder": "Still waiting to be unloaded.",
        "stuck": "This cycle has been running longer than expected.",
    },
    "sr": {
        "finished": {
            APPLIANCE_WASHER: "Veš je gotov.",
            APPLIANCE_DRYER: "Sušenje je gotovo.",
            APPLIANCE_DISHWASHER: "Sudovi su gotovi.",
            APPLIANCE_GENERIC: "Ciklus je završen.",
        },
        "reminder": "Još čeka da bude ispražnjeno.",
        "stuck": "Ovaj ciklus traje duže nego obično.",
    },
}

FALLBACK_LANGUAGE = "en"

#: Prefixed to the default notification title. A push is read from a lock
#: screen, in a list of other pushes -- the emoji is what makes it identifiable
#: at a glance, which is why hand-written appliance automations nearly always
#: have one. The household can strip it in the app like any other text.
TITLE_EMOJI: dict[str, str] = {
    APPLIANCE_WASHER: "🧺",
    APPLIANCE_DRYER: "🌀",
    APPLIANCE_DISHWASHER: "🍽️",
    APPLIANCE_GENERIC: "🔌",
}


def default_title_for(name: Any, appliance_type: Any) -> str:
    """The notification title a home starts with."""
    label = str(name or "").strip()
    emoji = TITLE_EMOJI[normalize_appliance_type(appliance_type)]
    return f"{emoji} {label}".strip() if label else emoji


#: The three messages an appliance sends, in template form.
MESSAGE_KINDS = ("finished", "reminder", "stuck")


def normalize_language(language: Any, languages: Any = MESSAGES_BY_LANGUAGE) -> str:
    """Resolve a language tag onto one [languages] has copy for.

    ``languages`` is this module's table unless a caller passes its own (the
    doorbell does).
    """
    tag = str(language or "").strip().lower().replace("_", "-")
    if tag in languages:
        return tag
    # "sr-Latn" / "en-GB" and friends resolve on their base tag.
    base = tag.split("-", 1)[0]
    return base if base in languages else FALLBACK_LANGUAGE


def normalize_message_templates(
    raw: Any,
    languages: Any = MESSAGES_BY_LANGUAGE,
    kinds_allowed: tuple[str, ...] = MESSAGE_KINDS,
) -> dict[str, dict[str, str]]:
    """Coerce panel-supplied ``{language: {kind: text}}`` overrides.

    Blank entries are dropped rather than stored, so an installer clearing a
    field falls back to the built-in copy instead of sending an empty push.
    ``languages`` and ``kinds_allowed`` default to this module's; the doorbell
    passes its own.
    """
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, str]] = {}
    for language, kinds in raw.items():
        if not isinstance(kinds, dict):
            continue
        tag = str(language or "").strip().lower().replace("_", "-")
        if tag not in languages:
            continue
        cleaned = {
            kind: str(kinds[kind]).strip()[:200]
            for kind in kinds_allowed
            if str(kinds.get(kind) or "").strip()
        }
        if cleaned:
            out[tag] = cleaned
    return out


def default_messages_for(language: Any, appliance_type: Any) -> dict[str, str]:
    """Built-in copy for one appliance, before any installer override."""
    table = MESSAGES_BY_LANGUAGE[normalize_language(language)]
    kind = normalize_appliance_type(appliance_type)
    finished = table["finished"]
    return {
        "finished": finished.get(kind) or finished[APPLIANCE_GENERIC],
        "reminder": table["reminder"],
        "stuck": table["stuck"],
    }


def messages_for(
    language: Any,
    appliance_type: Any,
    templates: Any = None,
) -> dict[str, str]:
    """Notification copy for one appliance, in the household's language.

    Resolution runs installer-override → built-in, per message, so a panel that
    reworded only the "finished" push does not blank the other two.
    """
    tag = normalize_language(language)
    resolved = default_messages_for(tag, appliance_type)
    overrides = normalize_message_templates(templates).get(tag, {})
    for kind in MESSAGE_KINDS:
        if overrides.get(kind):
            resolved[kind] = overrides[kind]
    return {f"{kind}_message": resolved[kind] for kind in MESSAGE_KINDS}


def normalize_slug(raw: Any) -> str:
    """Slugify an instance name into an entity-id-safe key."""
    text = str(raw or "").strip().lower()
    out = "".join(char if char.isalnum() else "_" for char in text)
    while "__" in out:
        out = out.replace("__", "_")
    return out.strip("_")[:48]


@dataclass(frozen=True)
class ApplianceInstance:
    """One appliance the household has asked Finest to watch.

    Carries both halves of the feature: the sensing parameters used by
    :class:`ApplianceCycleMachine`, and the notification/action options the
    generated Home Assistant automation is compiled from.
    """

    slug: str
    name: str
    appliance_type: str = APPLIANCE_GENERIC
    power_entity_id: str = ""
    #: Optional. Enables the auto power-off action and doubles as an
    #: "unloaded" signal for reminders — switching the plug off is as good an
    #: acknowledgement as opening the door.
    plug_switch_entity_id: str = ""
    #: Optional door/lid contact. The most reliable "I have unloaded it" signal
    #: when the appliance has one, which most do not.
    door_entity_id: str = ""
    settings: ApplianceCycleSettings = ApplianceCycleSettings()

    # -- Notification / action options --
    notify_on_finished: bool = True
    notify_on_stuck: bool = True
    #: Extra reminders after the first notification, each sent only while the
    #: load still appears untouched. 0 disables reminders.
    reminder_count: int = 0
    reminder_interval_minutes: int = 30
    #: Cut power this long after a cycle ends. 0 disables.
    auto_power_off_minutes: int = 0

    #: Installer-supplied copy, ``{language: {kind: text}}``. Falls back per
    #: message to :data:`MESSAGES_BY_LANGUAGE`, so overriding one does not blank
    #: the others.
    message_templates: dict[str, dict[str, str]] = field(default_factory=dict)

    #: Who the household gets this push, as the panel default. Each member can
    #: still mute it for themselves; that lives in the notification sidecar.
    notify_scope: str = "all_household"
    notify_target_usernames: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "name": self.name,
            "appliance_type": self.appliance_type,
            "power_entity_id": self.power_entity_id,
            "plug_switch_entity_id": self.plug_switch_entity_id,
            "door_entity_id": self.door_entity_id,
            "settings": self.settings.as_dict(),
            "notify_on_finished": self.notify_on_finished,
            "notify_on_stuck": self.notify_on_stuck,
            "reminder_count": self.reminder_count,
            "reminder_interval_minutes": self.reminder_interval_minutes,
            "auto_power_off_minutes": self.auto_power_off_minutes,
            "message_templates": {
                language: dict(kinds)
                for language, kinds in self.message_templates.items()
            },
            "notify_scope": self.notify_scope,
            "notify_target_usernames": list(self.notify_target_usernames),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> ApplianceInstance | None:
        if not isinstance(raw, dict):
            return None
        # A caller creating an appliance supplies a name, not a slug -- the
        # panel has no better idea what to call it than the household does.
        # Editing pins the original slug so a rename edits in place rather than
        # silently creating a second appliance.
        slug = normalize_slug(raw.get("slug")) or normalize_slug(raw.get("name"))
        if not slug:
            return None
        appliance_type = normalize_appliance_type(raw.get("appliance_type"))

        settings_raw = raw.get("settings")
        if isinstance(settings_raw, dict) and settings_raw:
            settings = ApplianceCycleSettings.from_dict(
                {**default_settings_for(appliance_type).as_dict(), **settings_raw}
            )
        else:
            settings = default_settings_for(appliance_type)

        def _entity(key: str) -> str:
            return str(raw.get(key) or "").strip().lower()

        def _int(key: str, default: int, *, low: int, high: int) -> int:
            try:
                return max(low, min(high, int(raw.get(key, default))))
            except (TypeError, ValueError):
                return default

        return cls(
            slug=slug,
            name=str(raw.get("name") or slug.replace("_", " ").title()).strip(),
            appliance_type=appliance_type,
            power_entity_id=_entity("power_entity_id"),
            plug_switch_entity_id=_entity("plug_switch_entity_id"),
            door_entity_id=_entity("door_entity_id"),
            settings=settings,
            notify_on_finished=bool(raw.get("notify_on_finished", True)),
            notify_on_stuck=bool(raw.get("notify_on_stuck", True)),
            reminder_count=_int("reminder_count", 0, low=0, high=5),
            reminder_interval_minutes=_int(
                "reminder_interval_minutes", 30, low=5, high=240
            ),
            auto_power_off_minutes=_int("auto_power_off_minutes", 0, low=0, high=240),
            message_templates=normalize_message_templates(
                raw.get("message_templates")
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
        """This appliance's copy in [language], installer overrides applied."""
        return messages_for(language, self.appliance_type, self.message_templates)

    @property
    def running_unique_id(self) -> str:
        return f"finest_appliance_{self.slug}_running"

    @property
    def running_entity_id(self) -> str:
        return f"binary_sensor.{self.running_unique_id}"

    @property
    def automation_id(self) -> str:
        return f"finest_system_appliance_cycle_{self.slug}"

    @property
    def automation_entity_id(self) -> str:
        return f"automation.{self.automation_id}"
