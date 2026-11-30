"""Privileged HA operations for Finest owners who are not HA administrators."""

from __future__ import annotations

import asyncio
import base64
import datetime
import io
import logging
import os
import re
import uuid
from typing import Any

import voluptuous as vol

from homeassistant.components.automation import DOMAIN as AUTOMATION_DOMAIN
from homeassistant.components.automation.config import async_validate_config_item
from homeassistant.config import AUTOMATION_CONFIG_PATH
from homeassistant.const import CONF_ID, SERVICE_RELOAD
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    category_registry as category_reg,
    config_validation as cv,
    entity_registry as er,
    script,
)
from homeassistant.helpers.condition import async_validate_conditions_config
from homeassistant.helpers.trigger import async_validate_trigger_config
from homeassistant.util.file import write_utf8_file_atomic
from homeassistant.util.yaml import dump, load_yaml

_LOGGER = logging.getLogger(__name__)

_automation_mutation_lock = asyncio.Lock()

# Avoid re-parsing automations.yaml on every get_automation_config fan-out.
_automation_configs_cache: list[dict[str, Any]] | None = None
_automation_configs_cache_path: str | None = None
_automation_configs_cache_mtime_ns: int | None = None


def _file_mtime_ns(path: str) -> int | None:
    try:
        if not os.path.isfile(path):
            return None
        return os.stat(path).st_mtime_ns
    except OSError:
        return None


async def _read_automation_configs(hass: HomeAssistant) -> list[dict[str, Any]]:
    global _automation_configs_cache, _automation_configs_cache_path
    global _automation_configs_cache_mtime_ns

    path = hass.config.path(AUTOMATION_CONFIG_PATH)
    mtime_ns = _file_mtime_ns(path)
    if (
        _automation_configs_cache is not None
        and _automation_configs_cache_path == path
        and _automation_configs_cache_mtime_ns == mtime_ns
    ):
        # Shallow list copy so callers can mutate structure without corrupting cache.
        return list(_automation_configs_cache)

    def _read() -> list[dict[str, Any]]:
        if not os.path.isfile(path):
            return []
        current = load_yaml(path)
        if not isinstance(current, list):
            return []
        return current

    loaded = await hass.async_add_executor_job(_read)
    _automation_configs_cache = loaded
    _automation_configs_cache_path = path
    _automation_configs_cache_mtime_ns = mtime_ns if mtime_ns is not None else _file_mtime_ns(path)
    return list(loaded)


async def _write_automation_configs(hass: HomeAssistant, data: list[dict[str, Any]]) -> None:
    path = hass.config.path(AUTOMATION_CONFIG_PATH)
    contents = dump(data)
    await hass.async_add_executor_job(write_utf8_file_atomic, path, contents)
    # Keep cache aligned with the just-written payload.
    global _automation_configs_cache, _automation_configs_cache_path
    global _automation_configs_cache_mtime_ns
    _automation_configs_cache = list(data)
    _automation_configs_cache_path = path
    _automation_configs_cache_mtime_ns = _file_mtime_ns(path)


def _timedelta_to_ha_offset(value: datetime.timedelta) -> str:
    total = int(value.total_seconds())
    sign = "-" if total < 0 else "+"
    total = abs(total)
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{sign}{hours:02d}:{minutes:02d}:{seconds:02d}"


def _time_to_ha_time(value: datetime.time) -> str:
    return value.strftime("%H:%M:%S")


