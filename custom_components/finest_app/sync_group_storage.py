"""Dashboard layout sync groups: one shared blob per ``dashboardSyncGroupId``.

Storage shape under ``entry['dashboard_layout']``::

    {
      "layout_storage_version": 2,
      "perDevice": { "<device_id>": { prefs + dashboardSyncGroupId
                                      + PER_DEVICE_LAYOUT_KEYS } },
      "syncGroups": { "<gid>": { tabEntities, homeAreaOrder, ... } }
    }

``PER_DEVICE_LAYOUT_KEYS`` (``themeIndex``, ``tabs``) stay on the install row
rather than the shared blob: a device picks its own theme and its own set of
tabs, while the grids those tabs point at — keyed by tab id in ``tabEntities``
— are what the group shares.

Handlers may use a *hydrated* merged view where shared keys are merged onto each
``perDevice`` slot for the active client device; persist via ``dehydrate_layout_root``.
"""

from __future__ import annotations

import copy
import secrets
import time
from typing import Any

from . import dashboard_storage as fds

LAYOUT_STORAGE_VERSION = 2

# Empty groups with layout stay joinable for this long, then prune.
EMPTY_SYNC_GROUP_RETENTION_SEC = 30 * 24 * 3600
#: Empty groups one account keeps. Saving a layout under a new device id and
#: deleting the slot left a group for 30 days each time, outside every size
#: check (SEC-63). The newest are kept.
MAX_VACANT_SYNC_GROUPS = 8
SYNC_GROUP_EMPTIED_AT_KEY = "emptiedAt"
VACANT_SYNC_GROUP_DEVICE_PREFIX = "__vacant__"

# Keys stored on the shared sync-group blob (not on each device row).
SHARED_SYNC_GROUP_KEYS = frozenset(
    k
    for k in fds._DASHBOARD_LAYOUT_ROOT_KEYS
    if k not in fds.PER_DEVICE_LAYOUT_KEYS
) | frozenset({"dashboardLayoutUpdatedAt"})

# Keys that remain on each ``perDevice`` install row.
DEVICE_INSTALL_KEYS = (
    fds.PER_DEVICE_PREF_KEYS
    | fds._RESTORE_PROMPT_KEYS
    | fds._DASHBOARD_LAYOUT_SYNC_KEYS
    | fds._LAYOUT_DEBUG_KEYS
    | fds._LAYOUT_SYNC_SESSION_KEYS
    | fds.PER_DEVICE_LAYOUT_KEYS
)


def default_layout_root() -> dict:
    return {
        "layout_storage_version": LAYOUT_STORAGE_VERSION,
        "perDevice": {},
        "syncGroups": {},
    }


def normalize_layout_root(root: dict | None) -> dict:
    out = default_layout_root()
    if not isinstance(root, dict):
        return out
    pd = root.get("perDevice")
    sg = root.get("syncGroups")
    if isinstance(pd, dict):
        out["perDevice"] = copy.deepcopy(pd)
    if isinstance(sg, dict):
        out["syncGroups"] = copy.deepcopy(sg)
    ver = int(root.get("layout_storage_version") or 1)
    out["layout_storage_version"] = ver if ver >= LAYOUT_STORAGE_VERSION else ver
    return out


def layout_updated_at(blob: dict) -> float:
    if not isinstance(blob, dict):
        return 0.0
    raw = blob.get("dashboardLayoutUpdatedAt")
    if isinstance(raw, (int, float)) and float(raw) > 0:
        return float(raw)
    return 0.0


def bundle_has_layout(bundle: dict) -> bool:
    if not isinstance(bundle, dict) or not bundle:
        return False
    te = bundle.get("tabEntities")
    if isinstance(te, dict):
        for i in range(5):
            lst = te.get(str(i))
            if isinstance(lst, list) and len(lst) > 0:
                return True
    ho = bundle.get("homeAreaOrder")
    return isinstance(ho, list) and len(ho) > 0


def extract_shared_bundle(slot: dict) -> dict:
    if not isinstance(slot, dict):
        return {}
    out: dict = {}
    for k in SHARED_SYNC_GROUP_KEYS:
        if k in slot:
            out[k] = copy.deepcopy(slot[k])
    return out


