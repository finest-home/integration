"""Read Home Assistant Core Backup integration status for stats reporting."""

from __future__ import annotations

import logging
from datetime import datetime, time, timezone
from typing import Any

_LOGGER = logging.getLogger(__name__)

_LOCAL_AGENT_IDS = frozenset({"hassio.local", "backup.local"})
_LOCAL_AGENT_SUFFIXES = (".local",)
_BACKUP_KINDS = ("automatic", "update", "manual")


def _as_iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    text = str(value).strip()
    return text or None


def _enum_value(value: Any) -> str:
    if value is None:
        return ""
    return str(getattr(value, "value", value) or "").strip().lower()


def _agent_ids_from_config(data: Any) -> list[str]:
    create_backup = getattr(data, "create_backup", None)
    raw = getattr(create_backup, "agent_ids", None) if create_backup is not None else None
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        agent_id = str(item or "").strip()
        if not agent_id or agent_id in seen:
            continue
        seen.add(agent_id)
        out.append(agent_id)
    return out


def _is_local_agent(agent_id: str) -> bool:
    aid = str(agent_id or "").strip().lower()
    if not aid:
        return False
    if aid in _LOCAL_AGENT_IDS:
        return True
    return any(aid.endswith(suffix) for suffix in _LOCAL_AGENT_SUFFIXES)


def _failed_event_snapshot(event: Any) -> dict[str, Any] | None:
    if event is None:
        return None
    state = _enum_value(getattr(event, "state", None) or getattr(event, "event_type", None))
    reason = str(
        getattr(event, "reason", None)
        or getattr(event, "failed_reason", None)
        or ""
    ).strip()
    stage = _enum_value(getattr(event, "stage", None))
    out: dict[str, Any] = {"state": state or None}
    if reason:
        out["reason"] = reason
    if stage:
        out["stage"] = stage
    return out


def _backup_kind(backup: Any) -> str:
    """Classify a ManagerBackup as automatic / update / manual."""
    meta = getattr(backup, "extra_metadata", None)
    if not isinstance(meta, dict):
        meta = {}
    for key in meta:
        key_l = str(key or "").strip().lower()
        if key_l.startswith("supervisor.") and "update" in key_l:
            return "update"
    was_auto = getattr(backup, "with_automatic_settings", None)
    if was_auto is True:
        return "automatic"
    return "manual"


def _backup_size_bytes(backup: Any) -> int:
    """Prefer the largest per-agent size (same payload stored on multiple agents)."""
    agents = getattr(backup, "agents", None)
    sizes: list[int] = []
    if isinstance(agents, dict):
        for status in agents.values():
            try:
                sizes.append(int(getattr(status, "size", 0) or 0))
            except (TypeError, ValueError):
                continue
    if sizes:
        return max(sizes)
    try:
        return int(getattr(backup, "size", 0) or 0)
    except (TypeError, ValueError):
        return 0


def summarize_backup_inventory(backups: dict[str, Any] | None) -> dict[str, Any]:
    """Aggregate stored HA backups by kind with counts and byte totals."""
    buckets = {
        kind: {"count": 0, "total_bytes": 0} for kind in _BACKUP_KINDS
    }
    total_count = 0
    total_bytes = 0
    if isinstance(backups, dict):
        for backup in backups.values():
            kind = _backup_kind(backup)
            if kind not in buckets:
                kind = "manual"
            size = max(0, _backup_size_bytes(backup))
            buckets[kind]["count"] += 1
            buckets[kind]["total_bytes"] += size
            total_count += 1
            total_bytes += size
    return {
        "automatic": buckets["automatic"],
        "update": buckets["update"],
        "manual": buckets["manual"],
        "total": {"count": total_count, "total_bytes": total_bytes},
    }


def _schedule_days(schedule: Any) -> list[str]:
    raw = getattr(schedule, "days", None)
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    for day in raw:
        value = _enum_value(day) or str(day or "").strip().lower()
        if value:
            out.append(value)
    return out


def _schedule_time(schedule: Any) -> str | None:
    value = getattr(schedule, "time", None)
    if value is None:
        return None
    if isinstance(value, time):
        return value.strftime("%H:%M")
    text = str(value).strip()
    if not text:
        return None
    # Prefer HH:MM for display when seconds are zero.
    if len(text) >= 8 and text[2] == ":" and text.endswith(":00"):
        return text[:5]
    if len(text) >= 5 and text[2] == ":":
        return text[:5]
    return text