def _sanitize_automation_config_for_yaml(value: Any) -> Any:
    """Convert HA-validated values into YAML-safe automation config."""
    if isinstance(value, datetime.timedelta):
        return _timedelta_to_ha_offset(value)
    if isinstance(value, datetime.time):
        return _time_to_ha_time(value)
    if isinstance(value, dict):
        return {key: _sanitize_automation_config_for_yaml(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_sanitize_automation_config_for_yaml(item) for item in value]
    return value


_IMAGE_UPLOAD_DOMAIN = "image_upload"
_IMAGE_MAX_BYTES = 10 * 1024 * 1024
_IMAGE_CONTENT_TYPES = {
    "image/jpeg": "photo.jpg",
    "image/png": "photo.png",
    "image/gif": "photo.gif",
}


class _BytesUploadFile:
    """Minimal stand-in for aiohttp ``FileField`` used by image_upload storage."""

    def __init__(self, data: bytes, content_type: str, filename: str) -> None:
        self.file = io.BytesIO(data)
        self.content_type = content_type
        self.filename = filename


def _get_automation_config_value(
    data: list[dict[str, Any]], config_key: str
) -> dict[str, Any] | None:
    return next((val for val in data if val.get(CONF_ID) == config_key), None)


def _write_automation_config_value(
    data: list[dict[str, Any]], config_key: str, new_value: dict[str, Any]
) -> None:
    updated_value = {CONF_ID: config_key}
    for key in (
        "alias",
        "description",
        "triggers",
        "trigger",
        "conditions",
        "condition",
        "actions",
        "action",
    ):
        if key in new_value:
            updated_value[key] = new_value[key]
    updated_value.update(new_value)

    updated = False
    for index, cur_value in enumerate(data):
        if CONF_ID not in cur_value:
            cur_value[CONF_ID] = uuid.uuid4().hex
        elif cur_value[CONF_ID] == config_key:
            data[index] = updated_value
            updated = True

    if not updated:
        data.append(updated_value)


def _delete_automation_config_value(
    data: list[dict[str, Any]], config_key: str
) -> None:
    index = next(
        idx for idx, val in enumerate(data) if val.get(CONF_ID) == config_key
    )
    data.pop(index)


async def _reload_automation(hass: HomeAssistant, automation_id: str) -> None:
    await hass.services.async_call(
        AUTOMATION_DOMAIN, SERVICE_RELOAD, {CONF_ID: automation_id}
    )


async def _remove_automation_entity(hass: HomeAssistant, config_key: str) -> None:
    ent_reg = er.async_get(hass)
    entity_id = ent_reg.async_get_entity_id(
        AUTOMATION_DOMAIN, AUTOMATION_DOMAIN, config_key
    )
    if entity_id is not None:
        ent_reg.async_remove(entity_id)


def _condition_entries(config: dict[str, Any]) -> list[Any]:
    raw = config.get("conditions")
    if raw is None:
        raw = config.get("condition")
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        return [raw]
    return []


def _total_condition_count(config: dict[str, Any]) -> int:
    total = 0
    for entry in _condition_entries(config):
        if not isinstance(entry, dict):
            continue
        kind = entry.get("condition")
        if kind in ("and", "or"):
            nested = entry.get("conditions")
            if isinstance(nested, list):
                for child in nested:
                    if isinstance(child, dict):
                        total += 1
            continue
        total += 1
    return total


def _resolve_automation_config_for_read(
    yaml_config: dict[str, Any] | None,
    raw_from_entity: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Prefer the config source with the most conditions (HA runtime over stale YAML)."""
    raw_sanitized = (
        _sanitize_automation_config_for_yaml(raw_from_entity)
        if raw_from_entity is not None
        else None
    )
    if yaml_config is None:
        return raw_sanitized
    if raw_sanitized is None:
        return dict(yaml_config)

    yaml_count = _total_condition_count(yaml_config)
    raw_count = _total_condition_count(raw_sanitized)
    if raw_count > yaml_count:
        return raw_sanitized
    return dict(yaml_config)


async def get_automation_config(
    hass: HomeAssistant,
    *,
    automation_id: str | None = None,
    entity_id: str | None = None,
) -> dict[str, Any] | None:
    """Read automation YAML config by config id or loaded entity id."""
    config_id = str(automation_id or "").strip()
    ent_id = str(entity_id or "").strip().lower()

    raw_from_entity: dict[str, Any] | None = None
    if ent_id.startswith("automation."):
        from homeassistant.components.automation import DATA_COMPONENT  # noqa: PLC0415

        component = hass.data.get(DATA_COMPONENT)
        if component is not None:
            automation = component.get_entity(ent_id)
            if automation is not None and automation.raw_config is not None:
                raw_from_entity = dict(automation.raw_config)
                if not config_id:
                    config_id = str(raw_from_entity.get("id") or "").strip()

    yaml_config: dict[str, Any] | None = None
    if config_id:
        current = await _read_automation_configs(hass)
        value = _get_automation_config_value(current, config_id)
        if isinstance(value, dict):
            yaml_config = dict(value)

    resolved = _resolve_automation_config_for_read(yaml_config, raw_from_entity)
    if resolved is not None:
        return resolved

    return None


async def upsert_automation_config(
    hass: HomeAssistant,
    automation_id: str,
    config: dict[str, Any],
) -> str:
    """Create or update an automation in ``automations.yaml`` and reload it."""
    config_key = str(automation_id or "").strip()
    if not config_key:
        raise ValueError("No automation was selected.")

    if automation_description_is_wizard(config.get("description")):
        # An older app build still writes Finest's old group ids.
        config = rewrite_legacy_group_ids(config)
    await async_validate_config_item(hass, config_key, dict(config))
    # Validation normalizes to Python types (time, timedelta) that YAML cannot
    # represent — persist the original wire-format config the app compiled.
    payload = _sanitize_automation_config_for_yaml(dict(config))
    if CONF_ID not in payload:
        payload[CONF_ID] = config_key

    async with _automation_mutation_lock:
        current = await _read_automation_configs(hass)
        _write_automation_config_value(current, config_key, payload)
        await _write_automation_configs(hass, current)

    await _reload_automation(hass, config_key)
    return config_key


async def delete_automation_config(hass: HomeAssistant, automation_id: str) -> None:
    """Delete an automation from ``automations.yaml`` and remove its entity."""
    config_key = str(automation_id or "").strip()
    if not config_key:
        raise ValueError("No automation was selected.")

    async with _automation_mutation_lock:
        current = await _read_automation_configs(hass)
        if _get_automation_config_value(current, config_key) is None:
            raise KeyError(config_key)
        _delete_automation_config_value(current, config_key)
        await _write_automation_configs(hass, current)

    await _remove_automation_entity(hass, config_key)


def automation_entity_id_for_config(hass: HomeAssistant, config_id: str) -> str | None:
    """The entity id the registry holds for an automation config id, if any."""
    config_key = str(config_id or "").strip()
    if not config_key:
        return None
    return er.async_get(hass).async_get_entity_id(
        AUTOMATION_DOMAIN, AUTOMATION_DOMAIN, config_key
    )


async def async_wait_automation_entity(
    hass: HomeAssistant,
    config_id: str,
    *,
    timeout: float = 10.0,
) -> str | None:
    """Wait for an automation's registry entry after ``automation.reload``.

    The reload is fired without blocking, so the entry does not exist the
    instant the YAML is written. Returns its entity id, or ``None`` if it did
    not appear within ``timeout`` seconds.
    """
    config_key = str(config_id or "").strip()
    if not config_key:
        return None
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.0, timeout)
    while True:
        current = automation_entity_id_for_config(hass, config_key)
        if current:
            return current
        if loop.time() >= deadline:
            _LOGGER.debug(
                "Finest: automation %s did not register within %.0fs",
                config_key,
                timeout,
            )
            return None
        await asyncio.sleep(0.25)


async def async_place_saved_automation(
    hass: HomeAssistant,
    config_id: str,
    *,
    created: bool,
    category_name: str | None,
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Finish an app save on this side: find the entity, pin it, file it.

    Without this the app had to poll ``get_states`` and the entity registry
    until the reloaded automation showed up, then make two more round trips to
    create and assign its category -- long enough that the save spinner looked
    stuck (app#33).

    A new automation gets the entity id ``automation.<config id>``, which the
    app already bakes into its notify calls and notification settings. An
    existing one keeps whatever id it has: renaming it would break dashboard
    tiles and drafts that name it.

    Returns ``entity_id`` (``None`` if the automation never registered),
    ``category_id`` and ``category_assigned``. Never raises: the YAML is
    already written, so a failure here must not turn the save into an error.
    """
    config_key = str(config_id or "").strip()
    result: dict[str, Any] = {
        "entity_id": None,
        "category_id": None,
        "category_assigned": False,
    }
    if not config_key:
        return result
    try:
        if created:
            entity_id = await async_bind_automation_entity(
                hass,
                config_key,
                f"{AUTOMATION_DOMAIN}.{config_key}",
                timeout=timeout,
            )
        else:
            entity_id = await async_wait_automation_entity(
                hass, config_key, timeout=timeout
            )
    except Exception:  # noqa: BLE001 - the save itself already succeeded
        _LOGGER.exception("Finest: could not find automation %s", config_key)
        return result
    result["entity_id"] = entity_id
    name = str(category_name or "").strip()
    if not entity_id or not name:
        return result
    try:
        category_id = await ensure_category_id(
            hass, scope=AUTOMATION_DOMAIN, category_name=name
        )
        result["category_id"] = category_id
        await update_entity_categories(
            hass,
            entity_id=entity_id,
            categories={AUTOMATION_DOMAIN: category_id},
        )
        result["category_assigned"] = True
    except Exception:  # noqa: BLE001 - the app retries the category itself
        _LOGGER.exception(
            "Finest: could not file automation %s under %s", config_key, name
        )
    icon = WIZARD_CATEGORY_ICONS.get(name.lower())
    if icon:
        try:
            set_entity_icon_if_unset(hass, entity_id=entity_id, icon=icon)
        except Exception:  # noqa: BLE001 - an icon never fails a save
            _LOGGER.exception("Finest: could not set the icon of %s", entity_id)
    return result


#: The icon an automation made in the app gets in Home Assistant, by the app
#: section's category (``AutomationSectionDefinition.haCategoryName`` in the
#: app, which shows the same icon for one saved before this existed). Keys are
#: lower case.
WIZARD_CATEGORY_ICONS: dict[str, str] = {
    "climate": "mdi:thermostat",
    "lights": "mdi:lightbulb",
    "power": "mdi:power-plug",
    "shutters": "mdi:window-shutter",
    "scenes": "mdi:palette",
    "security": "mdi:shield-home",
}


def set_entity_icon_if_unset(hass: HomeAssistant, *, entity_id: str, icon: str) -> bool:
    """Give ``entity_id`` ``icon`` in the entity registry unless it has one.

    An icon already there is the household's own choice (or ours from an
    earlier save) and is left alone. Returns whether it set one.
    """
    ent_id = str(entity_id or "").strip()
    value = str(icon or "").strip()
    if not ent_id or not value:
        return False
    ent_reg = er.async_get(hass)
    entry = ent_reg.async_get(ent_id)
    if entry is None or entry.icon:
        return False
    ent_reg.async_update_entity(ent_id, icon=value)
    return True


async def async_bind_automation_entity(
    hass: HomeAssistant,
    config_id: str,
    desired_entity_id: str,
    *,
    timeout: float = 10.0,
) -> str | None:
    """Wait for a reloaded automation's registry entry and pin its entity id.

    Home Assistant derives an automation's entity id from its **alias**, not
    from its config id: an automation aliased "Washing machine (Finest)" lands
    at ``automation.washing_machine_finest``. Anything that needs to name that
    automation afterwards — assigning its category, or the ``automation_entity_id``
    baked into a notify call so per-account mutes can match — would otherwise be
    guessing, and guessing wrong.

    Renaming the registry entry once, to an id derived from the config id, makes
    those references true and keeps them stable when the appliance is renamed
    later (Home Assistant does not re-derive the id of an existing entry).

    The wait exists because ``automation.reload`` is fired without blocking, so
    the entry does not exist the instant the YAML is written. Returns the entity
    id in force, or ``None`` if the automation never appeared.
    """
    config_key = str(config_id or "").strip()
    desired = str(desired_entity_id or "").strip().lower()
    if not config_key or not desired:
        return None

    current = await async_wait_automation_entity(hass, config_key, timeout=timeout)
    if not current:
        return None
    ent_reg = er.async_get(hass)
    if current == desired:
        return current

    if ent_reg.async_get(desired) is not None:
        # Something else already owns the id we wanted. Renaming over it would
        # be worse than living with the mismatch, so report what is real.
        _LOGGER.warning(
            "Finest: the name %s is already used by something else, so "
            "automation %s keeps the name %s",
            desired,
            config_key,
            current,
        )
        return current

    try:
        ent_reg.async_update_entity(current, new_entity_id=desired)
    except (ValueError, KeyError):
        _LOGGER.warning("Finest: could not rename %s to %s", current, desired)
        return current
    return desired


async def validate_automation_config_sections(
    hass: HomeAssistant,
    *,
    triggers: Any | None = None,
    conditions: Any | None = None,
    actions: Any | None = None,
) -> dict[str, dict[str, Any]]:
    """Mirror HA ``validate_config`` websocket output for automation sections."""
    result: dict[str, dict[str, Any]] = {}

    for key, schema, validator in (
        ("triggers", cv.TRIGGER_SCHEMA, async_validate_trigger_config),
        ("conditions", cv.CONDITIONS_SCHEMA, async_validate_conditions_config),
        ("actions", cv.SCRIPT_SCHEMA, script.async_validate_actions_config),
    ):
        raw = {"triggers": triggers, "conditions": conditions, "actions": actions}[key]
        if raw is None:
            continue
        try:
            if key == "actions":
                await validator(hass, raw)
            else:
                await validator(hass, raw)
            result[key] = {"valid": True, "error": None}
        except (vol.Invalid, Exception) as err:
            result[key] = {"valid": False, "error": str(err)}

    return result


async def ensure_category_id(
    hass: HomeAssistant,
    *,
    scope: str,
    category_name: str,
) -> str:
    """Return an existing category id or create one in the category registry."""
    normalized_scope = str(scope or "").strip().lower()
    normalized_name = str(category_name or "").strip()
    if not normalized_scope or not normalized_name:
        raise ValueError("Enter a name for the category.")

    registry = category_reg.async_get(hass)
    for category_id, entry in registry.categories.get(normalized_scope, {}).items():
        if entry.name.strip().lower() == normalized_name.lower():
            return category_id

    created = registry.async_create(name=normalized_name, scope=normalized_scope)
    return created.category_id


async def update_entity_categories(
    hass: HomeAssistant,
    *,
    entity_id: str,
    categories: dict[str, str],
) -> None:
    """Assign category ids on an entity registry row."""
    ent_id = str(entity_id or "").strip()
    if not ent_id:
        raise ValueError("No entity was selected.")
    if not categories:
        raise ValueError("Choose a category.")

    ent_reg = er.async_get(hass)
    if ent_reg.async_get(ent_id) is None:
        raise KeyError(ent_id)
    ent_reg.async_update_entity(ent_id, categories=dict(categories))


async def upload_image_bytes(
    hass: HomeAssistant,
    *,
    content_type: str,
    filename: str,
    file_data: bytes,
) -> dict[str, Any]:
    """Store an image via the HA ``image_upload`` storage collection."""
    ctype = str(content_type or "").strip().lower()
    if ctype not in _IMAGE_CONTENT_TYPES:
        raise ValueError("Only JPEG, PNG and GIF images can be used.")
    if not file_data:
        raise ValueError("The image is empty.")
    if len(file_data) > _IMAGE_MAX_BYTES:
        raise ValueError("The image is too large.")

    collection = hass.data.get(_IMAGE_UPLOAD_DOMAIN)
    if collection is None:
        raise RuntimeError("Image uploads are not available in this Home Assistant.")

    upload_name = str(filename or _IMAGE_CONTENT_TYPES[ctype]).strip() or _IMAGE_CONTENT_TYPES[ctype]
    upload_file = _BytesUploadFile(file_data, ctype, upload_name)
    item = await collection.async_create_item({"file": upload_file})
    image_id = str(item.get(CONF_ID) or item.get("id") or "").strip()
    if not image_id:
        raise RuntimeError("The image could not be saved.")
    return {
        "id": image_id,
        "content_type": item.get("content_type", ctype),
        "name": item.get("name", upload_name),
        "ha_path": f"/api/image/serve/{image_id}/original",
    }


WIZARD_DESCRIPTION_PREFIX = "finest_app:wizard:"


def automation_description_is_wizard(description: Any) -> bool:
    return str(description or "").strip().startswith(WIZARD_DESCRIPTION_PREFIX)


def _config_id_from_automation_item(item: dict[str, Any]) -> str:
    cid = str(item.get(CONF_ID) or "").strip()
    if cid:
        return cid
    alias = str(item.get("alias") or "").strip()
    if alias:
        import re

        slug = re.sub(r"[^a-z0-9]+", "_", alias.lower()).strip("_")
        if slug:
            return slug
    return ""


def _section_id_from_wizard_description(description: Any) -> str:
    desc = str(description or "").strip()
    if not desc.startswith(WIZARD_DESCRIPTION_PREFIX):
        return ""
    rest = desc.removeprefix(WIZARD_DESCRIPTION_PREFIX)
    return rest.split(":", 1)[0].strip().lower()


def _trigger_type_from_config(config: dict[str, Any]) -> str:
    triggers = config.get("triggers")
    if triggers is None:
        triggers = config.get("trigger")
    if not isinstance(triggers, list):
        triggers = [triggers] if isinstance(triggers, dict) else []
    for trigger in triggers:
        if not isinstance(trigger, dict):
            continue
        platform = str(trigger.get("platform") or "").strip()
        if platform == "zone":
            event = str(trigger.get("event") or "").strip().lower()
            return "someone_leaves_home" if event == "leave" else "someone_arrives_home"
        if platform in {"time", "time_at"}:
            return "time"
        if platform == "numeric_state":
            return "temperature_threshold"
        if platform == "state":
            return "sensor_event"
    return "sensor_event"


def _action_target_entity_ids(config: dict[str, Any]) -> list[str]:
    """Collect every action-target entity_id from an automation config.

    Walks ``choose`` / nested ``sequence`` so climate wizard mismatch-gated
    actions (entity under ``choose`` → ``sequence`` → ``target``) are found.
    """
    actions = config.get("actions")
    if actions is None:
        actions = config.get("action")
    stack: list[Any] = []
    if isinstance(actions, list):
        stack.extend(actions)
    elif isinstance(actions, dict):
        stack.append(actions)
    found: list[str] = []
    seen: set[str] = set()

    def _add(raw: Any) -> None:
        if isinstance(raw, str):
            text = raw.strip()
            if not text:
                return
            key = text.casefold()
            if key in seen:
                return
            seen.add(key)
            found.append(text)
            return
        if isinstance(raw, list):
            for item in raw:
                _add(item)

    while stack:
        action = stack.pop(0)
        if not isinstance(action, dict):
            continue
        target = action.get("target")
        if isinstance(target, dict):
            _add(target.get("entity_id"))
        elif isinstance(target, str):
            _add(target)
        _add(action.get("entity_id"))
        for key in ("sequence", "actions", "action"):
            nested = action.get(key)
            if isinstance(nested, list):
                stack[:0] = nested
            elif isinstance(nested, dict):
                stack.insert(0, nested)
        choose = action.get("choose")
        if isinstance(choose, list):
            for branch in choose:
                if isinstance(branch, dict):
                    seq = branch.get("sequence")
                    if isinstance(seq, list):
                        stack[:0] = seq
                    default = branch.get("default")
                    if isinstance(default, list):
                        stack[:0] = default
                    elif isinstance(default, dict):
                        stack.insert(0, default)
        default = action.get("default")
        if isinstance(default, list):
            stack[:0] = default
        elif isinstance(default, dict):
            stack.insert(0, default)
    return found


async def _collect_wizard_automations(
    hass: HomeAssistant,
) -> list[tuple[str, dict[str, Any]]]:
    """Return [(entity_id, config)] for automations created in the app wizard."""
    by_entity: dict[str, dict[str, Any]] = {}
    ent_reg = er.async_get(hass)

    from homeassistant.components.automation import DATA_COMPONENT  # noqa: PLC0415

    component = hass.data.get(DATA_COMPONENT)
    if component is not None:
        for entity in component.entities:
            raw = getattr(entity, "raw_config", None)
            if not isinstance(raw, dict):
                continue
            if not automation_description_is_wizard(raw.get("description")):
                continue
            by_entity[entity.entity_id] = dict(raw)

    configs = await _read_automation_configs(hass)
    uid_to_entity_id: dict[str, str] = {}
    for entry in ent_reg.entities.values():
        if entry.domain != AUTOMATION_DOMAIN:
            continue
        uid = str(entry.unique_id or "").strip()
        if uid:
            uid_to_entity_id[uid] = entry.entity_id

    for item in configs:
        if not isinstance(item, dict):
            continue
        if not automation_description_is_wizard(item.get("description")):
            continue
        config_id = _config_id_from_automation_item(item)
        if not config_id:
            continue
        entity_id = f"automation.{config_id}"
        matched_registry = False
        registry_entity_id = uid_to_entity_id.get(config_id)
        if registry_entity_id:
            entity_id = registry_entity_id
            matched_registry = True
        if entity_id not in by_entity:
            by_entity[entity_id] = dict(item)
        elif matched_registry:
            by_entity[entity_id] = dict(item)

    return sorted(by_entity.items(), key=lambda pair: pair[0])


async def list_wizard_automation_summaries(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Read-only wizard automation display metadata for all household users."""
    rows: list[dict[str, Any]] = []
    for entity_id, config in await _collect_wizard_automations(hass):
        description = config.get("description")
        section_id = _section_id_from_wizard_description(description)
        alias = str(config.get("alias") or "").strip()
        target_ids = _action_target_entity_ids(config)
        rows.append(
            {
                "entity_id": entity_id,
                "alias": alias,
                "section_id": section_id,
                "trigger_type": _trigger_type_from_config(config),
                "target_entity_id": target_ids[0] if target_ids else "",
                "target_entity_ids": target_ids,
                "description": str(description or "").strip(),
            }
        )
    return rows


async def list_wizard_automation_entity_ids(hass: HomeAssistant) -> list[str]:
    """Entity ids for automations created in the Finest in-app wizard."""
    return sorted(entity_id for entity_id, _ in await _collect_wizard_automations(hass))


def decode_base64_file_data(raw: str) -> bytes:
    """Decode base64 image payload from the app."""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("The image is empty.")
    try:
        return base64.b64decode(text, validate=True)
    except Exception as exc:
        raise ValueError("The image could not be read.") from exc


_LEGACY_GROUP_RE = re.compile(r"\bgroup\.(residents|guests)\b")


def rewrite_legacy_group_ids(value: Any) -> Any:
    """``group.residents`` / ``group.guests`` -> Finest's own group ids, in a
    Finest-made automation (ids and templates alike). Finest used to keep its
    person groups under the household-style ids, overwriting any group of the
    household's own; automations the app made then still name them."""
    from .session_storage import LEGACY_GROUP_IDS  # noqa: PLC0415

    if isinstance(value, str):
        return _LEGACY_GROUP_RE.sub(lambda m: LEGACY_GROUP_IDS[m.group(0)], value)
    if isinstance(value, list):
        return [rewrite_legacy_group_ids(v) for v in value]
    if isinstance(value, dict):
        return {k: rewrite_legacy_group_ids(v) for k, v in value.items()}
    return value


async def async_migrate_wizard_group_ids(hass: HomeAssistant) -> list[str]:
    """Once per start: rewrite the old group ids in automations the app made
    (description ``finest_app:wizard:``). Automations anyone else wrote are
    not touched. Returns the ids of the automations changed."""
    changed: list[str] = []
    async with _automation_mutation_lock:
        current = await _read_automation_configs(hass)
        updated: list[dict[str, Any]] = []
        for item in current:
            if isinstance(item, dict) and automation_description_is_wizard(
                item.get("description")
            ):
                rewritten = rewrite_legacy_group_ids(item)
                if rewritten != item:
                    changed.append(str(item.get(CONF_ID) or ""))
                    item = rewritten
            updated.append(item)
        if changed:
            await _write_automation_configs(hass, updated)
    for automation_id in changed:
        try:
            await _reload_automation(hass, automation_id)
        except Exception:  # noqa: BLE001 - the file is right; HA reads it at start
            _LOGGER.debug("Finest: could not reload automation %s", automation_id, exc_info=True)
    return changed
