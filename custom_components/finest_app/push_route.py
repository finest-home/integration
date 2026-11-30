"""Which way an alert reaches a phone.

The relay reaches a locked phone; the app's own websocket to Home Assistant
does not. A phone can keep that socket open while the app is asleep, and a
message sent there is shown by nobody. So an alert goes to the relay first.
The socket is the fallback: for a phone that has not reported a key yet, and
for the moments the relay cannot be reached.

A message on the socket counts as delivered only once the app confirms it.
Without a confirmation Home Assistant hands it back after its window, and the
relay gets one more try; only what the relay takes then counts.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from . import local_push_delivery as localpush
from . import relay_client as frelay

_LOGGER = logging.getLogger(__name__)

#: Sends through the relay. None means it was not tried (no key, daily limit).
RemoteSend = Callable[
    [dict[str, Any], str, str, dict[str, Any] | None],
    Awaitable["frelay.RelayResult | None"],
]

#: How long Home Assistant's mobile_app waits for the app to confirm before it
#: calls the fallback (PUSH_CONFIRM_TIMEOUT).
_CONFIRM_TIMEOUT_S = 10
#: That window, the relay call after it (relay_client's 10 s) and some slack.
_SOCKET_OUTCOME_TIMEOUT_S = _CONFIRM_TIMEOUT_S + 15


async def deliver_alert(
    hass: Any,
    device_info: dict[str, Any],
    title: str,
    message: str,
    extra: dict[str, Any] | None,
    *,
    send_remote: RemoteSend,
) -> bool:
    """True when the phone has the alert: the relay took it, or the app
    confirmed it over its socket."""
    device_id = str(device_info.get("device_id") or "").strip()
    if device_info.get("logged_out"):
        return False

    channel = None
    webhook_id = localpush.mobile_app_webhook_id_for_device(hass, device_info)
    if webhook_id:
        channel = localpush.mobile_app_local_push_channel(hass, webhook_id)

    if frelay.available(hass) and frelay.device_ready(device_info):
        result = await send_remote(device_info, title, message, extra)
        if result is not None and result.delivered:
            return True
        if channel is None or result is None or not result.transient:
            return False
        _LOGGER.info(
            "Finest: the notification service could not be reached, so the "
            "notification for phone %s… goes over its connection to this home",
            device_id[:12] if device_id else "?",
        )

    relay_ready = frelay.device_ready(device_info)
    if channel is None:
        if not relay_ready:
            _LOGGER.warning(
                "Finest: notification for phone %s… not sent, because the phone "
                "has not finished setting up notifications and is not connected "
                "to this home. This is fixed the next time an up-to-date Finest "
                "app connects",
                device_id[:12] if device_id else "?",
            )
        return False

    if not relay_ready:
        # Reported, not refused: an app from before the relay has nothing
        # better. It is also what a stale row for a current phone looks like,
        # and that delivery reaches an app that is asleep.
        _LOGGER.warning(
            "Finest: notification for phone %s… goes only over its connection "
            "to this home, because the phone has not finished setting up "
            "notifications. A locked phone does not show it. This is fixed the "
            "next time an up-to-date Finest app connects",
            device_id[:12] if device_id else "?",
        )

    payload = localpush.build_notification_payload(title, message, extra)

    async def fallback_send(fallback_data: dict[str, Any]) -> bool:
        fb_title = str(fallback_data.get("title") or title).strip()
        fb_message = str(fallback_data.get("message") or message).strip()
        fb_extra = fallback_data.get("data")
        if not isinstance(fb_extra, dict):
            fb_extra = extra
        result = await send_remote(device_info, fb_title, fb_message, fb_extra)
        if result is not None and result.delivered:
            return True
        _LOGGER.warning(
            "Finest: notification for phone %s… was not delivered. The app did "
            "not confirm it over its connection to this home, and the "
            "notification service did not take it either: %s",
            device_id[:12] if device_id else "?",
            frelay.reason_text(result.reason, result.status)
            if result is not None
            else "it could not be sent there",
        )
        return False

    _LOGGER.debug(
        "Finest App: local websocket push dispatched (webhook=%s… device=%s…)",
        webhook_id[:8],
        device_id[:12] if device_id else "?",
    )
    return await _send_over_socket(channel, payload, fallback_send)


async def _send_over_socket(
    channel: Any,
    payload: dict[str, Any],
    fallback_send: Callable[[dict[str, Any]], Awaitable[bool]],
) -> bool:
    """True once the app confirmed the alert, or the relay took it after the
    app did not. An app that cannot confirm is taken at its word."""
    outcome: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
    fallback_started = False

    def settle(delivered: bool) -> None:
        if not outcome.done():
            outcome.set_result(delivered)

    async def on_no_confirm(data: dict[str, Any]) -> None:
        nonlocal fallback_started
        fallback_started = True
        settle(await fallback_send(data))

    localpush.dispatch_local_push_notification(channel, payload, on_no_confirm)
    confirm_id = payload.get("hass_confirm_id")
    if not confirm_id:
        return True
    try:
        if localpush.on_confirmed(channel, confirm_id, lambda: settle(True)):
            return await asyncio.wait_for(outcome, _SOCKET_OUTCOME_TIMEOUT_S)
        # No hook into the confirmation: HA calling no fallback within its
        # window is what a confirmation looks like.
        await asyncio.wait({outcome}, timeout=_CONFIRM_TIMEOUT_S + 1)
        if outcome.done():
            return outcome.result()
        if not fallback_started:
            return True
        return await asyncio.wait_for(outcome, _SOCKET_OUTCOME_TIMEOUT_S)
    except TimeoutError:
        return False
