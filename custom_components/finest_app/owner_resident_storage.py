"""Owner / resident slot consistency for Finest per-user storage rows."""

from __future__ import annotations

import re
import time

_GUEST_USERNAME_RE = re.compile(r"^guest\d+$", re.I)


def norm_username(username: str) -> str:
    return str(username or "").strip().casefold()


def is_guest_username(username: str) -> bool:
    return bool(_GUEST_USERNAME_RE.match(norm_username(username)))


def entry_user_type(entry: dict) -> str:
    if not isinstance(entry, dict):
        return ""
    kind = str(entry.get("user_type", "") or "").strip().lower()
    return kind if kind in ("guest", "resident") else ""


def is_ha_account_bootstrap_row(storage_key: str, entry: dict) -> bool:
    """HA login bootstrap row (get_config / owner QR) without invite ``user_type``."""
    if entry_user_type(entry) in ("guest", "resident"):
        return False
    if is_guest_username(storage_key):
        return False
    return isinstance(entry.get("config"), dict)


def is_user_invite_storage_row(storage_key: str, entry: dict) -> bool:
    """True when a storage row participates in invite/resident/owner slot flows."""
    if not isinstance(entry, dict):
        return False
    if entry_user_type(entry) in ("guest", "resident"):
        return True
    if is_guest_username(storage_key):
        return True
    return is_ha_account_bootstrap_row(storage_key, entry)


def infer_slot_user_type(storage_key: str, raw: dict | None) -> str:
    """Resolve runtime ``user_type`` for persisted slot fields (may be absent on bootstrap rows)."""
    if isinstance(raw, dict):
        kind = entry_user_type(raw)
        if kind:
            return kind
    if is_guest_username(storage_key):
        return "guest"
    if isinstance(raw, dict) and isinstance(raw.get("config"), dict):
        return "resident"
    return "guest"


def privileged_profile_defaults() -> dict:
    return {
        "user_type": "resident",
        "permissions_mode": "all",
        "revoked": False,
        "account_on_hold": False,
        "show_resident_list": True,
        "show_guest_list": True,
    }


def persist_resident_slot_fields(entry: dict, *, touch_updated_at: bool = True) -> bool:
    """Persist resident invite fields on a storage row. Returns True when mutated."""
    if not isinstance(entry, dict):
        return False
    changed = False
    defaults = privileged_profile_defaults()
    for key, value in defaults.items():
        if key in ("revoked", "account_on_hold") and key in entry:
            # A pause or an ended access is lifted by the owner, in the command
            # for it. This runs whenever a co-owner's app asks for its settings
            # and on every save of the panel's Home tab: it lifted both (SEC-75).
            continue
        if entry.get(key) != value:
            entry[key] = value
            changed = True
    if changed and touch_updated_at:
        entry["updated_at"] = time.time()
    return changed
