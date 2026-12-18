"""One-shot scheduled on/off timers for togglable entities ("On in X" / "Off in X").

Each task turns a single entity on or off once at an absolute UTC ``fire_at``
time, then removes itself. Absolute times (not remaining seconds) are stored so
timers survive Home Assistant restarts. The public wire form additionally
carries ``remaining_seconds`` (computed from the server clock at send time) so
clients can anchor their countdown to their own clock and stay accurate even
when the device clock is skewed relative to Home Assistant.

- ``finest/scheduled_toggles`` — ``{ "<entity_id>:<on|off>": task }``

Live ``async_track_point_in_time`` unsub handles live in
``hass.data[DOMAIN]["scheduled_toggle_unsubs"]`` and the authoritative in-memory
task map in ``hass.data[DOMAIN]["scheduled_toggles"]``.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"

STORAGE_SUBDIR_FINEST = "finest"
STORAGE_KEY_SCHEDULED_TOGGLES = f"{STORAGE_SUBDIR_FINEST}/scheduled_toggles"
STORAGE_VERSION = 1

EVENT_SCHEDULED_TOGGLES_UPDATED = "finest_app_scheduled_toggles_updated"

ACTIONS = ("on", "off")

# A task that comes due while Home Assistant is off or its device is away still
# runs if that ends within this time, otherwise it is dropped (so a light never
# snaps on hours late after a long outage).
OVERDUE_GRACE = timedelta(hours=1)
#: The same for unlocking a door or opening a gate, garage or shutter: nobody
#: expects it long after the time they chose.
OPENING_GRACE = timedelta(minutes=5)
#: How often a due task looks for its device again meanwhile.
RETRY_EVERY = timedelta(seconds=30)
#: ``hass.data[DOMAIN][GAVE_UP_KEY]``: ``async (hass, task)``, told about a task
#: whose device never came back in time.
GAVE_UP_KEY = "scheduled_toggle_gave_up"

#: The longest delay a timer may have: what the app's picker offers (23 h 59 m).
#: Unbounded, a guest could leave a door unlocking weeks after their access
#: ended (INJECTION-2).
MAX_DELAY_SECONDS = 24 * 3600

#: Pending timers a home may hold; each save rewrites and broadcasts them all.
MAX_PENDING_TASKS = 200
#: ... and how many of them one person may hold, so one member cannot use up
#: everyone's (SEC-63).
MAX_PENDING_TASKS_PER_USER = 50

#: ``hass.data[DOMAIN][FIRE_GUARD_KEY]``: ``async (hass, task) -> (ok, context)``,
#: asked before a timer switches anything (ws_scheduled_toggles). Timers fire
#: long after they were set, so who set them is checked again then.
FIRE_GUARD_KEY = "scheduled_toggle_fire_guard"

_MEM_KEY = "scheduled_toggles"
_UNSUB_KEY = "scheduled_toggle_unsubs"
_STORE_KEY = "scheduled_toggle_store"


def normalize_action(action: str) -> str | None:
    value = str(action or "").strip().lower()
    return value if value in ACTIONS else None


def task_key(entity_id: str, action: str) -> str:
    return f"{entity_id.strip().lower()}:{action.strip().lower()}"


def _store(hass) -> Store:
    root = hass.data.setdefault(DOMAIN, {})
    store = root.get(_STORE_KEY)
    if store is None:
        store = Store(hass, STORAGE_VERSION, STORAGE_KEY_SCHEDULED_TOGGLES)
        root[_STORE_KEY] = store
    return store


def _tasks(hass) -> dict[str, dict]:
    return hass.data.setdefault(DOMAIN, {}).setdefault(_MEM_KEY, {})


def _unsubs(hass) -> dict[str, Any]:
    return hass.data.setdefault(DOMAIN, {}).setdefault(_UNSUB_KEY, {})


# Domains whose on/off maps to something other than turn_on/turn_off.
# Covers open/close instead of turning on/off.
# Domains whose on/off does not map to turn_on/turn_off.
#
# "on" is always the direction that opens the device up (open, unlock) and
# "off" the one that shuts it down (close, lock), so the app can keep speaking
# in on/off for every domain.
#
# lock was added after the first release: an older integration answers a
# scheduled lock with lock.turn_off, which does not exist, so the timer fires
# and nothing happens. That is why the app gates on
# CAPABILITY_SCHEDULED_TOGGLE_DOMAINS before offering lock timers at all.
_DOMAIN_SERVICE_OVERRIDES = {
    "cover": {"on": "open_cover", "off": "close_cover"},
    "lock": {"on": "unlock", "off": "lock"},
}


def _service_for(domain: str, action: str) -> str:
    override = _DOMAIN_SERVICE_OVERRIDES.get(domain)
    if override is not None:
        return override[action]
    return "turn_on" if action == "on" else "turn_off"


def _grace(entity_id: str, action: str | None) -> timedelta:
    opens = action == "on" and entity_id.split(".")[0] in _DOMAIN_SERVICE_OVERRIDES
    return OPENING_GRACE if opens else OVERDUE_GRACE


def _parse_fire_at(task: dict) -> datetime | None:
    return dt_util.parse_datetime(str(task.get("fire_at") or ""))


def _other_task(hass, entity_id: str, action: str) -> dict | None:
    opposite = "off" if action == "on" else "on"
    return _tasks(hass).get(task_key(entity_id, opposite))


def _rebase_chained_sibling(
    hass, *, entity_id: str, canceled_action: str, canceled_fire_at: datetime, now: datetime
) -> None:
    """If the opposite timer was scheduled after [canceled], start it from now."""
    other = _other_task(hass, entity_id, canceled_action)
    if other is None:
        return
    other_fire = _parse_fire_at(other)
    if other_fire is None or other_fire <= canceled_fire_at:
        return
    gap = other_fire - canceled_fire_at
    other["fire_at"] = (now + gap).isoformat()
    other.pop("starts_after", None)
    arm(hass, other)


def _serialize_task(task: dict, now: datetime) -> dict:
    """Public wire form of a task.

    Adds ``remaining_seconds`` (relative to the server clock at ``now``) so
    clients can anchor their countdown to their own clock instead of comparing
    the absolute ``fire_at`` against a possibly skewed local clock.
    """
    data = dict(task)
    data.pop("created_by_user_id", None)  # internal: for the fire-time check
    fire_at = dt_util.parse_datetime(str(task.get("fire_at") or ""))
    if fire_at is not None:
        remaining = (fire_at - now).total_seconds()
        data["remaining_seconds"] = max(0, int(round(remaining)))
    return data


def list_tasks(hass) -> list[dict]:
    """Public snapshot of pending tasks, sorted by fire time."""
    now = dt_util.utcnow()
    tasks = list(_tasks(hass).values())
    tasks.sort(key=lambda t: str(t.get("fire_at") or ""))
    return [_serialize_task(t, now) for t in tasks]


async def _persist(hass) -> None:
    await _store(hass).async_save({"tasks": _tasks(hass)})


def _notify(hass) -> None:
    hass.bus.async_fire(
        EVENT_SCHEDULED_TOGGLES_UPDATED, {"tasks": list_tasks(hass)}
    )


def _disarm(hass, key: str) -> None:
    unsub = _unsubs(hass).pop(key, None)
    if callable(unsub):
        unsub()


def arm(hass, task: dict) -> None:
    """Schedule (or reschedule) the point-in-time callback for a task."""
    key = task_key(task["target_entity_id"], task["action"])
    _disarm(hass, key)
    fire_at = dt_util.parse_datetime(task["fire_at"])
    if fire_at is None:
        _LOGGER.warning(
            "Finest: skipped a scheduled switch with an invalid time: %s", task
        )
        return

    async def _run(_now: datetime) -> None:
        await _fire(hass, key)

    _unsubs(hass)[key] = async_track_point_in_time(hass, _run, fire_at)


async def _guarded_call(hass, task: dict, *, late: bool = False) -> None:
    """Switch the task's entity, if whoever set it may still do that now."""
    entity_id = task["target_entity_id"]
    action = task["action"]
    guard = hass.data.get(DOMAIN, {}).get(FIRE_GUARD_KEY)
    context = None
    if guard is not None:
        try:
            allowed, context = await guard(hass, task)
        except Exception:  # noqa: BLE001 - a guard that fails refuses
            _LOGGER.exception("Finest: could not check a scheduled switch")
            allowed = False
        if not allowed:
            _LOGGER.warning(
                "Finest: skipped switching %s %s as scheduled: %s may no longer "
                "control it",
                entity_id,
                action,
                task.get("created_by") or "whoever set it",
            )
            return
    domain = entity_id.split(".")[0]
    try:
        extra = {"context": context} if context is not None else {}
        await hass.services.async_call(
            domain,
            _service_for(domain, action),
            {"entity_id": entity_id},
            blocking=False,
            **extra,
        )
    except Exception:  # noqa: BLE001 - never let a timer callback crash
        _LOGGER.exception(
            "Finest: could not switch %s %s as scheduled%s",
            entity_id,
            action,
            " (the schedule was missed while Home Assistant was off)" if late else "",
        )


