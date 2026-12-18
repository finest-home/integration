"""First-run setup from the app: which devices the household sees.

The panel's Devices tab builds its device list in the browser and saves whole
lists (``save_integration_admin_settings``). The app's setup screens use these
two commands instead, so the rules for what switching a device on means live
here, next to the rest of the visibility logic:

- ``finest_app/get_setup_devices``: every device worth showing, grouped by
  room, each marked shown or not.
- ``finest_app/set_devices_shown``: switch devices on or off. On adds every
  entity of the device to ``related_entities_allowlist`` and the device to
  ``related_enabled_device_ids``: the owner's setup holds nothing back from
  Finest (the app's starting dashboard picks only everyday kinds from it). Off
  removes the device and every entity of it. The device's main entity is then
  resolved the same way the panel's save resolves it.

Owners, co-owners and Home Assistant administrators only, like the panel.
Advertised as the ``setup_devices`` capability.
"""

from __future__ import annotations

import time

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from . import related_device_config as rdc
from .ws_auth import _authorize_qr_manager

# Devices of these integrations are never the household's: phones signed in to
# Home Assistant, Finest itself, Supervisor's add-ons and backups.
_SKIP_PLATFORMS = frozenset({"mobile_app", "finest_app", "hassio", "backup"})


def _everyday(entry) -> bool:
    """An entity a household uses, not a diagnostic or settings one."""
    if getattr(entry, "disabled_by", None) is not None:
        return False
    if getattr(entry, "hidden_by", None) is not None:
        return False
    return getattr(entry, "entity_category", None) is None


def setup_device_catalog(hass) -> list[dict]:
    """Devices worth offering, each with its room, its everyday entities
    (which pick its main entity) and every entity it has (what switching it on
    adds). Service devices (``entry_type`` service) and devices of
    [_SKIP_PLATFORMS] are left out, as are devices with nothing everyday."""
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    area_reg = ar.async_get(hass)
    everyday: dict[str, list] = {}
    every: dict[str, list[str]] = {}
    for entry in ent_reg.entities.values():
        device_id = str(getattr(entry, "device_id", "") or "")
        if not device_id or getattr(entry, "platform", "") in _SKIP_PLATFORMS:
            continue
        every.setdefault(device_id, []).append(entry.entity_id)
        if _everyday(entry):
            everyday.setdefault(device_id, []).append(entry)
    out: list[dict] = []
    # Look devices up by id (``async_get``): reading ``dev_reg.devices`` as a
    # mapping is deprecated and stops working in Home Assistant 2027.9.
    for device_id, entries in everyday.items():
        device = dev_reg.async_get(device_id)
        if device is None:
            continue
        if getattr(device, "disabled_by", None) is not None:
            continue
        if getattr(device, "entry_type", None) == dr.DeviceEntryType.SERVICE:
            continue
        area = area_reg.async_get_area(device.area_id) if device.area_id else None
        entity_ids = sorted(e.entity_id for e in entries)
        classes = {
            e.entity_id: str(getattr(e, "device_class", None) or getattr(e, "original_device_class", None) or "")
            for e in entries
        }
        primary = rdc.resolve_primary_entity(
            entity_ids, device_class_by_entity_id=classes
        )
        out.append(
            {
                "device_id": device.id,
                "name": str(device.name_by_user or device.name or "").strip(),
                "area_id": str(device.area_id or ""),
                "area_name": str(area.name) if area else "",
                "entity_ids": entity_ids,
                "all_entity_ids": sorted(every.get(device.id, [])),
                "primary_domain": (primary or "").split(".", 1)[0],
            }
        )
    out.sort(key=lambda d: (d["area_name"] == "", d["area_name"].lower(), d["name"].lower()))
    return out


def setup_devices_view(catalog: list[dict], enabled_device_ids) -> dict:
    """The catalog as the app shows it: rooms in order, devices in each, and
    whether each is shown. Devices without a room come last, under ``""``."""
    enabled = set(enabled_device_ids or [])
    rooms: list[dict] = []
    by_area: dict[str, dict] = {}
    for device in catalog:
        key = device["area_id"]
        room = by_area.get(key)
        if room is None:
            room = {"area_id": key, "name": device["area_name"], "devices": []}
            by_area[key] = room
            rooms.append(room)
        room["devices"].append(
            {
                "device_id": device["device_id"],
                "name": device["name"],
                "primary_domain": device["primary_domain"],
                "shown": device["device_id"] in enabled,
            }
        )
    return {"rooms": rooms}


