"""Dashboard data split: ``entry['config']`` (household + device prefs) vs
``entry['dashboard_layout']`` with ``perDevice`` install rows and ``syncGroups``
shared layout blobs (see ``sync_group_storage``).
"""

from __future__ import annotations

import copy
import time
from typing import Any

# Tab grids used to be keyed by the tab's index, which is why "0".."4" appear
# in every config written before tabs became configurable. They are keyed by
# tab id now ("home", "cameras", or whatever a user-made tab was given), and
# both shapes are carried: the legacy keys are still emitted so a client that
# has not updated keeps reading its grid, and the app folds them onto ids when
# it loads. Drop the back-fill once no such client is in the field.
_LEGACY_TAB_ENTITY_SLOTS = 5

# A ceiling, not a schema. Nobody needs hundreds of tabs, and an unbounded map
# is how a buggy client grows the store without limit.
MAX_TAB_ENTITY_KEYS = 32
_MAX_TAB_ENTITY_KEY_LEN = 64

PER_DEVICE_PREF_KEYS = frozenset(
    {
        "hapticsEnabled",
        "notificationsEnabled",
        "haMobileRegistrationDeviceId",
        "guestDashboardPrefilled",
    }
)

_RESTORE_PROMPT_KEYS = frozenset({"restorePromptDone", "restoreEnabled"})

_DASHBOARD_LAYOUT_SYNC_KEYS = frozenset({"dashboardSyncGroupId"})

_DASHBOARD_LAYOUT_ROOT_KEYS = frozenset(
    {
        "themeIndex",
        # The accent (Theme settings' palette): this device's own, like its
        # theme. It was missing here, so the slot copy was dropped on save and
        # the flat copy became one palette for the whole household.
        "paletteId",
        "homeAreaOrder",
        "homeAreaIcons",
        "deviceTypeOrder",
        "dashboardSortMode",
        "topBadgeEntityIds",
        "topBadgeConfigs",
        # Home badge rail: the preset-pill order, and the interleaved order
        # across pills and entity badges (`category:<id>` / `entity:<id>`
        # tokens). Keys absent from this list are silently dropped at store
        # time, which is how these two kept resetting the rail to presets-first.
        "homeCategoryBadgeOrder",
        "topBadgeRailOrder",
        "mapCombineNearbyPins",
        "tabEntities",
        "positionsByOrientation",
        "positionsByColumnCount",
        "customSectionOrder",
        "customSectionTitles",
        "customSectionIcons",
        "camerasCustomSectionOrder",
        "camerasCustomSectionTitles",
        "camerasCustomSectionIcons",
        # Section order per tab, for tabs beyond the two that have their own
        # key above. Shared, like every other arrangement of the shared grid.
        "customSectionOrderByTab",
        # Their names and icons, and each tab's sorting: the app has always
        # sent them, and they were dropped here, so they stayed on one device.
        "customSectionTitlesByTab",
        "customSectionIconsByTab",
        "sortModeByTab",
        # Which tabs this install shows, in order, with their icons.
        "tabs",
        # The tablet panel's tab order, hidden tabs and per-tab card layouts
        # (app docs/tablet-panel.md §13). Missing from this list it was dropped
        # on every save, so a panel's arrangement never outlived the app.
        "tabletPanel",
    }
)

# Layout keys that stay on the device that wrote them instead of being shared
# with a sync group. Which tabs a phone shows is its own business, the same way
# its theme is; the grids those tabs point at are shared. A tablet panel is
# arranged for the wall it hangs on, so it is the device's too.
PER_DEVICE_LAYOUT_KEYS = frozenset({"themeIndex", "paletteId", "tabs", "tabletPanel"})

_LAYOUT_DEBUG_KEYS = frozenset({"layoutDebugSavedAt", "layoutDebugLabel"})

# Set when push unregisters; row stays in layout sync until grace expires.
_LAYOUT_SYNC_SESSION_KEYS = frozenset({"layoutSyncPushDisconnectedAt"})

_MAIN_TOP_STRIP_KEYS = (
    _DASHBOARD_LAYOUT_ROOT_KEYS
    | _RESTORE_PROMPT_KEYS
    | _DASHBOARD_LAYOUT_SYNC_KEYS
    | frozenset({"perDevice"})
)

BASE_CONFIG: dict[str, Any] = {
    "version": 1,
    "language": "English",
    "homeAreaNameOverrides": {},
    "dashboardHomeDisplayName": None,
    "hiddenEntityPhotoIds": [],
    "automationNotificationMutes": {},
}


def layout_per_device(entry: dict) -> dict:
    root = entry.setdefault("dashboard_layout", {})
    if not isinstance(root, dict):
        root = {}
        entry["dashboard_layout"] = root
    pd = root.setdefault("perDevice", {})
    if not isinstance(pd, dict):
        pd = {}
        root["perDevice"] = pd
    return pd


def normalize_top_badge_entity_ids(raw: Any) -> list[str]:
  src = raw if isinstance(raw, list) else []
  out: list[str] = []
  seen: set[str] = set()
  for item in src:
    s = str(item or "").strip().lower()
    if not s or "." not in s or s in seen:
      continue
    seen.add(s)
    out.append(s)
  return out