def _retry(hass, key: str) -> None:
    """Look at the task again in a moment; it stays listed and can be cancelled."""
    _disarm(hass, key)

    async def _run(_now: datetime) -> None:
        await _fire(hass, key)

    _unsubs(hass)[key] = async_track_point_in_time(
        hass, _run, dt_util.utcnow() + RETRY_EVERY
    )


async def _superseded(hass, key: str, task: dict, action: str) -> bool:
    """Both timers of one device are due: only the later one counts.

    Each looks for its device on its own rhythm, so "unlock at 10:01, lock at
    10:02" with the lock away until 10:03 could end with the door unlocked.
    """
    entity_id = str(task.get("target_entity_id") or "")
    other = _other_task(hass, entity_id, action)
    mine_at = _parse_fire_at(task)
    other_at = _parse_fire_at(other) if other else None
    if mine_at is None or other_at is None or other_at > dt_util.utcnow():
        return False
    loser = key if other_at >= mine_at else task_key(
        entity_id, "off" if action == "on" else "on"
    )
    _disarm(hass, loser)
    _tasks(hass).pop(loser, None)
    await _persist(hass)
    _notify(hass)
    return loser == key


def _when_started(hass, tell) -> None:
    """Run ``tell`` once Home Assistant is up, without holding up its start."""
    from homeassistant.helpers.start import async_at_started  # noqa: PLC0415

    async def _tell(_hass) -> None:
        await tell()

    async_at_started(hass, _tell)


