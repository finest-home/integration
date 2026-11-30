"""Normalization and migration helpers for device-grouped related entities."""

from __future__ import annotations

from typing import Any, Iterable


CONF_RELATED_PRIMARY_ENTITY_BY_DEVICE_ID = (
    "related_primary_entity_by_device_id"
)

_PRIMARY_DOMAIN_PRIORITY = {
    "cover": 0,
    "light": 1,
    "climate": 2,
    "alarm_control_panel": 3,
    "lock": 4,
    "fan": 5,
    "media_player": 6,
    "camera": 7,
    "switch": 8,
    "input_boolean": 9,
    "binary_sensor": 20,
    "sensor": 21,
    # Keep identify/update/config entities from stealing "default card".
    "update": 40,
    "button": 40,
    "event": 40,
    "select": 40,
    "number": 40,
    "text": 40,
}

_DIAGNOSTIC_DEVICE_CLASSES = {
    "battery",
    "current",
    "data_rate",
    "distance",
    "duration",
    "energy",
    "frequency",
    "power",
    "signal_strength",
    "timestamp",
    "voltage",
}


def normalize_primary_entity_map(raw: Any) -> dict[str, str]:
    """Return non-empty device ids mapped to valid normalized entity ids."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for raw_device_id, raw_entity_id in raw.items():
        device_id = str(raw_device_id or "").strip()
        entity_id = str(raw_entity_id or "").strip().lower()
        if not device_id or "." not in entity_id:
            continue
        domain, object_id = entity_id.split(".", 1)
        if not domain or not object_id:
            continue
        out[device_id] = entity_id
    return out


def normalize_attribute_member_ids(raw: Any) -> list[str]:
    """Normalize group/light-group member ids from a state attribute value."""
    out: list[str] = []
    seen: set[str] = set()

    def _add(value: Any) -> None:
        member = str(value or "").strip().lower()
        if not member or "." not in member or member in seen:
            return
        seen.add(member)
        out.append(member)

    if isinstance(raw, (list, tuple, set)):
        for item in raw:
            _add(item)
    elif isinstance(raw, str):
        for token in raw.split(","):
            _add(token)
    return out


def attach_aggregates_to_device_entities(
    selected_by_device_id: dict[str, list[str]],
    *,
    aggregate_members_by_id: dict[str, Iterable[str]],
    member_device_id_by_entity_id: dict[str, str],
) -> dict[str, list[str]]:
    """Attach allowlisted aggregates onto devices that own their members.

    Aggregates (e.g. light groups) often have no registry device_id. Without
    this step, choosing one as a device primary is rejected on save.
    """
    out: dict[str, list[str]] = {
        str(device_id): [str(eid).strip().lower() for eid in entity_ids]
        for device_id, entity_ids in selected_by_device_id.items()
        if str(device_id or "").strip()
    }
    selected_aggregates = {
        str(aggregate_id).strip().lower(): normalize_attribute_member_ids(members)
        for aggregate_id, members in aggregate_members_by_id.items()
        if str(aggregate_id or "").strip()
    }
    for aggregate_id, members in sorted(selected_aggregates.items()):
        if not members:
            continue
        target_devices: set[str] = set()
        for member_id in members:
            device_id = str(
                member_device_id_by_entity_id.get(member_id) or ""
            ).strip()
            if device_id:
                target_devices.add(device_id)
        for device_id in sorted(target_devices):
            ids = out.get(device_id)
            if ids is None:
                continue
            if aggregate_id not in ids:
                ids.append(aggregate_id)
    return out


def primary_entity_sort_key(
    entity_id: str,
    *,
    device_class: str | None = None,
) -> tuple[int, int, str]:
    """Rank controllable entities ahead of read-only diagnostics."""
    normalized = str(entity_id or "").strip().lower()
    domain = normalized.split(".", 1)[0] if "." in normalized else ""
    dc = str(device_class or "").strip().lower()
    diagnostic = 1 if dc in _DIAGNOSTIC_DEVICE_CLASSES else 0
    return (
        diagnostic,
        _PRIMARY_DOMAIN_PRIORITY.get(domain, 15),
        normalized,
    )


def resolve_primary_entity(
    entity_ids: Iterable[str],
    *,
    configured: str | None = None,
    device_class_by_entity_id: dict[str, str] | None = None,
) -> str | None:
    """Use a valid configured primary or choose a deterministic legacy fallback.

    Prefer promoting an allowlisted ``alarm_control_panel`` over a weaker
    sticky configured primary (e.g. a lock/sensor) so Security always has a
    control card after migration to one-primary-per-device.
    """
    candidates: list[str] = []
    seen: set[str] = set()
    for raw in entity_ids:
        entity_id = str(raw or "").strip().lower()
        if not entity_id or "." not in entity_id or entity_id in seen:
            continue
        seen.add(entity_id)
        candidates.append(entity_id)
    if not candidates:
        return None
    configured_id = str(configured or "").strip().lower()
    classes = {
        str(k).strip().lower(): str(v or "").strip().lower()
        for k, v in (device_class_by_entity_id or {}).items()
    }

    def _rank(entity_id: str) -> tuple[int, int, str]:
        return primary_entity_sort_key(
            entity_id,
            device_class=classes.get(entity_id),
        )

    best = min(candidates, key=_rank)
    if configured_id in seen:
        # Keep user choice unless an alarm panel is selected and clearly better.
        if best.startswith("alarm_control_panel.") and not configured_id.startswith(
            "alarm_control_panel."
        ):
            return best
        return configured_id
    return best


def validated_primary_entity_map(
    raw: Any,
    selected_entities_by_device_id: dict[str, Iterable[str]],
    *,
    device_class_by_entity_id: dict[str, str] | None = None,
) -> dict[str, str]:
    """Resolve one primary for every device that has selected entities."""
    configured = normalize_primary_entity_map(raw)
    out: dict[str, str] = {}
    for device_id, entity_ids in selected_entities_by_device_id.items():
        normalized_device_id = str(device_id or "").strip()
        if not normalized_device_id:
            continue
        primary = resolve_primary_entity(
            entity_ids,
            configured=configured.get(normalized_device_id),
            device_class_by_entity_id=device_class_by_entity_id,
        )
        if primary:
            out[normalized_device_id] = primary
    return out
