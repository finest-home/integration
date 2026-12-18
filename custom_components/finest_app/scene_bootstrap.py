"""Bootstrap default Finest scenes in Home Assistant."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.components.homeassistant.scene import (
    PLATFORM_SCHEMA as HA_SCENE_PLATFORM_SCHEMA,
)
from homeassistant.components.scene import DOMAIN as SCENE_DOMAIN
from homeassistant.config import SCENE_CONFIG_PATH
from homeassistant.const import CONF_ENTITIES, CONF_ICON, CONF_ID, CONF_NAME, SERVICE_RELOAD
from homeassistant.helpers import entity_registry as er
from homeassistant.util.file import write_utf8_file_atomic
from homeassistant.util.yaml import dump, load_yaml

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# (unique_id suffix, friendly name, mdi icon)
DEFAULT_SCENES: tuple[tuple[str, str, str], ...] = (
    ("home", "Home", "mdi:home"),
    ("away", "Away", "mdi:car-side"),
    ("night", "Night", "mdi:weather-night"),
    ("vacation", "Vacation", "mdi:beach"),
)

FINEST_SCENE_ID_PREFIX = "finest_"
LEGACY_UNIQUE_ID_PREFIX = "finest_scene_"

_scene_mutation_lock = asyncio.Lock()


def default_scene_entity_id(unique_suffix: str) -> str:
    return f"scene.{default_scene_unique_id(unique_suffix)}"


def default_scene_unique_id(unique_suffix: str) -> str:
    return f"{FINEST_SCENE_ID_PREFIX}{unique_suffix}"


def legacy_scene_unique_id(unique_suffix: str) -> str:
    return f"{LEGACY_UNIQUE_ID_PREFIX}{unique_suffix}"


def _normalize_scene_creator_slug(raw: str) -> str:
    slug = str(raw or "").strip().lower()
    slug = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in slug)
    while "__" in slug:
        slug = slug.replace("__", "_")
    return slug.strip("_")


MAX_CUSTOM_SCENES_PER_CREATOR = 4


def normalize_scene_creator_slug(raw: str) -> str:
    return _normalize_scene_creator_slug(raw)


def count_custom_scenes_for_creator(
    configs: list[dict[str, Any]], creator_slug: str
) -> int:
    normalized = _normalize_scene_creator_slug(creator_slug)
    if not normalized:
        return 0
    count = 0
    for item in configs:
        if not isinstance(item, dict):
            continue
        config_id = str(item.get(CONF_ID) or "").strip().lower()
        if custom_scene_config_id_for_creator(config_id, normalized):
            count += 1
    return count


#: A scene's size, as SEC-42 and SEC-63 bound the other things a member writes.
MAX_SCENE_ENTITIES = 300
MAX_SCENE_BYTES = 128 * 1024


def assert_scene_size(config: Any) -> None:
    """Raise ValueError for a scene too large to keep in ``scenes.yaml``."""
    entities = config.get(CONF_ENTITIES) if isinstance(config, dict) else None
    if isinstance(entities, dict) and len(entities) > MAX_SCENE_ENTITIES:
        raise ValueError(f"A scene can hold at most {MAX_SCENE_ENTITIES} devices.")
    try:
        size = len(json.dumps(config, default=str))
    except (TypeError, ValueError, RecursionError):
        raise ValueError("This scene cannot be saved.") from None
    if size > MAX_SCENE_BYTES:
        raise ValueError("This scene is too large to save.")


async def assert_can_create_custom_scene(
    hass: HomeAssistant, scene_id: str, creator_slug: str
) -> None:
    """Raise ValueError when a new custom scene cannot be created."""
    config_key = str(scene_id or "").strip().lower()
    if not is_finest_custom_scene_config_id(config_key):
        raise ValueError("This is not one of your own scenes.")
    normalized = _normalize_scene_creator_slug(creator_slug)
    if not normalized:
        raise ValueError("Could not tell who created this scene.")
    if not custom_scene_config_id_for_creator(config_key, normalized):
        raise ValueError("You can only change your own scenes.")
    current = await _read_scene_configs(hass)
    if _get_scene_config_value(current, config_key) is not None:
        return
    if count_custom_scenes_for_creator(current, normalized) >= MAX_CUSTOM_SCENES_PER_CREATOR:
        raise ValueError(
            f"You can have at most {MAX_CUSTOM_SCENES_PER_CREATOR} custom scenes."
        )


def is_finest_preset_scene_config_id(config_id: str) -> bool:
    normalized = str(config_id or "").strip().lower()
    return any(
        normalized == default_scene_unique_id(suffix)
        or normalized == legacy_scene_unique_id(suffix)
        for suffix, _, _ in DEFAULT_SCENES
    )


def is_finest_custom_scene_config_id(config_id: str) -> bool:
    """A user-created scene id: ``finest_<nameslug>_<creator>`` (free-form) or the
    legacy ``finest_<presetsuffix>_<creator>`` form. Excludes the bootstrapped
    presets and anything not authored inside the app."""
    normalized = str(config_id or "").strip().lower()
    if not normalized.startswith(FINEST_SCENE_ID_PREFIX):
        return False
    if is_finest_preset_scene_config_id(normalized):
        return False
    rest = normalized[len(FINEST_SCENE_ID_PREFIX) :]
    name, sep, creator = rest.rpartition("_")
    return bool(name and sep and creator)


def custom_scene_config_id_for_creator(config_id: str, creator_slug: str) -> bool:
    """Whether [config_id] is a custom scene owned by [creator_slug].

    Robust to underscores in either the name or creator slug because the creator
    is matched as a known trailing token rather than parsed blindly."""
    normalized = str(config_id or "").strip().lower()
    creator = _normalize_scene_creator_slug(creator_slug)
    if not creator or not is_finest_custom_scene_config_id(normalized):
        return False
    tail = f"_{creator}"
    if not normalized.endswith(tail):
        return False
    name = normalized[len(FINEST_SCENE_ID_PREFIX) : -len(tail)]
    return bool(name)


def is_finest_managed_scene_config_id(config_id: str) -> bool:
    return is_finest_preset_scene_config_id(config_id) or is_finest_custom_scene_config_id(
        config_id
    )


def canonical_preset_scene_name(config_id: str) -> str | None:
    """Return the fixed friendly name for a built-in preset scene id."""
    normalized = str(config_id or "").strip().lower()
    for suffix, friendly_name, _ in DEFAULT_SCENES:
        if normalized in (
            default_scene_unique_id(suffix),
            legacy_scene_unique_id(suffix),
        ):
            return friendly_name
    return None


def resolve_preset_scene_entity_id(hass: HomeAssistant, unique_suffix: str) -> str | None:
    """Resolve the live entity id for a preset scene config id suffix."""
    registry = er.async_get(hass)
    for config_id in (
        default_scene_unique_id(unique_suffix),
        legacy_scene_unique_id(unique_suffix),
    ):
        entity_id = registry.async_get_entity_id(SCENE_DOMAIN, "homeassistant", config_id)
        if entity_id:
            return entity_id.lower()
        for entry in registry.entities.values():
            if entry.domain != SCENE_DOMAIN or entry.unique_id != config_id:
                continue
            return entry.entity_id.lower()

    for entity_id in (
        default_scene_entity_id(unique_suffix),
        f"scene.{legacy_scene_unique_id(unique_suffix)}",
    ):
        if hass.states.get(entity_id) is not None:
            return entity_id.lower()

    return None


def resolve_preset_scene_entity_ids(hass: HomeAssistant) -> list[str]:
    """Return preset scene entity ids that exist in HA (registry or state)."""
    out: list[str] = []
    seen: set[str] = set()
    for suffix, _, _ in DEFAULT_SCENES:
        entity_id = resolve_preset_scene_entity_id(hass, suffix)
        if not entity_id or entity_id in seen:
            continue
        seen.add(entity_id)
        out.append(entity_id)
    return out


async def _read_scene_configs(hass: HomeAssistant) -> list[dict[str, Any]]:
    path = hass.config.path(SCENE_CONFIG_PATH)

    def _read() -> list[dict[str, Any]]:
        if not os.path.isfile(path):
            return []
        current = load_yaml(path)
        if not isinstance(current, list):
            return []
        return current

    return await hass.async_add_executor_job(_read)


async def _write_scene_configs(hass: HomeAssistant, data: list[dict[str, Any]]) -> None:
    path = hass.config.path(SCENE_CONFIG_PATH)
    contents = dump(data)
    await hass.async_add_executor_job(write_utf8_file_atomic, path, contents)


def _get_scene_config_value(
    data: list[dict[str, Any]], config_key: str
) -> dict[str, Any] | None:
    return next((val for val in data if val.get(CONF_ID) == config_key), None)


def _write_scene_config_value(
    data: list[dict[str, Any]], config_key: str, new_value: dict[str, Any]
) -> None:
    updated_value = {CONF_ID: config_key}
    for key in (CONF_NAME, CONF_ICON, CONF_ENTITIES):
        if key in new_value:
            updated_value[key] = new_value[key]
    updated_value.update(new_value)

    updated = False
    for index, cur_value in enumerate(data):
        if cur_value.get(CONF_ID) == config_key:
            data[index] = updated_value
            updated = True
            break
    if not updated:
        data.append(updated_value)


async def _reload_scenes(hass: HomeAssistant) -> None:
    await hass.services.async_call(SCENE_DOMAIN, SERVICE_RELOAD, {}, blocking=True)


def _canonical_scene_entity_id(config_key: str) -> str:
    return f"{SCENE_DOMAIN}.{config_key}"


def _registry_entry_for_scene_config_id(registry, config_key: str):
    """Find the registry entry HA created for a scene config id (its unique_id)."""
    entity_id = registry.async_get_entity_id(SCENE_DOMAIN, "homeassistant", config_key)
    if entity_id:
        entry = registry.async_get(entity_id)
        if entry is not None:
            return entry
    for entry in registry.entities.values():
        if entry.domain == SCENE_DOMAIN and entry.unique_id == config_key:
            return entry
    return None


def _remove_scene_entity(hass: HomeAssistant, config_key: str) -> None:
    """Remove registry entries left after a yaml scene delete + reload.

    Without this, HA restores an unavailable orphan that cannot be edited
    ("Only scenes defined in scenes.yaml are editable").
    """
    registry = er.async_get(hass)
    removed: set[str] = set()
    entry = _registry_entry_for_scene_config_id(registry, config_key)
    if entry is not None:
        registry.async_remove(entry.entity_id)
        removed.add(entry.entity_id)
    canonical = _canonical_scene_entity_id(config_key)
    if canonical not in removed:
        existing = registry.async_get(canonical)
        if existing is not None:
            registry.async_remove(canonical)


def _ensure_canonical_scene_entity_id(hass: HomeAssistant, config_key: str) -> None:
    """Force a Finest custom scene's entity_id to match its stable config id.

    HA derives a YAML scene's entity_id from its (slugified) ``name`` the first
    time it is loaded, so a scene first saved as "New Scene" sticks to
    ``scene.new_scene`` forever. The app parses the scene type/creator from the
    entity_id, so we rename the reloaded entity to ``scene.<config_id>``.
    """
    if not is_finest_custom_scene_config_id(config_key):
        return
    registry = er.async_get(hass)
    target_entity_id = _canonical_scene_entity_id(config_key)
    entry = _registry_entry_for_scene_config_id(registry, config_key)
    if entry is None or entry.entity_id == target_entity_id:
        return
    existing = registry.async_get(target_entity_id)
    if existing is not None and existing.entity_id != entry.entity_id:
        _LOGGER.warning(
            "Finest: could not rename scene %s to %s because that name is "
            "already in use",
            entry.entity_id,
            target_entity_id,
        )
        return
    try:
        registry.async_update_entity(entry.entity_id, new_entity_id=target_entity_id)
    except (ValueError, KeyError) as exc:
        _LOGGER.warning(
            "Finest: could not rename scene %s to %s: %s",
            entry.entity_id,
            target_entity_id,
            exc,
        )


async def async_bootstrap_default_scenes(hass: HomeAssistant) -> bool:
    """Add the starting scenes to ``scenes.yaml`` (HA UI editable), each once.

    A starting scene the owner deleted stays deleted: Finest remembers which
    ones it added (``ha_changes`` flag ``default_scenes_added``) and never adds
    one again. Adding them is announced in the logbook."""
    from . import ha_changes  # noqa: PLC0415

    yaml_changed = False
    pending_names: list[str] = []
    already = {str(x) for x in (ha_changes.flag(hass, "default_scenes_added") or [])}
    seen = set(already)

    async with _scene_mutation_lock:
        current = await _read_scene_configs(hass)
        for suffix, friendly_name, icon in DEFAULT_SCENES:
            config_id = default_scene_unique_id(suffix)
            legacy_id = legacy_scene_unique_id(suffix)
            if _get_scene_config_value(current, config_id) is not None:
                seen.add(suffix)
                continue
            if _get_scene_config_value(current, legacy_id) is not None:
                seen.add(suffix)
                continue
            if suffix in already:
                continue
            _write_scene_config_value(
                current,
                config_id,
                {
                    CONF_NAME: friendly_name,
                    CONF_ICON: icon,
                    CONF_ENTITIES: {},
                },
            )
            pending_names.append(friendly_name)
            seen.add(suffix)
            yaml_changed = True
        if yaml_changed:
            await _write_scene_configs(hass, current)

    if seen != already:
        await ha_changes.async_set_flag(hass, "default_scenes_added", sorted(seen))

    if not yaml_changed:
        return False

    await _reload_scenes(hass)
    ha_changes.log_entry(
        hass,
        "Finest added its starting scenes to scenes.yaml: " + ", ".join(pending_names),
    )
    return True


async def get_scene_config(
    hass: HomeAssistant,
    *,
    scene_id: str | None = None,
    entity_id: str | None = None,
) -> dict[str, Any] | None:
    """Read a scene definition from ``scenes.yaml``."""
    config_key = str(scene_id or "").strip()
    ent_id = str(entity_id or "").strip().lower()

    if ent_id.startswith("scene."):
        registry = er.async_get(hass)
        entry = registry.async_get(ent_id)
        if entry is not None and entry.unique_id:
            config_key = str(entry.unique_id).strip()
        elif not config_key:
            object_id = ent_id.split(".", 1)[1].strip().lower()
            if is_finest_managed_scene_config_id(object_id):
                config_key = object_id

    if not config_key:
        return None

    current = await _read_scene_configs(hass)
    value = _get_scene_config_value(current, config_key)
    return dict(value) if isinstance(value, dict) else None


def may_create_custom_scene_for_user_type(user_type: str) -> bool:
    """Guests may view scenes but cannot create new custom scenes."""
    return str(user_type or "").strip().lower() != "guest"


async def upsert_scene_config(
    hass: HomeAssistant,
    scene_id: str,
    config: dict[str, Any],
    *,
    creator_slug: str = "",
) -> str:
    """Create or update a scene in ``scenes.yaml`` and reload.

    ``creator_slug`` names the member making a new custom scene, whose number
    of scenes is limited."""
    config_key = str(scene_id or "").strip()
    if not config_key:
        raise ValueError("No scene was selected.")
    assert_scene_size(config)

    payload = dict(config)
    payload[CONF_ID] = config_key
    if CONF_NAME not in payload:
        raise ValueError("Enter a name.")
    canonical_name = canonical_preset_scene_name(config_key)
    if canonical_name is not None:
        payload[CONF_NAME] = canonical_name
    payload.setdefault(CONF_ENTITIES, {})
    # Home Assistant validates scenes.yaml as one entry: a single scene it
    # refuses (a key it does not know, entities that are not a mapping, a bad
    # entity id) takes every scene in the home away at the reload below. So
    # the scene is checked with Home Assistant's own schema before it is
    # written, on a copy, because that schema rewrites what it is given.
    try:
        HA_SCENE_PLATFORM_SCHEMA(
            {"platform": "homeassistant", "states": [copy.deepcopy(payload)]}
        )
    except vol.Invalid as err:
        raise ValueError(f"This scene cannot be saved: {err}") from err

    async with _scene_mutation_lock:
        current = await _read_scene_configs(hass)
        creator = _normalize_scene_creator_slug(creator_slug)
        if (
            creator
            and _get_scene_config_value(current, config_key) is None
            and count_custom_scenes_for_creator(current, creator)
            >= MAX_CUSTOM_SCENES_PER_CREATOR
        ):
            # Counted again under the lock: saves sent together all passed the
            # first count (INTF-14).
            raise ValueError(
                f"You can have at most {MAX_CUSTOM_SCENES_PER_CREATOR} custom scenes."
            )
        _write_scene_config_value(current, config_key, payload)
        await _write_scene_configs(hass, current)

    await _reload_scenes(hass)
    _ensure_canonical_scene_entity_id(hass, config_key)
    return config_key


def _delete_scene_config_value(
    data: list[dict[str, Any]], config_key: str
) -> None:
    index = next(
        idx for idx, val in enumerate(data) if val.get(CONF_ID) == config_key
    )
    data.pop(index)


async def delete_scene_config(hass: HomeAssistant, scene_id: str) -> None:
    """Delete a custom Finest scene from ``scenes.yaml`` and reload."""
    config_key = str(scene_id or "").strip().lower()
    if not config_key:
        raise ValueError("No scene was selected.")
    if is_finest_preset_scene_config_id(config_key):
        raise ValueError("Built-in scenes cannot be deleted.")
    if not is_finest_custom_scene_config_id(config_key):
        raise ValueError("Only your own Finest scenes can be deleted.")

    async with _scene_mutation_lock:
        current = await _read_scene_configs(hass)
        if _get_scene_config_value(current, config_key) is None:
            raise KeyError(config_key)
        _delete_scene_config_value(current, config_key)
        await _write_scene_configs(hass, current)

    await _reload_scenes(hass)
    _remove_scene_entity(hass, config_key)


async def list_finest_custom_scene_config_ids(hass: HomeAssistant) -> list[str]:
    """Return config ids for user-created Finest custom scenes in ``scenes.yaml``."""
    configs = await list_finest_custom_scene_configs(hass)
    return [str(item["scene_id"]) for item in configs]


async def list_finest_custom_scene_configs(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Return custom Finest scene rows from ``scenes.yaml``."""
    current = await _read_scene_configs(hass)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for val in current:
        if not isinstance(val, dict):
            continue
        config_id = str(val.get(CONF_ID) or "").strip().lower()
        if not config_id or not is_finest_custom_scene_config_id(config_id):
            continue
        if config_id in seen:
            continue
        seen.add(config_id)
        out.append(
            {
                "scene_id": config_id,
                "entity_id": f"scene.{config_id}",
                "name": str(val.get(CONF_NAME) or "").strip(),
                "icon": str(val.get(CONF_ICON) or "").strip(),
            }
        )
    out.sort(key=lambda item: str(item["scene_id"]))
    return out