def split_device_slot(slot: dict) -> tuple[dict, dict]:
    """Return (install-only row, inline shared layout fragment)."""
    if not isinstance(slot, dict):
        return {}, {}
    install: dict = {}
    shared: dict = {}
    for k, v in slot.items():
        if k in DEVICE_INSTALL_KEYS:
            install[k] = copy.deepcopy(v)
        elif k in SHARED_SYNC_GROUP_KEYS:
            shared[k] = copy.deepcopy(v)
    return install, shared


def merge_install_and_shared(install: dict, shared: dict) -> dict:
    out = {**copy.deepcopy(install), **copy.deepcopy(shared)}
    fds.normalize_layout_slot(out)
    return out


def sync_group_ref_count(pd: dict, gid: str) -> int:
    g = str(gid or "").strip()
    if not g or not isinstance(pd, dict):
        return 0
    n = 0
    for slot in pd.values():
        if (
            isinstance(slot, dict)
            and str(slot.get("dashboardSyncGroupId") or "").strip() == g
        ):
            n += 1
    return n


def ensure_sync_group_id(install: dict) -> str:
    if not isinstance(install, dict):
        install = {}
    gid = str(install.get("dashboardSyncGroupId") or "").strip()
    if not gid:
        gid = secrets.token_hex(8)
        install["dashboardSyncGroupId"] = gid
    return gid


def shared_layout_for_device(
    pd: dict, sync_groups: dict, device_id: str
) -> dict:
    dev = str(device_id or "").strip()
    if not dev or not isinstance(pd, dict):
        return {}
    slot = pd.get(dev)
    if not isinstance(slot, dict):
        return {}
    gid = str(slot.get("dashboardSyncGroupId") or "").strip()
    if gid and isinstance(sync_groups, dict):
        blob = sync_groups.get(gid)
        if isinstance(blob, dict):
            return copy.deepcopy(blob)
    return extract_shared_bundle(slot)


def device_has_layout(pd: dict, sync_groups: dict, device_id: str) -> bool:
    return bundle_has_layout(shared_layout_for_device(pd, sync_groups, device_id))


def hydrate_device_view(
    install: dict, sync_groups: dict, device_id: str
) -> dict:
    shared = shared_layout_for_device(
        {device_id: install} if install else {},
        sync_groups,
        device_id,
    )
    if not shared and isinstance(install, dict):
        shared = extract_shared_bundle(install)
    return merge_install_and_shared(install if isinstance(install, dict) else {}, shared)


def hydrate_all_devices(root: dict) -> dict[str, dict]:
    """Expand ``syncGroups`` into per-device merged slots (in-memory view)."""
    norm = normalize_layout_root(root)
    pd = norm.get("perDevice") if isinstance(norm.get("perDevice"), dict) else {}
    sg = norm.get("syncGroups") if isinstance(norm.get("syncGroups"), dict) else {}
    out: dict[str, dict] = {}
    for dev_id, raw_slot in pd.items():
        if not isinstance(dev_id, str) or not dev_id.strip():
            continue
        install, _ = split_device_slot(raw_slot if isinstance(raw_slot, dict) else {})
        out[dev_id.strip()] = hydrate_device_view(install, sg, dev_id.strip())
    return out


def pick_canonical_bundle(candidates: list[dict]) -> dict:
    best: dict = {}
    best_ts = -1.0
    best_score = -1
    for blob in candidates:
        if not isinstance(blob, dict):
            continue
        ts = layout_updated_at(blob)
        score = 0
        te = blob.get("tabEntities")
        if isinstance(te, dict):
            for v in te.values():
                if isinstance(v, list):
                    score += len(v)
        if ts > best_ts or (ts == best_ts and score > best_score):
            best = blob
            best_ts = ts
            best_score = score
    return copy.deepcopy(best) if best else {}


