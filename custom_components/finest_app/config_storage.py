"""Split Finest HA storage: global config, session signals, per-user profile + dashboard.

- ``finest/config`` — ``__global__`` only (+ ``config_storage_version``)
- ``finest/session_signals`` — invite-permission mailbox per username
- ``finest/users/{username}/profile`` — invite/access fields, ``config``, metadata
- ``finest/users/{username}/dashboard`` — ``dashboard_layout`` (``perDevice`` + ``syncGroups``)
"""

from __future__ import annotations

import copy
import hashlib
import logging
import re
from pathlib import Path
from typing import Any

from homeassistant.helpers.storage import Store

from . import owner_resident_storage as ors
from . import sync_group_storage as fsg

STORAGE_SUBDIR_FINEST = "finest"
STORAGE_KEY_CONFIG = f"{STORAGE_SUBDIR_FINEST}/config"
STORAGE_KEY_SESSION_SIGNALS = f"{STORAGE_SUBDIR_FINEST}/session_signals"

USER_SESSION_SIGNALS = "user_session_signals"
CONF_CONFIG_STORAGE_VERSION = "config_storage_version"
CONF_USER_STORAGE_KEYS = "user_storage_keys"
CONFIG_STORAGE_VERSION = 6
#: Version 6 made the per-user file names injective (auth-1).
_INJECTIVE_USER_DIRS_VERSION = 6

_LOGGER = logging.getLogger(__name__)

RESERVED_TOP_LEVEL_KEYS = frozenset({"__global__", USER_SESSION_SIGNALS})

_USERNAME_SAFE_RE = re.compile(r"[^a-z0-9._-]+")


def norm_username(username: str) -> str:
    return ors.norm_username(username)


def _legacy_user_dir(username: str) -> str:
    safe = _USERNAME_SAFE_RE.sub("_", norm_username(username))
    if not safe:
        raise ValueError("The account name is missing.")
    return safe


def user_dir_name(username: str) -> str:
    """The folder under ``finest/users/`` for one row; one name, one folder.

    Folder names used to be the login with every run of characters outside
    ``[a-z0-9._-]`` turned into ``_``: ``марко`` and ``ана`` both became
    ``_``, ``ana maria`` and ``ana_maria`` one ``ana_maria``. Two rows then
    shared one file, and the row written last won: a guest's passkey ended up
    on the owner's row and signed in as the owner (auth-1). A name already in
    that alphabet keeps its folder; any other gets a hash of the whole name
    after a ``~``, which no plain name contains.
    """
    un = norm_username(username)
    safe = _legacy_user_dir(un)
    # "." and ".." are in the alphabet but are not folders of their own:
    # ``finest/users/../profile`` is ``finest/profile`` (SEC-73).
    if safe == un and un not in (".", ".."):
        return safe
    digest = hashlib.sha256(un.encode("utf-8")).hexdigest()[:16]
    return f"{safe}~{digest}"


def user_profile_store_key(username: str) -> str:
    return f"{STORAGE_SUBDIR_FINEST}/users/{user_dir_name(username)}/profile"


def user_dashboard_store_key(username: str) -> str:
    return f"{STORAGE_SUBDIR_FINEST}/users/{user_dir_name(username)}/dashboard"


def legacy_user_profile_store_key(username: str) -> str:
    return f"{STORAGE_SUBDIR_FINEST}/users/{_legacy_user_dir(username)}/profile"


def legacy_user_dashboard_store_key(username: str) -> str:
    return f"{STORAGE_SUBDIR_FINEST}/users/{_legacy_user_dir(username)}/dashboard"


def is_user_storage_key(key: str) -> bool:
    if not isinstance(key, str):
        return False
    k = key.strip()
    if not k or k in RESERVED_TOP_LEVEL_KEYS:
        return False
    return True