def slot_allows_entity_id(
    slot: dict[str, Any] | None,
    entity_id: str,
    *,
    fail_closed_without_slot: bool = False,
    area_id_of: Callable[[str], str | None] | None = None,
) -> bool:
    """Whether an invite slot grants control of ``entity_id``.

    A limited slot (``permissions_mode: scoped``) allows three things: single
    devices (``allowed_entity_ids``), kinds of device (``allowed_domains``) and
    rooms (``allowed_area_ids``). Rooms need ``area_id_of``, which answers the
    room that counts for an entity: its device's area, Home Assistant's own
    rule for group policies (``member_access.entity_area_id``). Without it,
    rooms allow nothing -- the caller has no registry to ask, and guessing
    would widen access.

    This is the one checker behind every allowlist decision Finest makes: the
    member's Home Assistant group policy (``member_access.member_policy``
    picks the scenes it adds with it), scheduled toggles, scene saves and the
    household dashboard filter.
    """
    eid = str(entity_id or "").strip().lower()
    if not eid or "." not in eid:
        return False
    if slot is None:
        return not fail_closed_without_slot
    mode = str(slot.get("permissions_mode") or "all")
    if mode != "scoped":
        return True
    allowed_entities = {
        str(e).strip().lower()
        for e in (slot.get("allowed_entity_ids") or [])
        if str(e).strip()
    }
    if eid in allowed_entities:
        return True
    domain = eid.split(".", 1)[0]
    allowed_domains = {
        str(d).strip().lower()
        for d in (slot.get("allowed_domains") or [])
        if str(d).strip()
    }
    if domain in allowed_domains:
        return True
    if area_id_of is None:
        return False
    allowed_areas = {
        str(a).strip().lower()
        for a in (slot.get("allowed_area_ids") or [])
        if str(a).strip()
    }
    if not allowed_areas:
        return False
    try:
        area = area_id_of(eid)
    except Exception:  # noqa: BLE001 - a registry hiccup must not widen access
        return False
    return bool(area) and str(area).strip().lower() in allowed_areas


def validate_scene_entities_for_access(
    entities: Any,
    slot: dict[str, Any] | None,
    *,
    unrestricted: bool,
    area_id_of: Callable[[str], str | None] | None = None,
) -> None:
    """Reject scene configs that reference devices outside the session scope."""
    if unrestricted:
        return
    if not isinstance(entities, dict):
        return
    disallowed: list[str] = []
    for raw_eid in entities:
        eid = str(raw_eid or "").strip().lower()
        if not eid:
            continue
        if not slot_allows_entity_id(
            slot, eid, fail_closed_without_slot=True, area_id_of=area_id_of
        ):
            disallowed.append(eid)
    if disallowed:
        preview = ", ".join(sorted(disallowed)[:5])
        suffix = "..." if len(disallowed) > 5 else ""
        raise ValueError(
            f"Scene includes devices you do not have access to: {preview}{suffix}"
        )
