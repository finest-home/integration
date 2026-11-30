"""Global Finest entity dashboard photos (owner-configured, all users)."""

from __future__ import annotations

import logging
from typing import Any

_LOGGER = logging.getLogger(__name__)

STORAGE_SUBDIR_FINEST = "finest"
STORAGE_KEY_ENTITY_PHOTOS = f"{STORAGE_SUBDIR_FINEST}/entity_photos"
ENTITY_PHOTOS_STORE_VERSION = 1


def default_entity_photos_payload() -> dict:
    return {"version": ENTITY_PHOTOS_STORE_VERSION, "entity_photos_by_home": {}}


def normalize_entity_photo_entity_id(raw: Any) -> str:
    eid = str(raw or "").strip().lower()
    if not eid or "." not in eid:
        return ""
    return eid


def normalize_entity_photo_ref(raw: Any) -> dict[str, str] | None:
    if not isinstance(raw, dict):
        return None
    ha_image_id = str(raw.get("ha_image_id") or raw.get("haImageId") or "").strip()
    ha_path = str(raw.get("ha_path") or raw.get("haPath") or "").strip()
    if not ha_image_id and not ha_path:
        return None
    out: dict[str, str] = {}
    if ha_image_id:
        out["ha_image_id"] = ha_image_id
    if ha_path:
        out["ha_path"] = ha_path
    return out


def normalize_entity_photos_map(raw: Any) -> dict[str, dict[str, str]]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, str]] = {}
    for key, value in raw.items():
        eid = normalize_entity_photo_entity_id(key)
        ref = normalize_entity_photo_ref(value)
        if eid and ref:
            out[eid] = ref
    return out


def entity_photos_for_home(payload: dict, home_instance_id: str) -> dict[str, dict[str, str]]:
    by_home = payload.get("entity_photos_by_home")
    if not isinstance(by_home, dict):
        return {}
    bucket = by_home.get(home_instance_id)
    return normalize_entity_photos_map(bucket)


def set_entity_photo_value(
    payload: dict,
    *,
    home_instance_id: str,
    entity_id: str,
    ha_image_id: str,
    ha_path: str,
) -> None:
    eid = normalize_entity_photo_entity_id(entity_id)
    if not eid:
        return
    by_home = payload.setdefault("entity_photos_by_home", {})
    if not isinstance(by_home, dict):
        by_home = {}
        payload["entity_photos_by_home"] = by_home
    home_bucket = by_home.setdefault(home_instance_id, {})
    if not isinstance(home_bucket, dict):
        home_bucket = {}
        by_home[home_instance_id] = home_bucket
    ref: dict[str, str] = {}
    image_id = str(ha_image_id or "").strip()
    path = str(ha_path or "").strip()
    if image_id:
        ref["ha_image_id"] = image_id
    if path:
        ref["ha_path"] = path
    if ref:
        home_bucket[eid] = ref
    else:
        home_bucket.pop(eid, None)
    payload["version"] = ENTITY_PHOTOS_STORE_VERSION


def remove_entity_photo_value(
    payload: dict, *, home_instance_id: str, entity_id: str
) -> bool:
    eid = normalize_entity_photo_entity_id(entity_id)
    if not eid:
        return False
    by_home = payload.get("entity_photos_by_home")
    if not isinstance(by_home, dict):
        return False
    home_bucket = by_home.get(home_instance_id)
    if not isinstance(home_bucket, dict):
        return False
    if eid not in home_bucket:
        return False
    home_bucket.pop(eid, None)
    if not home_bucket:
        by_home.pop(home_instance_id, None)
    payload["version"] = ENTITY_PHOTOS_STORE_VERSION
    return True
