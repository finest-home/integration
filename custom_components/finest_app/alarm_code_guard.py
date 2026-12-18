"""Wrong alarm codes: a lockout per person and panel, and a push to the owners.

The household PIN is one shared Alarmo user, 4-8 digits, and Alarmo refused a
wrong code with nothing more than a log line. Home Assistant has no rate limit
on service calls, so any member who controls the panel could try every code
through ``alarm_control_panel.alarm_disarm`` in minutes (UNREAD-2).

The vendored Alarmo asks this guard around every code it checks (a ``FINEST
PATCH`` in ``alarm_control_panel._validate_code``): :meth:`CodeGuard.begin`
before the bcrypt check and :meth:`CodeGuard.finish` after it. ``begin``
refuses once the caller's wrong codes in the last :data:`WINDOW_SECONDS`, plus
the checks of theirs still in flight, reach :data:`MAX_FAILURES`. Counting the
checks in flight is what stops a burst: Home Assistant runs every call of one
WebSocket frame before the first bcrypt check returns, so counting failures
only afterwards let thousands of guesses through (FIX-REVIEW-2-INTEGRATION-2).
The fifth wrong code locks that caller out of that panel for
:data:`LOCKOUT_SECONDS`, the right code included, and the owners and co-owners
get a push.

Counted per calling user (the service call's context), so one member cannot
lock the household out of disarming; calls with no code never reach the guard
(FIX-REVIEW-2-INTEGRATION-6). Finest's own PIN-free paths (``skip_code``) are
not affected.

Each lockout is longer than the one before (SEC-69): ten minutes, an hour,
then a day, per person and panel. A flat ten minutes was five guesses every
ten minutes for ever, about 720 a day, which walks a four-digit PIN in two
weeks; now it is fifteen on the first day and five a day after that. Entering
the right code, or a week without a lockout, starts the person again at ten
minutes. Lockouts and how many a person has had are saved, so a restart or a
power cut does not hand the guesses back; the wrong codes short of a lockout
(at most four) are not.

There is no cap for a panel across callers: it would let one member lock the
whole household out of PIN entry, which is what counting per caller avoids.
"""

from __future__ import annotations

from collections import defaultdict, deque
import logging
import time
from typing import Any, Callable

from homeassistant.core import callback

from . import ws_auth

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"

#: The ``hass.data`` key the vendored Alarmo reads (keep in step with
#: ``tool/vendor_alarmo.py`` ``CODE_LOCKOUT_GUARD``).
GUARD_KEY = "finest_app_alarm_code_guard"

MAX_FAILURES = 5
WINDOW_SECONDS = 10 * 60
#: How long each lockout in a row lasts; the last one repeats.
LOCKOUT_STEPS = (10 * 60, 60 * 60, 24 * 60 * 60)
#: The first lockout's length (what the push and the log name by default).
LOCKOUT_SECONDS = LOCKOUT_STEPS[0]
#: A person with no lockout for this long starts again at the first step.
STRIKE_MEMORY_SECONDS = 7 * 24 * 60 * 60

STORAGE_KEY = "finest/alarm_code_guard"
STORAGE_VERSION = 1


def _key(entity_id: Any, user_id: Any) -> tuple[str, str]:
    return str(entity_id or ""), str(user_id or "")