def split_user_entry(entry: dict) -> tuple[dict, dict]:
    """Profile row (no ``dashboard_layout``) and dashboard blob."""
    if not isinstance(entry, dict):
        return {}, {"perDevice": {}}
    profile = copy.deepcopy(entry)
    raw_layout = profile.pop("dashboard_layout", None)
    if isinstance(raw_layout, dict):
        dashboard = copy.deepcopy(raw_layout)
    else:
        dashboard = fsg.default_layout_root()
    dashboard.setdefault("perDevice", {})
    dashboard.setdefault("syncGroups", {})
    if not isinstance(dashboard.get("perDevice"), dict):
        dashboard["perDevice"] = {}
    return profile, dashboard


def merge_user_entry(profile: dict | None, dashboard: dict | None) -> dict:
    prof = copy.deepcopy(profile) if isinstance(profile, dict) else {}
    dash = copy.deepcopy(dashboard) if isinstance(dashboard, dict) else {"perDevice": {}}
    dash.setdefault("perDevice", {})
    prof["dashboard_layout"] = dash
    return prof


def collect_user_keys_from_merged(data: dict) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for key in data:
        if not is_user_storage_key(key):
            continue
        un = norm_username(key)
        if not un or un in seen:
            continue
        seen.add(un)
        out.append(un)
    out.sort()
    return out


def merge_per_device_slot(
    old_per_device: dict | None,
    incoming_per_device: Any,
    layout_from_top: dict | None,
    device_id: str,
) -> dict:
    """Merge one install's dashboard slot, leaving every other install alone.

    ``save_config`` is per device: a client may only rewrite the ``perDevice``
    entry matching the ``device_id`` it authenticated with. Anything the client
    sends for another device id is discarded, and the stored slots for other
    devices are carried through untouched.

    This used to be inline in the websocket handler, where an empty
    ``device_id`` fell through to a branch that merged the *whole* incoming
    ``perDevice`` map -- one call could rewrite every install's layout. The
    handler now rejects an empty ``device_id`` outright, and this function has
    no such branch, so the behaviour cannot come back by accident.

    Returns a new dict; neither argument is mutated.
    """
    merged = copy.deepcopy(old_per_device) if isinstance(old_per_device, dict) else {}
    device = str(device_id or "").strip()
    if not device:
        return merged

    slot = copy.deepcopy(merged.get(device))
    if not isinstance(slot, dict):
        slot = {}
    if isinstance(layout_from_top, dict) and layout_from_top:
        slot.update(copy.deepcopy(layout_from_top))
    if isinstance(incoming_per_device, dict):
        incoming_slot = incoming_per_device.get(device)
        if isinstance(incoming_slot, dict):
            slot.update(copy.deepcopy(incoming_slot))
    merged[device] = slot
    return merged


def get_global_entry(data: dict) -> dict:
    entry = data.get("__global__")
    if not isinstance(entry, dict):
        entry = {}
    return entry


def _store_cache(hass, domain: str) -> dict[str, Store]:
    root = hass.data.setdefault(domain, {})
    cache = root.get("finest_split_stores")
    if not isinstance(cache, dict):
        cache = {}
        root["finest_split_stores"] = cache
    return cache


def get_store(hass, domain: str, storage_key: str) -> Store:
    cache = _store_cache(hass, domain)
    store = cache.get(storage_key)
    if store is None:
        store = Store(hass, 1, storage_key, private=True)
        cache[storage_key] = store
    return store


async def load_user_entry(hass, domain: str, username: str) -> dict | None:
    un = norm_username(username)
    if not un:
        return None
    profile_store = get_store(hass, domain, user_profile_store_key(un))
    dashboard_store = get_store(hass, domain, user_dashboard_store_key(un))
    profile = await profile_store.async_load()
    dashboard = await dashboard_store.async_load()
    if not isinstance(profile, dict) and not isinstance(dashboard, dict):
        return None
    if not isinstance(profile, dict):
        profile = {}
    if not isinstance(dashboard, dict):
        dashboard = {"perDevice": {}}
    return merge_user_entry(profile, dashboard)


async def save_user_entry(hass, domain: str, username: str, entry: dict) -> None:
    un = norm_username(username)
    if not un:
        return
    profile, dashboard = split_user_entry(entry if isinstance(entry, dict) else {})
    await get_store(hass, domain, user_profile_store_key(un)).async_save(profile)
    await get_store(hass, domain, user_dashboard_store_key(un)).async_save(dashboard)


