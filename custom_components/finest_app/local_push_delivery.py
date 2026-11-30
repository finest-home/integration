"""Deliver Finest notifications over HA mobile_app websocket when connected."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

_LOGGER = logging.getLogger(__name__)

try:
    from homeassistant.components.mobile_app.const import (
        DATA_PUSH_CHANNEL,
        DOMAIN as MOBILE_APP_DOMAIN,
    )
    from homeassistant.components.mobile_app.push_notification import PushChannel
    from homeassistant.components.mobile_app.util import webhook_id_from_device_id
except ImportError:  # pragma: no cover - older HA without mobile_app websocket push
    MOBILE_APP_DOMAIN = "mobile_app"
    DATA_PUSH_CHANNEL = "push_channel"
    PushChannel = Any  # type: ignore[misc, assignment]

    def webhook_id_from_device_id(_hass: Any, _device_id: str) -> str | None:
        return None


def mobile_app_webhook_id_for_device(hass: Any, device_info: dict) -> str | None:
    """Resolve HA mobile_app webhook id from Finest push row metadata."""
    ha_reg = str(device_info.get("ha_registration_device_id") or "").strip()
    if not ha_reg or MOBILE_APP_DOMAIN not in hass.data:
        return None
    try:
        return webhook_id_from_device_id(hass, ha_reg)
    except Exception:
        _LOGGER.debug(
            "Finest App: could not resolve mobile_app webhook for registration %s",
            ha_reg[:12],
            exc_info=True,
        )
        return None


def mobile_app_local_push_channel(
    hass: Any, webhook_id: str
) -> PushChannel | None:
    if not webhook_id or MOBILE_APP_DOMAIN not in hass.data:
        return None
    root = hass.data.get(MOBILE_APP_DOMAIN)
    if not isinstance(root, dict):
        return None
    channels = root.get(DATA_PUSH_CHANNEL)
    if not isinstance(channels, dict):
        return None
    channel = channels.get(webhook_id)
    return channel if channel is not None else None


def build_notification_payload(
    title: str, message: str, extra: dict | None
) -> dict[str, Any]:
    payload: dict[str, Any] = {"message": message}
    if title:
        payload["title"] = title
    if extra:
        payload["data"] = dict(extra)
    return payload


def dispatch_local_push_notification(
    channel: PushChannel,
    payload: dict[str, Any],
    fallback_send: Callable[[dict[str, Any]], Awaitable[Any]],
) -> None:
    """Mirror HA Companion: local websocket first, remote push on confirm timeout.

    A channel that supports confirmation puts ``hass_confirm_id`` into
    ``payload``; one that does not leaves it out and never calls the fallback.
    """
    channel.async_send_notification(payload, fallback_send)


def on_confirmed(
    channel: PushChannel, confirm_id: str, callback: Callable[[], None]
) -> bool:
    """Call ``callback`` when the app confirms ``confirm_id``.

    HA's PushChannel offers no hook for a confirmation. All it does on one is
    cancel the fallback timer it stored under ``pending_confirms``, so this
    wraps that cancel. False when the channel does not have that shape.
    """
    pending = getattr(channel, "pending_confirms", None)
    entry = pending.get(confirm_id) if isinstance(pending, dict) else None
    cancel = entry.get("unsub_scheduled_push_failed") if isinstance(entry, dict) else None
    if not callable(cancel):
        return False

    def confirmed() -> None:
        cancel()
        callback()

    entry["unsub_scheduled_push_failed"] = confirmed
    return True