class CodeGuard:
    """Wrong-code counts, checks in flight and lockouts per (panel, caller)."""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        on_lockout: Callable[[str, str], None] | None = None,
    ) -> None:
        self._clock = clock
        self._on_lockout = on_lockout
        #: Called when what :meth:`snapshot` returns has changed.
        self.on_change: Callable[[], None] | None = None
        self._failures: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self._in_flight: dict[tuple[str, str], int] = defaultdict(int)
        self._locked_until: dict[tuple[str, str], float] = {}
        #: Lockouts in a row, and when the last one began.
        self._strikes: dict[tuple[str, str], int] = {}
        self._last_lockout: dict[tuple[str, str], float] = {}
        self._last_duration: dict[tuple[str, str], int] = {}

    def _changed(self) -> None:
        if self.on_change is not None:
            self.on_change()

    def _live_strikes(self, key: tuple[str, str]) -> int:
        last = self._last_lockout.get(key)
        if last is None or self._clock() - last > STRIKE_MEMORY_SECONDS:
            self._strikes.pop(key, None)
            self._last_lockout.pop(key, None)
            return 0
        return self._strikes.get(key, 0)

    def lockout_seconds(self, entity_id: str, user_id: str | None = None) -> int:
        """How long the lockout this person is under, or last had, lasts."""
        return self._last_duration.get(_key(entity_id, user_id), LOCKOUT_SECONDS)

    def snapshot(self, wall_now: float | None = None) -> dict[str, Any]:
        """What survives a restart, in wall-clock time."""
        wall = time.time() if wall_now is None else wall_now
        now = self._clock()
        rows = []
        for key in set(self._locked_until) | set(self._strikes):
            strikes = self._live_strikes(key)
            until = self._locked_until.get(key, 0.0)
            if strikes <= 0 and until <= now:
                continue
            rows.append(
                {
                    "entity_id": key[0],
                    "user_id": key[1],
                    "strikes": strikes,
                    "locked_until": wall + (until - now) if until > now else 0.0,
                    "last_lockout": wall - (now - self._last_lockout.get(key, now)),
                    "duration": self._last_duration.get(key, LOCKOUT_SECONDS),
                }
            )
        return {"lockouts": rows}

    def restore(self, data: Any, wall_now: float | None = None) -> None:
        """Take up what :meth:`snapshot` saved. Never shorter than what this
        guard already holds; never longer than the longest step, whatever the
        clock did while the home was off."""
        rows = data.get("lockouts") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            return
        wall = time.time() if wall_now is None else wall_now
        now = self._clock()
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                key = _key(row.get("entity_id"), row.get("user_id"))
                strikes = max(0, min(int(row.get("strikes") or 0), 1000))
                last_ago = max(0.0, wall - float(row.get("last_lockout") or 0))
                remaining = float(row.get("locked_until") or 0) - wall
                duration = int(row.get("duration") or LOCKOUT_SECONDS)
            except (TypeError, ValueError):
                continue
            if not key[0]:
                continue
            if strikes and last_ago <= STRIKE_MEMORY_SECONDS:
                self._strikes[key] = max(strikes, self._strikes.get(key, 0))
                self._last_lockout[key] = now - last_ago
                self._last_duration[key] = max(LOCKOUT_STEPS[0], min(duration, LOCKOUT_STEPS[-1]))
            if remaining > 0:
                until = now + min(remaining, LOCKOUT_STEPS[-1])
                self._locked_until[key] = max(until, self._locked_until.get(key, 0.0))

    def locked(self, entity_id: str, user_id: str | None = None) -> bool:
        key = _key(entity_id, user_id)
        until = self._locked_until.get(key)
        if until is None:
            return False
        if self._clock() < until:
            return True
        del self._locked_until[key]
        return False

    def _recent_failures(self, key: tuple[str, str]) -> deque[float]:
        window = self._failures[key]
        now = self._clock()
        while window and now - window[0] > WINDOW_SECONDS:
            window.popleft()
        return window

    def begin(self, entity_id: str, user_id: str | None = None) -> bool:
        """Before a code is checked: False refuses it unchecked."""
        key = _key(entity_id, user_id)
        if self.locked(*key):
            return False
        if len(self._recent_failures(key)) + self._in_flight[key] >= MAX_FAILURES:
            return False
        self._in_flight[key] += 1
        return True

    def finish(self, entity_id: str, user_id: str | None = None, *, user_found: bool) -> None:
        """After a check :meth:`begin` let through; a wrong code is counted."""
        key = _key(entity_id, user_id)
        self._in_flight[key] = max(0, self._in_flight[key] - 1)
        if user_found:
            # They know the code: the next lockout, if any, is a first one.
            if self._strikes.pop(key, None) is not None:
                self._last_lockout.pop(key, None)
                self._last_duration.pop(key, None)
                self._changed()
            return
        window = self._recent_failures(key)
        window.append(self._clock())
        if len(window) < MAX_FAILURES:
            return
        window.clear()
        strikes = self._live_strikes(key) + 1
        duration = LOCKOUT_STEPS[min(strikes, len(LOCKOUT_STEPS)) - 1]
        now = self._clock()
        self._strikes[key] = strikes
        self._last_lockout[key] = now
        self._last_duration[key] = duration
        self._locked_until[key] = now + duration
        _LOGGER.warning(
            "Finest alarm: %d wrong PINs on %s; PIN entry is locked for that "
            "person for %s",
            MAX_FAILURES,
            key[0],
            _duration_text(duration),
        )
        self._changed()
        if self._on_lockout is not None:
            self._on_lockout(*key)


def _duration_text(seconds: int) -> str:
    if seconds >= 24 * 3600:
        days = seconds // (24 * 3600)
        return "a day" if days == 1 else f"{days} days"
    if seconds >= 3600:
        hours = seconds // 3600
        return "an hour" if hours == 1 else f"{hours} hours"
    return f"{max(1, seconds // 60)} minutes"