def summarize_backup_cycle(data: Any) -> dict[str, Any]:
    """Serialize automatic-backup cycle settings (schedule + retention)."""
    schedule = getattr(data, "schedule", None)
    retention = getattr(data, "retention", None)
    recurrence = _enum_value(getattr(schedule, "recurrence", None)) or "never"
    return {
        "recurrence": recurrence,
        "days": _schedule_days(schedule) if schedule is not None else [],
        "time": _schedule_time(schedule) if schedule is not None else None,
        "time_mode": "custom" if (schedule is not None and getattr(schedule, "time", None) is not None) else "system_optimal",
        "retention_copies": getattr(retention, "copies", None) if retention is not None else None,
        "retention_days": getattr(retention, "days", None) if retention is not None else None,
        "next_automatic_backup": (
            _as_iso(getattr(schedule, "next_automatic_backup", None))
            if schedule is not None
            else None
        ),
    }


def summarize_ha_backup_manager(
    manager: Any,
    *,
    backups: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a serializable snapshot from a BackupManager instance."""
    config = getattr(manager, "config", None)
    data = getattr(config, "data", None)
    if data is None:
        return {
            "available": True,
            "enabled": False,
            "inventory": summarize_backup_inventory({}),
            "cycle": {
                "recurrence": "never",
                "days": [],
                "time": None,
                "time_mode": "system_optimal",
                "retention_copies": None,
                "retention_days": None,
                "next_automatic_backup": None,
            },
        }

    schedule = getattr(data, "schedule", None)
    recurrence = _enum_value(getattr(schedule, "recurrence", None)) or "never"
    enabled = recurrence not in ("", "never")

    agent_ids = _agent_ids_from_config(data)
    local_agent_ids = [a for a in agent_ids if _is_local_agent(a)]
    cloud_agent_ids = [a for a in agent_ids if not _is_local_agent(a)]

    next_automatic = None
    if schedule is not None:
        next_automatic = _as_iso(getattr(schedule, "next_automatic_backup", None))

    last_completed = _as_iso(getattr(data, "last_completed_automatic_backup", None))
    last_attempted = _as_iso(getattr(data, "last_attempted_automatic_backup", None))
    last_event = _failed_event_snapshot(getattr(manager, "last_action_event", None))

    failed = False
    fail_reason = ""
    if last_event and str(last_event.get("state") or "") == "failed":
        failed = True
        fail_reason = str(last_event.get("reason") or "").strip()
    elif last_attempted and (
        not last_completed or str(last_attempted) > str(last_completed)
    ):
        failed = True
        fail_reason = fail_reason or "last automatic backup attempt did not complete"

    return {
        "available": True,
        "enabled": enabled,
        "local_enabled": bool(
            enabled and (bool(local_agent_ids) if agent_ids else True)
        ),
        # Cloud destination is reported but admin UI still shows TBD by product choice.
        "cloud_enabled": bool(enabled and cloud_agent_ids),
        "recurrence": recurrence,
        "agent_ids": agent_ids,
        "local_agent_ids": local_agent_ids,
        "cloud_agent_ids": cloud_agent_ids,
        "last_completed_automatic_backup": last_completed,
        "last_attempted_automatic_backup": last_attempted,
        "next_automatic_backup": next_automatic,
        "manager_state": _enum_value(getattr(manager, "state", None)) or None,
        "last_event": last_event,
        "failed": failed,
        "fail_reason": fail_reason or None,
        "automatic_backups_configured": bool(
            getattr(data, "automatic_backups_configured", False)
        ),
        "inventory": summarize_backup_inventory(backups),
        "cycle": summarize_backup_cycle(data),
    }


async def collect_ha_backup_status(hass) -> dict[str, Any]:
    """Return HA Core backup status, or ``available: false`` when unavailable."""
    try:
        from homeassistant.components.backup import async_get_manager
    except Exception:
        _LOGGER.debug("Finest stats: backup component import unavailable", exc_info=True)
        return {"available": False}

    try:
        manager = async_get_manager(hass)
    except Exception:
        _LOGGER.debug("Finest stats: backup manager unavailable", exc_info=True)
        return {"available": False}

    backups: dict[str, Any] | None = None
    try:
        result = await manager.async_get_backups()
        if isinstance(result, tuple) and result:
            maybe_backups = result[0]
            if isinstance(maybe_backups, dict):
                backups = maybe_backups
    except Exception:
        _LOGGER.debug("Finest stats: could not list HA backups", exc_info=True)

    try:
        return summarize_ha_backup_manager(manager, backups=backups)
    except Exception:
        _LOGGER.debug("Finest stats: backup status summarize failed", exc_info=True)
        return {"available": False}
