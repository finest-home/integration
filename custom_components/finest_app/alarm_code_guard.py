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
not affected. Counts live in memory: a Home Assistant restart clears them, and
only an administrator can restart Home Assistant.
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
LOCKOUT_SECONDS = 10 * 60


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
        self._failures: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self._in_flight: dict[tuple[str, str], int] = defaultdict(int)
        self._locked_until: dict[tuple[str, str], float] = {}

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
            return
        window = self._recent_failures(key)
        window.append(self._clock())
        if len(window) < MAX_FAILURES:
            return
        window.clear()
        self._locked_until[key] = self._clock() + LOCKOUT_SECONDS
        _LOGGER.warning(
            "Finest alarm: %d wrong PINs on %s; PIN entry is locked for that "
            "person for %d minutes",
            MAX_FAILURES,
            key[0],
            LOCKOUT_SECONDS // 60,
        )
        if self._on_lockout is not None:
            self._on_lockout(*key)


async def lockout_message(hass, entity_id: str, user_id: str = "") -> str:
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
    minutes = LOCKOUT_SECONDS // 60
    return (
        f"A wrong alarm PIN was entered {MAX_FAILURES} times{where}{by}. "
        f"Their PIN entry is locked for {minutes} minutes."
    )


async def async_notify_owners(
    hass, entity_id: str, user_id: str = "", *, send: Callable[..., Any] | None = None
) -> int:
    """Push the lockout to every ready device of an owner or co-owner;
    returns how many took it."""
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
        message = await lockout_message(hass, entity_id, user_id)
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
                    {"tag": "finest_alarm_code_lockout"},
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
        hass.async_create_task(async_notify_owners(hass, entity_id, user_id))

    guard = guard or CodeGuard(on_lockout=_on_lockout)
    hass.data[GUARD_KEY] = guard

    @callback
    def _undo() -> None:
        if hass.data.get(GUARD_KEY) is guard:
            hass.data.pop(GUARD_KEY, None)

    return _undo
