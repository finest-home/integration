"""Household dashboard template helpers.

Template is stored under ``__global__`` and intentionally excludes ``themeIndex``.
"""

from __future__ import annotations

import copy
from typing import Any

from . import dashboard_storage as fds

CONF_DASHBOARD_TEMPLATE = "dashboard_template"
CONF_DASHBOARD_TEMPLATE_UPDATED_AT = "dashboard_template_updated_at"

# A template seeds a *household's* layout, so the keys a device owns for
# itself — its theme, its tab arrangement — are not part of one. A new device
# gets the default tabs and can rearrange them.
_TEMPLATE_LAYOUT_KEYS = frozenset(
    k
    for k in fds._DASHBOARD_LAYOUT_ROOT_KEYS
    if k not in fds.PER_DEVICE_LAYOUT_KEYS
)


def _normalize_template_tab_entities(raw: Any) -> dict[str, list]:
    return fds.normalize_tab_entities_map(raw)


def _normalize_entity_id(value: Any) -> str:
    eid = str(value or "").strip().lower()
    if not eid or "." not in eid:
        return ""
    domain, object_id = eid.split(".", 1)
    if not domain or not object_id:
        return ""
    return eid


def _normalize_template_tab_item(item: Any) -> dict | None:
    if isinstance(item, str):
        eid = _normalize_entity_id(item)
        if not eid:
            return None
        return {"entityId": eid}
    if not isinstance(item, dict):
        return None
    eid = _normalize_entity_id(item.get("entityId") or item.get("entity_id"))
    if not eid:
        return None
    out = {"entityId": eid}
    area_id = str(item.get("areaId") or item.get("area_id") or "").strip()
    if area_id:
        out["areaId"] = area_id
    size = item.get("size")
    if isinstance(size, str) and size.strip():
        out["size"] = size.strip()
    custom_section_id = str(
        item.get("customSectionId") or item.get("custom_section_id") or ""
    ).strip()
    if custom_section_id:
        out["customSectionId"] = custom_section_id
    return out


def normalize_household_dashboard_template(raw: Any) -> dict:
    """Normalize and sanitize stored household template payload."""
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    for key in _TEMPLATE_LAYOUT_KEYS:
        if key not in raw:
            continue
        out[key] = copy.deepcopy(raw[key])
    out["tabEntities"] = _normalize_template_tab_entities(out.get("tabEntities"))
    for tab_key, raw_list in list(out["tabEntities"].items()):
        if not isinstance(raw_list, list):
            out["tabEntities"][tab_key] = []
            continue
        normalized: list[dict] = []
        for item in raw_list:
            parsed = _normalize_template_tab_item(item)
            if parsed is not None:
                normalized.append(parsed)
        out["tabEntities"][tab_key] = normalized
    if "topBadgeEntityIds" in out:
        out["topBadgeEntityIds"] = fds.normalize_top_badge_entity_ids(
            out.get("topBadgeEntityIds")
        )
    if "homeCategoryBadgeOrder" in out:
        out["homeCategoryBadgeOrder"] = fds.normalize_home_category_badge_order(
            out.get("homeCategoryBadgeOrder")
        )
    if "topBadgeRailOrder" in out:
        out["topBadgeRailOrder"] = fds.normalize_top_badge_rail_order(
            out.get("topBadgeRailOrder")
        )
    return out


def filter_household_template_for_entity_access(
    template: Any,
    *,
    allows_entity,
) -> dict:
    """Return a copy of [template] keeping only entities [allows_entity] permits.

    Filters ``tabEntities``, ``topBadgeEntityIds``, entity tokens in
    ``topBadgeRailOrder``, and keys of ``topBadgeConfigs``. Other layout keys
    (sort mode, section orders, icons) are preserved.
    """
    normalized = normalize_household_dashboard_template(template)
    if not normalized:
        return {}

    te_in = normalized.get("tabEntities")
    if isinstance(te_in, dict):
        te_out: dict[str, list] = {}
        for k, raw_list in te_in.items():
            if not isinstance(raw_list, list):
                te_out[k] = []
                continue
            kept: list[dict] = []
            for item in raw_list:
                if not isinstance(item, dict):
                    continue
                eid = _normalize_entity_id(item.get("entityId"))
                if not eid:
                    continue
                if allows_entity(eid):
                    kept.append(copy.deepcopy(item))
            te_out[k] = kept
        normalized["tabEntities"] = te_out

    if "topBadgeEntityIds" in normalized:
        badges = fds.normalize_top_badge_entity_ids(
            normalized.get("topBadgeEntityIds")
        )
        normalized["topBadgeEntityIds"] = [
            eid for eid in badges if allows_entity(eid)
        ]

    configs = normalized.get("topBadgeConfigs")
    if isinstance(configs, dict):
        filtered_configs: dict = {}
        for raw_key, value in configs.items():
            eid = _normalize_entity_id(raw_key)
            if eid and allows_entity(eid):
                filtered_configs[eid] = copy.deepcopy(value)
        normalized["topBadgeConfigs"] = filtered_configs

    rail = normalized.get("topBadgeRailOrder")
    if isinstance(rail, list):
        normalized["topBadgeRailOrder"] = [
            token
            for token in rail
            if not token.startswith("entity:")
            or allows_entity(token[len("entity:") :])
        ]

    return normalized


def household_template_has_layout(template: Any) -> bool:
    if not isinstance(template, dict):
        return False
    te = template.get("tabEntities")
    if isinstance(te, dict):
        for lst in te.values():
            if isinstance(lst, list) and len(lst) > 0:
                return True
    ho = template.get("homeAreaOrder")
    return isinstance(ho, list) and len(ho) > 0