async def save_global_only(hass, domain: str, global_entry: dict) -> None:
    payload = {"__global__": global_entry if isinstance(global_entry, dict) else {}}
    await get_store(hass, domain, STORAGE_KEY_CONFIG).async_save(payload)


async def save_session_signals(hass, domain: str, box: dict) -> None:
    await get_store(hass, domain, STORAGE_KEY_SESSION_SIGNALS).async_save(
        box if isinstance(box, dict) else {}
    )


async def delete_user_entry(hass, domain: str, username: str) -> None:
    """Remove split profile + dashboard blobs for a deleted user.

    Also drops empty ``.storage/finest/users/<safe>/`` directories left behind after
    Store files are removed (HA ``async_remove`` only deletes the JSON files).
    """
    un = norm_username(username)
    if not un:
        return
    cache = _store_cache(hass, domain)
    for storage_key in (
        user_profile_store_key(un),
        user_dashboard_store_key(un),
    ):
        store = get_store(hass, domain, storage_key)
        await store.async_remove()
        cache.pop(storage_key, None)

    try:
        folder = user_dir_name(un)
    except ValueError:
        return
    user_dir = Path(hass.config.path(".storage", STORAGE_SUBDIR_FINEST, "users", folder))

    def _rmdir_if_empty() -> None:
        try:
            if not user_dir.is_dir():
                return
            # Only remove the user folder when empty so we never delete unexpected files.
            next(user_dir.iterdir())
        except StopIteration:
            try:
                user_dir.rmdir()
            except OSError:
                pass
        except OSError:
            pass

    await hass.async_add_executor_job(_rmdir_if_empty)


async def persist_merged(hass, domain: str, data: dict) -> None:
    """Write merged in-memory config into split stores."""
    if not isinstance(data, dict):
        data = {}
    global_store = get_store(hass, domain, STORAGE_KEY_CONFIG)
    prev_raw = await global_store.async_load() or {}
    prev_global = get_global_entry(prev_raw if isinstance(prev_raw, dict) else {})
    prev_keys_raw = prev_global.get(CONF_USER_STORAGE_KEYS)
    if not isinstance(prev_keys_raw, list):
        prev_keys_raw = []

    global_entry = get_global_entry(data)
    user_keys = collect_user_keys_from_merged(data)
    new_keys_set = {norm_username(k) for k in user_keys}

    signals = data.get(USER_SESSION_SIGNALS)
    if not isinstance(signals, dict):
        signals = {}
    else:
        signals = dict(signals)

    for raw in prev_keys_raw:
        un = norm_username(str(raw or ""))
        if un and un not in new_keys_set:
            await delete_user_entry(hass, domain, un)
            for key in list(signals.keys()):
                if norm_username(str(key or "")) == un:
                    signals.pop(key, None)

    global_entry[CONF_USER_STORAGE_KEYS] = user_keys
    global_entry[CONF_CONFIG_STORAGE_VERSION] = CONFIG_STORAGE_VERSION
    await save_global_only(hass, domain, global_entry)

    data[USER_SESSION_SIGNALS] = signals
    await save_session_signals(hass, domain, signals)

    for un in user_keys:
        entry = data.get(un)
        if not isinstance(entry, dict):
            # Also accept original-casing key from merged load
            for k, v in data.items():
                if norm_username(k) == un and isinstance(v, dict):
                    entry = v
                    break
        if isinstance(entry, dict):
            await save_user_entry(hass, domain, un, entry)


#: What two rows that shared one file must not keep: whoever wrote last left
#: their passkeys and tickets on the other's row.
_SHARED_FILE_CREDENTIAL_KEYS = ("passkeys", "enrollment_tickets")


