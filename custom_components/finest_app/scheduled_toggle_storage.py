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

# When re-arming after a restart, tasks whose fire time already passed are fired
# immediately if they are only slightly overdue, otherwise dropped (so a light
# never snaps on hours late after a long outage).
OVERDUE_GRACE = timedelta(hours=1)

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


async def _fire(hass, key: str) -> None:
    task = _tasks(hass).pop(key, None)
    _unsubs(hass).pop(key, None)
    if task is None:
        return
    await _persist(hass)
    _notify(hass)

    entity_id = str(task.get("target_entity_id") or "")
    action = normalize_action(task.get("action") or "")
    if not entity_id or action is None:
        return
    state = hass.states.get(entity_id)
    if state is None or state.state == "unavailable":
        _LOGGER.info(
            "Finest: skipped a scheduled switch because %s is unavailable",
            entity_id,
        )
        return
    await _guarded_call(
        hass, {**task, "target_entity_id": entity_id, "action": action}
    )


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
    to_fire: list[dict] = []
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
            if fire_at <= now:
                if now - fire_at <= OVERDUE_GRACE:
                    to_fire.append(normalized)
                dirty = True
                continue
            tasks[canonical_key] = normalized
            arm(hass, normalized)

    if dirty:
        await _persist(hass)

    for task in to_fire:
        state = hass.states.get(task["target_entity_id"])
        if state is None or state.state == "unavailable":
            continue
        await _guarded_call(hass, task, late=True)

    if to_fire:
        _notify(hass)


def async_cancel_all(hass) -> None:
    """Cancel live timers on unload; keeps persisted tasks for the next start."""
    for unsub in list(_unsubs(hass).values()):
        if callable(unsub):
            unsub()
    _unsubs(hass).clear()
