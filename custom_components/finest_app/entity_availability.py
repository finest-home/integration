"""Live HA state checks for Finest allowlisted entities.

Availability is read from Home Assistant at query time (``hass.states``).
Nothing here is persisted to the Finest config store; historical state remains
in the HA recorder when needed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.helpers import entity_registry as er

from .allowlist import (
    CONF_HELPERS_VISIBLE_ALLOWLIST,
    CONF_RELATED_AUTOMATIONS_EXCLUDELIST,
    CONF_RELATED_ENABLED_DEVICE_IDS,
    _merged_related_entities_allowlist,
    _normalize_helper_entity_ids,
    _normalize_related_automation_ids,
    _normalize_related_device_ids,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


def entity_availability_issue(hass: HomeAssistant, entity_id: str) -> str | None:
    """Return ``unavailable``, ``unknown``, or ``missing``; ``None`` when healthy."""
    eid = str(entity_id or "").strip().lower()
    if not eid:
        return None
    st = hass.states.get(eid)
    if st is None:
        return "missing"
    state = str(st.state or "").strip().lower()
    if state == "unavailable":
        return "unavailable"
    if state == "unknown":
        return "unknown"
    return None


def allowed_entity_ids_for_availability(hass: HomeAssistant, global_entry: dict) -> set[str]:
    """Entity IDs configured as visible/allowed in Finest admin settings."""
    allowed: set[str] = set()
    for eid in _merged_related_entities_allowlist(global_entry, hass):
        allowed.add(eid)
    for eid in _normalize_helper_entity_ids(
        global_entry.get(CONF_HELPERS_VISIBLE_ALLOWLIST)
    ):
        allowed.add(eid)

    enabled_devices = set(
        _normalize_related_device_ids(global_entry.get(CONF_RELATED_ENABLED_DEVICE_IDS))
    )
    excludes = set(
        _normalize_related_automation_ids(
            global_entry.get(CONF_RELATED_AUTOMATIONS_EXCLUDELIST)
        )
    )
    if not enabled_devices:
        return allowed

    entity_reg = er.async_get(hass)
    for eid, ent in entity_reg.entities.items():
        if getattr(ent, "disabled_by", None) is not None:
            continue
        row_id = str(eid or "").strip().lower()
        if not row_id.startswith("automation."):
            continue
        did = str(ent.device_id or "").strip()
        if did not in enabled_devices:
            continue
        if row_id in excludes:
            continue
        allowed.add(row_id)
    return allowed


def collect_allowlist_entity_availability_issues(
    hass: HomeAssistant, global_entry: dict
) -> list[dict[str, Any]]:
    """Live availability issues for configured allowlist members."""
    issues: list[dict[str, Any]] = []
    for eid in sorted(allowed_entity_ids_for_availability(hass, global_entry)):
        flag = entity_availability_issue(hass, eid)
        if flag is None:
            continue
        st = hass.states.get(eid)
        friendly = ""
        if st is not None:
            friendly = str(st.attributes.get("friendly_name") or "").strip()
        issues.append(
            {
                "entity_id": eid,
                "issue": flag,
                "friendly_name": friendly or eid,
            }
        )
    return issues