async def _migrate_to_injective_user_dirs(hass, domain: str, user_keys: list) -> list[str]:
    """Move rows to their own folders (auth-1). Returns the rows that had shared one.

    A row whose folder name is unchanged stays where it is. Any other is copied
    from its old folder to its new one. Where several rows mapped to one old
    folder, nobody can tell whose passkeys it holds, so every row of that group
    keeps its settings and loses its passkeys and enrolment tickets: they
    enrol again (an owner through Sign in with Home Assistant or an owner QR).
    """
    names: list[str] = []
    for raw in user_keys:
        un = norm_username(str(raw or ""))
        if un and un not in names:
            names.append(un)
    groups: dict[str, list[str]] = {}
    for un in names:
        try:
            groups.setdefault(_legacy_user_dir(un), []).append(un)
        except ValueError:
            continue
    shared: list[str] = []
    for legacy, members in groups.items():
        collided = len(members) > 1
        if collided:
            shared.extend(members)
        legacy_profile_key = f"{STORAGE_SUBDIR_FINEST}/users/{legacy}/profile"
        legacy_dashboard_key = f"{STORAGE_SUBDIR_FINEST}/users/{legacy}/dashboard"
        legacy_profile = await get_store(hass, domain, legacy_profile_key).async_load()
        legacy_dashboard = await get_store(hass, domain, legacy_dashboard_key).async_load()
        keeps_legacy_folder = False
        for un in members:
            profile_key = user_profile_store_key(un)
            dashboard_key = user_dashboard_store_key(un)
            if profile_key == legacy_profile_key:
                keeps_legacy_folder = True
                profile = await get_store(hass, domain, profile_key).async_load()
            else:
                existing = await get_store(hass, domain, profile_key).async_load()
                profile = existing if isinstance(existing, dict) else copy.deepcopy(legacy_profile)
                if not isinstance(existing, dict) and isinstance(legacy_dashboard, dict):
                    await get_store(hass, domain, dashboard_key).async_save(
                        copy.deepcopy(legacy_dashboard)
                    )
            if not isinstance(profile, dict):
                continue
            if collided:
                for key in _SHARED_FILE_CREDENTIAL_KEYS:
                    profile.pop(key, None)
            await get_store(hass, domain, profile_key).async_save(profile)
        if not keeps_legacy_folder and (legacy_profile is not None or legacy_dashboard is not None):
            await get_store(hass, domain, legacy_profile_key).async_remove()
            await get_store(hass, domain, legacy_dashboard_key).async_remove()
    if shared:
        _LOGGER.warning(
            "Finest: %s shared one storage file; each keeps their settings, and "
            "signs in again with a new passkey",
            ", ".join(sorted(shared)),
        )
    return shared


async def load_merged(hass, domain: str) -> dict:
    """Load merged in-memory view used throughout the integration."""
    config_store = get_store(hass, domain, STORAGE_KEY_CONFIG)
    raw_config = await config_store.async_load() or {}
    if not isinstance(raw_config, dict):
        raw_config = {}

    global_entry = get_global_entry(raw_config)

    merged: dict[str, Any] = {"__global__": copy.deepcopy(global_entry)}
    signals = await get_store(hass, domain, STORAGE_KEY_SESSION_SIGNALS).async_load() or {}
    merged[USER_SESSION_SIGNALS] = signals if isinstance(signals, dict) else {}

    user_keys = global_entry.get(CONF_USER_STORAGE_KEYS)
    if not isinstance(user_keys, list):
        user_keys = []
    try:
        stored_version = int(global_entry.get(CONF_CONFIG_STORAGE_VERSION) or 0)
    except (TypeError, ValueError):
        stored_version = 0
    if user_keys and stored_version < _INJECTIVE_USER_DIRS_VERSION:
        await _migrate_to_injective_user_dirs(hass, domain, user_keys)
        global_entry[CONF_CONFIG_STORAGE_VERSION] = CONFIG_STORAGE_VERSION
        await save_global_only(hass, domain, global_entry)
        merged["__global__"] = copy.deepcopy(global_entry)
    seen: set[str] = set()
    for raw_key in user_keys:
        un = norm_username(str(raw_key or ""))
        if not un or un in seen:
            continue
        seen.add(un)
        entry = await load_user_entry(hass, domain, un)
        if isinstance(entry, dict):
            merged[un] = entry

    return merged