async def _fire(hass, key: str) -> None:
    task = _tasks(hass).get(key)
    _unsubs(hass).pop(key, None)
    if task is None:
        return
    entity_id = str(task.get("target_entity_id") or "")
    action = normalize_action(task.get("action") or "")
    if entity_id and action is not None and await _superseded(hass, key, task, action):
        return
    state = hass.states.get(entity_id) if entity_id else None
    missing = state is None or state.state == "unavailable"
    fire_at = _parse_fire_at(task)
    grace = _grace(entity_id, action)
    overdue = dt_util.utcnow() - fire_at if fire_at is not None else grace
    if entity_id and action is not None and missing and overdue < grace:
        # Home Assistant has just started, or the device is away for a moment:
        # "lock the door in ten minutes" was dropped without a word (INTF-12).
        _retry(hass, key)
        return

    _tasks(hass).pop(key, None)
    await _persist(hass)
    _notify(hass)
    if not entity_id or action is None:
        return
    if missing:
        await _give_up(hass, {**task, "target_entity_id": entity_id, "action": action})
        return
    await _guarded_call(
        hass,
        {**task, "target_entity_id": entity_id, "action": action},
        late=overdue > RETRY_EVERY,
    )


async def _give_up(hass, task: dict) -> None:
    """The time came and went without the device: say so to whoever set it."""
    _LOGGER.warning(
        "Finest: did not switch %s %s as scheduled, because it was not available",
        task["target_entity_id"],
        task["action"],
    )
    tell = hass.data.get(DOMAIN, {}).get(GAVE_UP_KEY)
    if tell is None:
        return
    try:
        await tell(hass, task)
    except Exception:  # noqa: BLE001 - never let a timer callback crash
        _LOGGER.exception("Finest: could not say that a timer did not run")


#: The furthest a timer may reach: one full timer after the opposite one.
MAX_AHEAD_SECONDS = 2 * MAX_DELAY_SECONDS


async def set_task(
    hass,
    *,
    target_entity_id: str,
    action: str,
    delay_seconds: int,
    created_by: str,
    created_by_user_id: str = "",
) -> dict:
    """Create/replace the single pending task for ``(entity, action)``."""
    entity_id = target_entity_id.strip().lower()
    norm_action = normalize_action(action)
    if not entity_id or "." not in entity_id:
        raise ValueError("Choose a valid device.")
    if norm_action is None:
        raise ValueError("Choose on or off.")
    if not isinstance(delay_seconds, int) or delay_seconds <= 0:
        raise ValueError("The delay must be a whole number of seconds, above zero.")
    if delay_seconds > MAX_DELAY_SECONDS:
        raise ValueError("A timer can be at most 24 hours.")
    if (
        task_key(entity_id, norm_action) not in _tasks(hass)
        and len(_tasks(hass)) >= MAX_PENDING_TASKS
    ):
        raise ValueError("Too many timers are set. Cancel one first.")
    owner_id = str(created_by_user_id or "").strip()
    if (
        owner_id
        and task_key(entity_id, norm_action) not in _tasks(hass)
        and sum(
            1
            for held in _tasks(hass).values()
            if isinstance(held, dict)
            and str(held.get("created_by_user_id") or "") == owner_id
        )
        >= MAX_PENDING_TASKS_PER_USER
    ):
        raise ValueError("You have too many timers set. Cancel one first.")

    now = dt_util.utcnow()
    other = _other_task(hass, entity_id, norm_action)
    starts_after: str | None = None
    base = now
    if other is not None:
        other_fire = _parse_fire_at(other)
        if other_fire is not None and other_fire > now:
            starts_after = "off" if norm_action == "on" else "on"
            base = other_fire
    fire_at = base + timedelta(seconds=delay_seconds)
    if fire_at - now > timedelta(seconds=MAX_AHEAD_SECONDS):
        # Each timer starts where the opposite one ends, so setting them in
        # turn moved the end a day further every time (INTF-19).
        raise ValueError("A timer can run out at most two days from now.")
    key = task_key(entity_id, norm_action)
    task = {
        "id": key,
        "target_entity_id": entity_id,
        "action": norm_action,
        "fire_at": fire_at.isoformat(),
        "delay_seconds": delay_seconds,
        "created_by": str(created_by or ""),
        "created_by_user_id": str(created_by_user_id or ""),
    }
    if starts_after is not None:
        task["starts_after"] = starts_after
    _tasks(hass)[key] = task
    arm(hass, task)
    await _persist(hass)
    _notify(hass)
    return _serialize_task(task, dt_util.utcnow())