def write_shared_layout(
    sync_groups: dict, gid: str, bundle: dict, *, timestamp: float | None = None
) -> None:
    g = str(gid or "").strip()
    if not g or not isinstance(sync_groups, dict):
        return
    old = sync_groups.get(g)
    old_emptied = None
    if isinstance(old, dict) and SYNC_GROUP_EMPTIED_AT_KEY in old:
        old_emptied = old.get(SYNC_GROUP_EMPTIED_AT_KEY)
    blob = copy.deepcopy(bundle) if isinstance(bundle, dict) else {}
    for k in list(blob.keys()):
        if k not in SHARED_SYNC_GROUP_KEYS:
            blob.pop(k, None)
    if timestamp is not None and float(timestamp) > 0:
        blob["dashboardLayoutUpdatedAt"] = float(timestamp)
    elif layout_updated_at(blob) <= 0 and bundle_has_layout(blob):
        blob["dashboardLayoutUpdatedAt"] = time.time()
    if "tabEntities" in blob:
        blob["tabEntities"] = fds.normalize_tab_entities_map(blob.get("tabEntities"))
    # ``emptiedAt`` is metadata, not a shared layout key. Keep it across writes
    # unless the caller explicitly set the field (including None to clear).
    if isinstance(bundle, dict) and SYNC_GROUP_EMPTIED_AT_KEY in bundle:
        val = bundle.get(SYNC_GROUP_EMPTIED_AT_KEY)
        if isinstance(val, (int, float)) and float(val) > 0:
            blob[SYNC_GROUP_EMPTIED_AT_KEY] = float(val)
    elif old_emptied is not None:
        blob[SYNC_GROUP_EMPTIED_AT_KEY] = old_emptied
    sync_groups[g] = blob


def dehydrate_merged_per_device(root: dict, merged_pd: dict) -> bool:
    """Persist hydrated merged ``perDevice`` rows into install rows + ``syncGroups``."""
    norm = normalize_layout_root(root)

    pd_out: dict[str, dict] = {}
    sg = norm.setdefault("syncGroups", {})
    if not isinstance(sg, dict):
        sg = {}
        norm["syncGroups"] = sg

    by_gid: dict[str, list[tuple[str, dict]]] = {}
    for dev_id, raw_slot in (merged_pd or {}).items():
        if not isinstance(dev_id, str) or not dev_id.strip():
            continue
        slot = raw_slot if isinstance(raw_slot, dict) else {}
        install, shared = split_device_slot(slot)
        gid = ensure_sync_group_id(install)
        pd_out[dev_id.strip()] = install
        if shared:
            by_gid.setdefault(gid, []).append((dev_id.strip(), shared))

    for gid, rows in by_gid.items():
        bundles = [b for _, b in rows]
        existing = sg.get(gid)
        if isinstance(existing, dict):
            bundles.append(existing)
        canonical = pick_canonical_bundle(bundles)
        if canonical:
            write_shared_layout(sg, gid, canonical)

    norm["perDevice"] = pd_out
    norm["layout_storage_version"] = LAYOUT_STORAGE_VERSION
    root.clear()
    root.update(norm)
    remove_orphan_sync_groups(root)
    return True


def remove_orphan_sync_groups(
    root: dict, *, now: float | None = None
) -> bool:
    """Keep empty groups that still have layout for 30 days; then delete.

    Groups with members stay and lose ``emptiedAt``. Groups with no layout and
    no members are dropped immediately (nothing to restore).
    """
    now_ts = time.time() if now is None else float(now)
    norm = normalize_layout_root(root)
    pd = norm.get("perDevice") if isinstance(norm.get("perDevice"), dict) else {}
    sg = norm.get("syncGroups") if isinstance(norm.get("syncGroups"), dict) else {}
    if not sg:
        return False
    changed = False
    for gid in list(sg.keys()):
        blob = sg.get(gid)
        if not isinstance(blob, dict):
            sg.pop(gid, None)
            changed = True
            continue
        n = sync_group_ref_count(pd, gid)
        if n > 0:
            if blob.pop(SYNC_GROUP_EMPTIED_AT_KEY, None) is not None:
                changed = True
            continue
        if not bundle_has_layout(blob):
            sg.pop(gid, None)
            changed = True
            continue
        emptied = blob.get(SYNC_GROUP_EMPTIED_AT_KEY)
        if not isinstance(emptied, (int, float)) or float(emptied) <= 0:
            blob[SYNC_GROUP_EMPTIED_AT_KEY] = now_ts
            changed = True
            continue
        if now_ts - float(emptied) >= EMPTY_SYNC_GROUP_RETENTION_SEC:
            sg.pop(gid, None)
            changed = True
    vacant = sorted(
        (
            (float(blob.get(SYNC_GROUP_EMPTIED_AT_KEY) or 0), gid)
            for gid, blob in sg.items()
            if isinstance(blob, dict)
            and sync_group_ref_count(pd, gid) == 0
        ),
        reverse=True,
    )
    for _emptied, gid in vacant[MAX_VACANT_SYNC_GROUPS:]:
        sg.pop(gid, None)
        changed = True
    if changed:
        root.clear()
        root.update(norm)
    return changed