def normalize_home_category_badge_order(raw: Any) -> list[str]:
    src = raw if isinstance(raw, list) else []
    out: list[str] = []
    seen: set[str] = set()
    for item in src:
        s = str(item or "").strip()
        if not s or s in seen:
            continue
        seen.add(s)
        out.append(s)
    return out


def normalize_top_badge_rail_order(raw: Any) -> list[str]:
    """``category:<id>`` / ``entity:<entity_id>`` tokens, deduped.

    Category ids are the app's enum, so unknown ones pass through — an older
    server must not eat a newer app's category; the app drops what it does not
    recognize. Entity tokens get the same shape check as
    ``normalize_top_badge_entity_ids``.
    """
    src = raw if isinstance(raw, list) else []
    out: list[str] = []
    seen: set[str] = set()
    for item in src:
        s = str(item or "").strip()
        if s.startswith("category:"):
            tail = s[len("category:") :].strip()
            if not tail:
                continue
            token = f"category:{tail}"
        elif s.startswith("entity:"):
            tail = s[len("entity:") :].strip().lower()
            if not tail or "." not in tail:
                continue
            token = f"entity:{tail}"
        else:
            continue
        if token in seen:
            continue
        seen.add(token)
        out.append(token)
    return out


def normalize_tab_entity_key(raw: Any) -> str:
    """A usable ``tabEntities`` key, or ``""`` when it is not one."""
    k = str(raw or "").strip()
    if not k or len(k) > _MAX_TAB_ENTITY_KEY_LEN:
        return ""
    return k


def normalize_tab_entities_map(te: Any) -> dict[str, list]:
    src = te if isinstance(te, dict) else {}
    out: dict[str, list] = {}
    # Legacy slots first and always present — see _LEGACY_TAB_ENTITY_SLOTS.
    for i in range(_LEGACY_TAB_ENTITY_SLOTS):
        k = str(i)
        raw = src.get(k)
        out[k] = copy.deepcopy(raw) if isinstance(raw, list) else []
    for raw_key, raw in src.items():
        k = normalize_tab_entity_key(raw_key)
        if not k or k in out or not isinstance(raw, list):
            continue
        if len(out) >= MAX_TAB_ENTITY_KEYS:
            break
        out[k] = copy.deepcopy(raw)
    return out


def normalize_layout_slot(slot: dict) -> None:
    if not isinstance(slot, dict):
        return
    if "tabEntities" in slot:
        slot["tabEntities"] = normalize_tab_entities_map(slot.get("tabEntities"))
    if "topBadgeEntityIds" in slot:
        slot["topBadgeEntityIds"] = normalize_top_badge_entity_ids(
            slot.get("topBadgeEntityIds")
        )
    if "homeCategoryBadgeOrder" in slot:
        slot["homeCategoryBadgeOrder"] = normalize_home_category_badge_order(
            slot.get("homeCategoryBadgeOrder")
        )
    if "topBadgeRailOrder" in slot:
        slot["topBadgeRailOrder"] = normalize_top_badge_rail_order(
            slot.get("topBadgeRailOrder")
        )


def _merge_layout_into_pref(pref: dict, layout: dict) -> dict:
    out = {**copy.deepcopy(pref), **copy.deepcopy(layout)}
    normalize_layout_slot(out)
    return out


def coerce_storage_entry(entry: dict) -> None:
    """Ensure ``dashboard_layout`` scaffolding exists for hydrate/dehydrate."""
    if not isinstance(entry, dict):
        return
    layout_per_device(entry)
    entry.setdefault("created_at", time.time())


def normalize_main_config(cfg: dict | None) -> dict:
    out = copy.deepcopy(BASE_CONFIG)
    if not isinstance(cfg, dict):
        out["perDevice"] = {}
        return out
    for k, v in cfg.items():
        if k in _MAIN_TOP_STRIP_KEYS and k != "perDevice":
            continue
        if k == "perDevice":
            continue
        if k in ("primaryLocationDevice", "primaryLocationDeviceManualRequired"):
            continue
        out[k] = copy.deepcopy(v)
    pd_out: dict[str, dict] = {}
    raw_pd = cfg.get("perDevice")
    if isinstance(raw_pd, dict):
        for kid, slot in raw_pd.items():
            kk = str(kid or "").strip()
            if not kk:
                continue
            if isinstance(slot, dict):
                pd_out[kk] = {
                    sk: copy.deepcopy(sv)
                    for sk, sv in slot.items()
                    if sk in PER_DEVICE_PREF_KEYS or sk in _RESTORE_PROMPT_KEYS
                }
            else:
                pd_out[kk] = {}
    out["perDevice"] = pd_out
    return out


def build_client_config_view(
    main_cfg: dict,
    lo_pd: dict,
    device_id: str,
) -> dict:
    merged = copy.deepcopy(main_cfg)
    dev = (device_id or "").strip()
    prefs = {}
    if isinstance(merged.get("perDevice"), dict):
        prefs = copy.deepcopy(merged["perDevice"].get(dev) or {})
    layout = copy.deepcopy(lo_pd.get(dev) or {}) if isinstance(lo_pd, dict) else {}
    slot = _merge_layout_into_pref(prefs, layout)
    pd = merged.setdefault("perDevice", {})
    pd[dev] = slot
    return merged
