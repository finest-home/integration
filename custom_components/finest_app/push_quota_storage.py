"""Per-device daily push notification quota (Companion-style 500/day).

Counts successful user-visible push deliveries only. Silent access-control
pushes are exempt at the call site.

Storage: ``finest/push_quota`` → ``{ "devices": { "<device_id>": { "daily": { "YYYY-MM-DD": n } } } }``
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any

from homeassistant.helpers.storage import Store

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"

STORAGE_SUBDIR_FINEST = "finest"
STORAGE_KEY_PUSH_QUOTA = f"{STORAGE_SUBDIR_FINEST}/push_quota"
STORAGE_VERSION = 1

DAILY_LIMIT = 500

#: Pushes a signed-in member may send one phone a day through its
#: ``notify.<phone>`` service. They are counted apart and never use the
#: household's allowance: a member could otherwise spend all 500 and the
#: doorbell, alarm warnings and every automation went quiet until midnight
#: (WS-INIT-A-3).
MEMBER_DAILY_LIMIT = 50
HISTORY_DAYS = 30

_STORE_KEY = "push_quota_store"
_MEM_KEY = "push_quota"


def _store(hass) -> Store:
    root = hass.data.setdefault(DOMAIN, {})
    store = root.get(_STORE_KEY)
    if store is None:
        store = Store(hass, STORAGE_VERSION, STORAGE_KEY_PUSH_QUOTA)
        root[_STORE_KEY] = store
    return store


def _devices(hass) -> dict[str, dict]:
    root = hass.data.setdefault(DOMAIN, {}).setdefault(_MEM_KEY, {})
    devices = root.setdefault("devices", {})
    if not isinstance(devices, dict):
        devices = {}
        root["devices"] = devices
    return devices


def _norm_device_id(device_id: str) -> str:
    return str(device_id or "").strip().lower()


def _today_utc() -> date:
    return datetime.now(timezone.utc).date()


def _date_key(day: date) -> str:
    return day.isoformat()


def _parse_date_key(raw: str) -> date | None:
    try:
        return date.fromisoformat(str(raw or "").strip())
    except ValueError:
        return None


def _prune_daily(daily: dict[str, Any], *, today: date) -> dict[str, int]:
    """Keep at most ``HISTORY_DAYS`` calendar days ending on ``today``."""
    if not isinstance(daily, dict):
        return {}
    cutoff = today - timedelta(days=HISTORY_DAYS - 1)
    out: dict[str, int] = {}
    for key, raw_count in daily.items():
        day = _parse_date_key(str(key))
        if day is None or day < cutoff or day > today:
            continue
        try:
            count = int(raw_count)
        except (TypeError, ValueError):
            count = 0
        if count > 0:
            out[_date_key(day)] = count
    return out


def _device_daily(hass, device_id: str, bucket: str = "daily") -> dict[str, int]:
    did = _norm_device_id(device_id)
    if not did:
        return {}
    row = _devices(hass).get(did)
    if not isinstance(row, dict):
        return {}
    daily = row.get(bucket)
    if not isinstance(daily, dict):
        return {}
    return _prune_daily(daily, today=_today_utc())


def _today_count(hass, device_id: str) -> int:
    daily = _device_daily(hass, device_id)
    return int(daily.get(_date_key(_today_utc()), 0))


async def async_load(hass) -> None:
    """Load quota counters from disk into ``hass.data``."""
    raw = await _store(hass).async_load() or {}
    devices = raw.get("devices") if isinstance(raw, dict) else {}
    if not isinstance(devices, dict):
        devices = {}
    today = _today_utc()
    cleaned: dict[str, dict] = {}
    for device_id, row in devices.items():
        did = _norm_device_id(device_id)
        if not did or not isinstance(row, dict):
            continue
        daily = _prune_daily(row.get("daily"), today=today)
        member_daily = _prune_daily(row.get("member_daily"), today=today)
        kept: dict[str, dict] = {}
        if daily:
            kept["daily"] = daily
        if member_daily:
            kept["member_daily"] = member_daily
        if kept:
            cleaned[did] = kept
    hass.data.setdefault(DOMAIN, {})[_MEM_KEY] = {"devices": cleaned}


async def _persist(hass) -> None:
    await _store(hass).async_save({"devices": _devices(hass)})


async def can_deliver(hass, device_id: str) -> bool:
    """Return True when the device is under the daily push limit."""
    return _today_count(hass, device_id) < DAILY_LIMIT


async def record_delivery(hass, device_id: str, bucket: str = "daily") -> int:
    """Increment today's counter after a successful push. Returns the new count."""
    did = _norm_device_id(device_id)
    if not did:
        return 0
    today = _today_utc()
    key = _date_key(today)
    devices = _devices(hass)
    row = devices.setdefault(did, {"daily": {}})
    daily = row.setdefault(bucket, {})
    if not isinstance(daily, dict):
        daily = {}
        row[bucket] = daily
    daily = _prune_daily(daily, today=today)
    count = int(daily.get(key, 0)) + 1
    daily[key] = count
    row[bucket] = daily
    devices[did] = row
    await _persist(hass)
    return count


async def can_deliver_member(hass, device_id: str) -> bool:
    """Whether a member's own push to this phone is under MEMBER_DAILY_LIMIT."""
    daily = _device_daily(hass, device_id, "member_daily")
    return int(daily.get(_date_key(_today_utc()), 0)) < MEMBER_DAILY_LIMIT


async def record_member_delivery(hass, device_id: str) -> int:
    return await record_delivery(hass, device_id, "member_daily")


def device_view(hass, device_id: str) -> dict[str, Any]:
    """Quota snapshot for one device, including a 30-day daily history."""
    today = _today_utc()
    daily = _device_daily(hass, device_id)
    today_count = int(daily.get(_date_key(today), 0))
    history: list[dict[str, Any]] = []
    for offset in range(HISTORY_DAYS - 1, -1, -1):
        day = today - timedelta(days=offset)
        key = _date_key(day)
        history.append(
            {
                "date": key,
                "count": int(daily.get(key, 0)),
            }
        )
    return {
        "daily_limit": DAILY_LIMIT,
        "today_date": _date_key(today),
        "today_count": today_count,
        "remaining_today": max(0, DAILY_LIMIT - today_count),
        "quota_exceeded": today_count >= DAILY_LIMIT,
        "history_days": HISTORY_DAYS,
        "history": history,
    }