def get_task(hass, *, target_entity_id: str, action: str) -> dict | None:
    """The pending task for ``(entity, action)``, or None."""
    entity_id = str(target_entity_id or "").strip().lower()
    norm_action = normalize_action(action)
    if not entity_id or norm_action is None:
        return None
    task = _tasks(hass).get(task_key(entity_id, norm_action))
    return task if isinstance(task, dict) else None


async def cancel_task(hass, *, target_entity_id: str, action: str) -> bool:
    entity_id = target_entity_id.strip().lower()
    norm_action = normalize_action(action)
    if not entity_id or norm_action is None:
        return False
    key = task_key(entity_id, norm_action)
    _disarm(hass, key)
    canceled = _tasks(hass).pop(key, None)
    if canceled is None:
        return False
    canceled_fire = _parse_fire_at(canceled)
    now = dt_util.utcnow()
    if canceled_fire is not None:
        _rebase_chained_sibling(
            hass,
            entity_id=entity_id,
            canceled_action=norm_action,
            canceled_fire_at=canceled_fire,
            now=now,
        )
    await _persist(hass)
    _notify(hass)
    return True


async def async_arm_all(hass) -> None:
    """Load persisted tasks and (re)arm them; called from ``async_setup_entry``."""
    for unsub in list(_unsubs(hass).values()):
        if callable(unsub):
            unsub()
    _unsubs(hass).clear()

    raw = await _store(hass).async_load() or {}
    stored = raw.get("tasks") if isinstance(raw, dict) else None
    tasks = _tasks(hass)
    tasks.clear()

    now = dt_util.utcnow()
    too_late: list[dict] = []
    dirty = False
    if isinstance(stored, dict):
        for key, task in stored.items():
            if not isinstance(task, dict):
                continue
            entity_id = str(task.get("target_entity_id") or "").strip().lower()
            norm_action = normalize_action(task.get("action") or "")
            fire_at = dt_util.parse_datetime(str(task.get("fire_at") or ""))
            if not entity_id or norm_action is None or fire_at is None:
                dirty = True
                continue
            normalized = {
                "id": task_key(entity_id, norm_action),
                "target_entity_id": entity_id,
                "action": norm_action,
                "fire_at": fire_at.isoformat(),
                "created_by": str(task.get("created_by") or ""),
                "created_by_user_id": str(task.get("created_by_user_id") or ""),
            }
            delay = task.get("delay_seconds")
            if isinstance(delay, int) and delay > 0:
                normalized["delay_seconds"] = delay
            starts_after = normalize_action(str(task.get("starts_after") or ""))
            if starts_after is not None:
                normalized["starts_after"] = starts_after
            canonical_key = normalized["id"]
            if now - fire_at > _grace(entity_id, norm_action):
                too_late.append(normalized)
                dirty = True
                continue
            tasks[canonical_key] = normalized
            if fire_at <= now:
                # Due while Home Assistant was off. Most devices are not there
                # yet: look for this one until its time is over.
                _retry(hass, canonical_key)
            else:
                arm(hass, normalized)

    if dirty:
        await _persist(hass)

    if too_late:
        async def _tell() -> None:
            for task in too_late:
                await _give_up(hass, task)

        _when_started(hass, _tell)


def async_cancel_all(hass) -> None:
    """Cancel live timers on unload; keeps persisted tasks for the next start."""
    for unsub in list(_unsubs(hass).values()):
        if callable(unsub):
            unsub()
    _unsubs(hass).clear()