def fork_sync_group(
    root: dict,
    old_gid: str,
    *,
    fallback_bundle: dict | None = None,
) -> str | None:
    """Copy shared layout to a new group id (leave-group). Returns new gid.

    ``fallback_bundle`` is used when ``syncGroups[old_gid]`` is missing or empty
    (e.g. layout only visible in a hydrated per-device view).
    """
    norm = normalize_layout_root(root)
    sg = norm.get("syncGroups") if isinstance(norm.get("syncGroups"), dict) else {}
    if not isinstance(sg, dict):
        sg = {}
    g = str(old_gid or "").strip()
    if not g:
        return None
    new_gid = secrets.token_hex(8)
    candidates: list[dict] = []
    blob = sg.get(g)
    if isinstance(blob, dict) and blob:
        candidates.append(blob)
    if isinstance(fallback_bundle, dict) and fallback_bundle:
        candidates.append(fallback_bundle)
    canonical = pick_canonical_bundle(candidates)
    if canonical:
        write_shared_layout(sg, new_gid, canonical)
    norm["syncGroups"] = sg
    root.clear()
    root.update(norm)
    return new_gid


def _clear_sync_group_emptied_at(sync_groups: dict, gid: str) -> None:
    g = str(gid or "").strip()
    if not g or not isinstance(sync_groups, dict):
        return
    blob = sync_groups.get(g)
    if isinstance(blob, dict):
        blob.pop(SYNC_GROUP_EMPTIED_AT_KEY, None)


def join_device_to_sync_group_id(
    pd: dict,
    sync_groups: dict,
    gid: str,
    target_device_id: str,
) -> bool:
    """Point [target_device_id] at an existing shared blob, even with 0 members."""
    g = str(gid or "").strip()
    t = str(target_device_id or "").strip()
    if not g or not t or not isinstance(pd, dict) or not isinstance(sync_groups, dict):
        return False
    blob = sync_groups.get(g)
    if not isinstance(blob, dict) or not bundle_has_layout(blob):
        return False
    tgt_install, _ = split_device_slot(pd.get(t) if isinstance(pd.get(t), dict) else {})
    tgt_install["dashboardSyncGroupId"] = g
    pd[t] = tgt_install
    _clear_sync_group_emptied_at(sync_groups, g)
    return True


def join_device_to_group(
    pd: dict,
    sync_groups: dict,
    source_device_id: str,
    target_device_id: str,
) -> bool:
    s = str(source_device_id or "").strip()
    t = str(target_device_id or "").strip()
    if not s or not t or s == t or not isinstance(pd, dict):
        return False
    src_install, _ = split_device_slot(pd.get(s) if isinstance(pd.get(s), dict) else {})
    if not device_has_layout(pd, sync_groups, s):
        return False
    gid = ensure_sync_group_id(src_install)
    pd[s] = src_install
    tgt_install, _ = split_device_slot(pd.get(t) if isinstance(pd.get(t), dict) else {})
    tgt_install["dashboardSyncGroupId"] = gid
    pd[t] = tgt_install
    _clear_sync_group_emptied_at(sync_groups, gid)
    return True


def vacant_sync_group_peer_rows(sync_groups: dict, referenced_gids: set[str]) -> list[dict]:
    """Synthetic peer rows for empty retained groups (onboarding restore)."""
    out: list[dict] = []
    if not isinstance(sync_groups, dict):
        return out
    referenced = {
        str(g or "").strip() for g in (referenced_gids or set()) if str(g or "").strip()
    }
    for gid, blob in sync_groups.items():
        g = str(gid or "").strip()
        if not g or g in referenced:
            continue
        if not isinstance(blob, dict) or not bundle_has_layout(blob):
            continue
        out.append(
            {
                "deviceId": f"{VACANT_SYNC_GROUP_DEVICE_PREFIX}{g}",
                "deviceLabel": "",
                "displayName": "",
                "hasLayout": True,
                "dashboardSyncGroupId": g,
                "syncGroupMemberCount": 0,
                "isCurrentDevice": False,
                "vacantSyncGroup": True,
            }
        )
    out.sort(key=lambda x: str(x.get("dashboardSyncGroupId") or ""))
    return out


def max_layout_updated_at_for_group(sync_groups: dict, gid: str) -> float:
    g = str(gid or "").strip()
    if not g or not isinstance(sync_groups, dict):
        return 0.0
    blob = sync_groups.get(g)
    if isinstance(blob, dict):
        return layout_updated_at(blob)
    return 0.0


