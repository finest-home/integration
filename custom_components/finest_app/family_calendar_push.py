"""Silent "the family calendar changed" pushes, so phone mirrors stay current.

Phones that mirror the calendar into Apple or Google Calendar
(``docs/family-calendar.md``, "Phone calendars") need to hear about changes
while the app is closed. After a change this module waits
:data:`DEBOUNCE_SECONDS` — so a burst of edits, or a split that writes two
events, costs one push — then sends one background push to every registered
device of every member allowed to see the calendar.

The push carries no event content, only ``{"type": "family_calendar_changed"}``:
the phone then asks ``finest_app/calendar_list`` with ``changed_since`` over
its own authenticated connection, where the view permission is checked again.
It leaves through the same relay path as the silent
``invite_permissions_update`` push (``__init__.py`` ``_push_notifier``).
"""

from __future__ import annotations

import logging

from homeassistant.core import callback
from homeassistant.helpers.event import async_call_later

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"

DEBOUNCE_SECONDS = 30
PUSH_TYPE = "family_calendar_changed"
#: Later pushes replace an undelivered earlier one on the phone.
COLLAPSE_ID = "finest_family_calendar"
PUSH_TTL_SECONDS = 6 * 3600

_UNSUB_KEY = "family_calendar_push_unsub"


@callback
def async_schedule_change_push(hass) -> None:
    """Send one push :data:`DEBOUNCE_SECONDS` after the first change of a
    burst; later changes inside the window ride along."""
    root = hass.data.setdefault(DOMAIN, {})
    if root.get(_UNSUB_KEY) is not None:
        return

    @callback
    def _fire(_now) -> None:
        root.pop(_UNSUB_KEY, None)
        hass.async_create_task(async_send_change_push(hass))

    root[_UNSUB_KEY] = async_call_later(hass, DEBOUNCE_SECONDS, _fire)


@callback
def async_cancel(hass) -> None:
    unsub = hass.data.get(DOMAIN, {}).pop(_UNSUB_KEY, None)
    if callable(unsub):
        unsub()


def _norm(value) -> str:
    return str(value or "").strip().lower()


async def async_send_change_push(hass) -> int:
    """Push to every eligible device now; returns how many the relay took."""
    from . import permissions as fperm  # noqa: PLC0415
    from . import relay_client as frelay  # noqa: PLC0415

    try:
        if not frelay.available(hass):
            return 0
        tokens = hass.data.get(DOMAIN, {}).get("push_tokens") or {}
        if not isinstance(tokens, dict):
            return 0
        allowed: dict[str, bool] = {}
        sent = 0
        for device in list(tokens.values()):
            if not isinstance(device, dict):
                continue
            username = _norm(device.get("username"))
            if not username or device.get("logged_out"):
                continue
            if not frelay.device_ready(device):
                continue
            if username not in allowed:
                allowed[username] = await fperm.async_username_allowed(
                    hass, username, fperm.PERMISSION_CALENDAR_VIEW
                )
            if not allowed[username]:
                continue
            try:
                result = await frelay.async_send(
                    hass,
                    device,
                    "",
                    "",
                    {
                        "type": PUSH_TYPE,
                        "silent": True,
                        "push": {"content-available": 1},
                    },
                    kind="background",
                    urgency="normal",
                    ttl=PUSH_TTL_SECONDS,
                    collapse_id=COLLAPSE_ID,
                )
            except Exception:  # noqa: BLE001 - one phone must not stop the rest
                _LOGGER.exception("Finest calendar: could not nudge one phone")
                continue
            if getattr(result, "delivered", True):
                sent += 1
        return sent
    except Exception:  # noqa: BLE001 - a failed nudge must not break saving
        _LOGGER.exception("Finest calendar: could not tell phones about a change")
        return 0