async def lockout_message(
    hass, entity_id: str, user_id: str = "", *, seconds: int | None = None
) -> str:
    state = hass.states.get(entity_id) if entity_id else None
    panel = ""
    if state is not None:
        panel = str(state.attributes.get("friendly_name") or "").strip()
    who = ""
    if user_id:
        try:
            user = await hass.auth.async_get_user(user_id)
            who = str(getattr(user, "name", "") or "").strip()
        except Exception:  # noqa: BLE001 - the push goes out without the name
            who = ""
    where = f" on {panel}" if panel else ""
    by = f" by {who}" if who else ""
    how_long = _duration_text(LOCKOUT_SECONDS if seconds is None else int(seconds))
    return (
        f"A wrong alarm PIN was entered {MAX_FAILURES} times{where}{by}. "
        f"Their PIN entry is locked for {how_long}."
    )


async def async_notify_owners(
    hass,
    entity_id: str,
    user_id: str = "",
    *,
    send: Callable[..., Any] | None = None,
    seconds: int | None = None,
    message: str = "",
    tag: str = "finest_alarm_code_lockout",
) -> int:
    """Push the lockout, or ``message``, to every ready device of an owner or
    co-owner; returns how many took it."""
    try:
        if send is None:
            from . import _send_push_to_device_info as send  # noqa: PLC0415

        data = await ws_auth._load_config_store(hass)
        owners = {
            ws_auth._norm_username(u)
            for u in (
                ws_auth._owner_usernames_from_data(data, hass)
                + ws_auth._co_owner_usernames_from_data(data, hass)
            )
        }
        owners.discard("")
        tokens = hass.data.get(DOMAIN, {}).get("push_tokens") or {}
        if not owners or not isinstance(tokens, dict):
            return 0
        message = message or await lockout_message(hass, entity_id, user_id, seconds=seconds)
        sent = 0
        for device in list(tokens.values()):
            if not isinstance(device, dict) or device.get("logged_out"):
                continue
            if ws_auth._norm_username(str(device.get("username") or "")) not in owners:
                continue
            try:
                if await send(
                    hass,
                    device,
                    "Alarm",
                    message,
                    {"tag": tag},
                ):
                    sent += 1
            except Exception:  # noqa: BLE001 - one phone must not stop the rest
                _LOGGER.exception("Finest alarm: could not tell one owner's phone")
        return sent
    except Exception:  # noqa: BLE001 - the lockout holds whether or not the push goes
        _LOGGER.exception("Finest alarm: could not tell the owners about wrong PINs")
        return 0


@callback
def async_setup(hass, guard: CodeGuard | None = None) -> Callable[[], None]:
    """Install the guard the vendored Alarmo asks; returns the undo."""

    @callback
    def _on_lockout(entity_id: str, user_id: str) -> None:
        current = hass.data.get(GUARD_KEY)
        seconds = (
            current.lockout_seconds(entity_id, user_id)
            if isinstance(current, CodeGuard)
            else None
        )
        hass.async_create_task(
            async_notify_owners(hass, entity_id, user_id, seconds=seconds)
        )

    guard = guard or CodeGuard(on_lockout=_on_lockout)
    hass.data[GUARD_KEY] = guard
    _async_keep(hass, guard)

    @callback
    def _undo() -> None:
        if hass.data.get(GUARD_KEY) is guard:
            hass.data.pop(GUARD_KEY, None)
        guard.on_change = None

    return _undo


def _async_keep(hass, guard: CodeGuard) -> None:
    """Load the saved lockouts into ``guard`` and save them when they change.

    Without storage (a test's bare hass) the guard works as before, in memory.
    """
    try:
        from homeassistant.helpers.storage import Store  # noqa: PLC0415

        store = Store(hass, STORAGE_VERSION, STORAGE_KEY, private=True)
    except Exception:  # noqa: BLE001 - the guard still counts, it just forgets on restart
        _LOGGER.debug("Finest alarm: wrong-PIN lockouts are kept in memory only", exc_info=True)
        return

    async def _load() -> None:
        try:
            guard.restore(await store.async_load())
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Finest alarm: could not read the saved wrong-PIN lockouts")

    async def _save() -> None:
        try:
            await store.async_save(guard.snapshot())
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Finest alarm: could not save the wrong-PIN lockouts")

    def _changed() -> None:
        hass.async_create_task(_save())

    guard.on_change = _changed
    hass.async_create_task(_load())