def apply_devices_shown(
    global_entry: dict,
    catalog: list[dict],
    shown_ids,
    hidden_ids,
) -> tuple[list[str], list[str]]:
    """The new ``related_entities_allowlist`` and ``related_enabled_device_ids``
    after switching [shown_ids] on and [hidden_ids] off. Unknown ids are ignored."""
    from . import (  # noqa: PLC0415 -- __init__ imports this module
        CONF_RELATED_ENABLED_DEVICE_IDS,
        CONF_RELATED_ENTITIES_ALLOWLIST,
        _normalize_related_device_ids,
        _normalize_related_entity_ids,
    )

    by_id = {d["device_id"]: d for d in catalog}
    allow = set(_normalize_related_entity_ids(global_entry.get(CONF_RELATED_ENTITIES_ALLOWLIST)))
    enabled = set(_normalize_related_device_ids(global_entry.get(CONF_RELATED_ENABLED_DEVICE_IDS)))
    for device_id in hidden_ids or []:
        device = by_id.get(device_id)
        enabled.discard(device_id)
        if device:
            allow.difference_update(device["all_entity_ids"])
    for device_id in shown_ids or []:
        device = by_id.get(device_id)
        if not device:
            continue
        enabled.add(device_id)
        allow.update(device["all_entity_ids"])
    return sorted(allow), sorted(enabled)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/get_setup_devices",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_get_setup_devices(hass, connection, msg):
    _, code, err = await _authorize_qr_manager(hass, connection, msg, msg["username"])
    if code:
        connection.send_error(msg["id"], code, err)
        return
    from . import (  # noqa: PLC0415
        CONF_RELATED_ENABLED_DEVICE_IDS,
        _get_global_entry,
        _load_config_store,
    )

    data = await _load_config_store(hass)
    enabled = _get_global_entry(data).get(CONF_RELATED_ENABLED_DEVICE_IDS) or []
    connection.send_result(
        msg["id"], setup_devices_view(setup_device_catalog(hass), enabled)
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/set_devices_shown",
        vol.Required("username"): str,
        vol.Optional("shown", default=list): [str],
        vol.Optional("hidden", default=list): [str],
    }
)
@websocket_api.async_response
async def ws_set_devices_shown(hass, connection, msg):
    _, code, err = await _authorize_qr_manager(hass, connection, msg, msg["username"])
    if code:
        connection.send_error(msg["id"], code, err)
        return
    from . import (  # noqa: PLC0415
        CONF_RELATED_ENABLED_DEVICE_IDS,
        CONF_RELATED_ENTITIES_ALLOWLIST,
        CONF_RELATED_PRIMARY_ENTITY_BY_DEVICE_ID,
        _get_global_entry,
        _load_config_store,
        _persist_config_store,
        _resolved_related_primary_entity_map,
    )

    catalog = setup_device_catalog(hass)
    data = await _load_config_store(hass)
    global_entry = _get_global_entry(data)
    allow, enabled = apply_devices_shown(
        global_entry, catalog, msg.get("shown"), msg.get("hidden")
    )
    global_entry[CONF_RELATED_ENTITIES_ALLOWLIST] = allow
    global_entry[CONF_RELATED_ENABLED_DEVICE_IDS] = enabled
    global_entry[CONF_RELATED_PRIMARY_ENTITY_BY_DEVICE_ID] = (
        _resolved_related_primary_entity_map(hass, global_entry)
    )
    global_entry["updated_at"] = time.time()
    data["__global__"] = global_entry
    await _persist_config_store(hass, data)
    hass.bus.async_fire(
        "finest_app_dashboard_config_updated", {"storage_key": "__global__"}
    )
    connection.send_result(msg["id"], setup_devices_view(catalog, enabled))
