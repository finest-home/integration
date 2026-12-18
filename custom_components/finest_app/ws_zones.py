"""WS handlers for storage-backed HA zones (`finest_app/create_zone` and
`finest_app/delete_zone`).

Part of Phase 7 Stage 3b -- the second WS-handler domain group extracted,
picked for the same reason as Stage 3a's scheduled toggles: small (2
handlers), physically contiguous, and self-contained (its 3 private helpers
are called only by these 2 handlers, nothing else in `__init__.py` touches
them).

These exist because Finest owners are not necessarily HA admins, so they
can't use HA's own zone-editor UI (which requires an admin-scoped user) --
these handlers let the app create/delete zones on an owner's behalf via the
standard HA zone storage collection.

`__init__.py` re-imports both handler names and registers them exactly as
before.
"""

from __future__ import annotations

import logging
import re

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.components.zone.const import DATA_ZONE
from homeassistant.const import CONF_ID, CONF_NAME, CONF_LATITUDE, CONF_LONGITUDE, CONF_RADIUS, CONF_ICON

from .ws_auth import _authorize_owner_or_error

_LOGGER = logging.getLogger(__name__)


def _finest_zone_storage_collection(hass):
    """The zones Home Assistant stores (the ones its UI can edit), or None
    while the zone integration is not set up. Home Assistant keeps them on
    ``ZoneData``; the ``DATA_ZONE_STORAGE_COLLECTION`` key this used to import
    no longer exists, which made every zone add and delete answer
    "zone_unavailable"."""
    data = hass.data.get(DATA_ZONE)
    return getattr(data, "storage_collection", None)


def _zone_entity_id_from_storage_id(zone_id: str) -> str:
    zid = str(zone_id or "").strip().lower()
    if not zid:
        return ""
    return zid if zid.startswith("zone.") else f"zone.{zid}"


def _zone_storage_id_from_entity_id(entity_id: str) -> str:
    eid = str(entity_id or "").strip().lower()
    if eid.startswith("zone."):
        return eid[len("zone.") :]
    return eid


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/create_zone",
        vol.Required("username"): str,
        vol.Required("name"): str,
        vol.Required("latitude"): vol.Coerce(float),
        vol.Required("longitude"): vol.Coerce(float),
        vol.Optional("radius", default=100): vol.Coerce(float),
        vol.Optional("icon"): str,
    }
)
@websocket_api.async_response
async def ws_create_zone(hass, connection, msg):
    """Create a storage-backed HA zone for Finest owners who are not HA admins."""
    username = msg["username"]
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return

    name = str(msg.get("name") or "").strip()
    if not name:
        connection.send_error(msg["id"], "invalid_name", "Enter a name.")
        return

    storage = _finest_zone_storage_collection(hass)
    if storage is None:
        connection.send_error(
            msg["id"], "zone_unavailable", "Zones are not available right now."
        )
        return

    data = {
        CONF_NAME: name,
        CONF_LATITUDE: float(msg["latitude"]),
        CONF_LONGITUDE: float(msg["longitude"]),
        CONF_RADIUS: float(msg.get("radius", 100)),
    }
    icon = str(msg.get("icon") or "").strip()
    if icon:
        data[CONF_ICON] = icon

    try:
        item = await storage.async_create_item(data)
    except vol.Invalid as exc:
        connection.send_error(
            msg["id"], "invalid_zone", f"These zone settings are not valid: {exc}"
        )
        return
    except Exception:
        _LOGGER.exception("Finest: could not create the zone %s", name)
        connection.send_error(
            msg["id"], "create_failed", "Could not create the zone. Try again."
        )
        return

    zone_id = str(item.get(CONF_ID) or item.get("id") or "").strip()
    entity_id = _zone_entity_id_from_storage_id(zone_id)
    connection.send_result(
        msg["id"],
        {
            "entity_id": entity_id,
            "zone_id": zone_id,
            "name": name,
        },
    )


def _mentions_zone(value, entity_id: str, names: set[str]) -> bool:
    """Whether part of an automation waits for this place.

    By entity id anywhere (Home Assistant's zone triggers and conditions), or by
    name as the state of a person or tracker, which is the zone's name.
    """
    if isinstance(value, str):
        text = value.casefold()
        if re.search(rf"(?<![\w.]){re.escape(entity_id)}(?![\w.])", text):
            return True
        # A template: {{ is_state('person.ana', 'Work') }}
        return "{" in text and "person." in text and any(
            f"{quote}{name}{quote}" in text for name in names for quote in ("'", '"')
        )
    if isinstance(value, list):
        return any(_mentions_zone(item, entity_id, names) for item in value)
    if not isinstance(value, dict):
        return False
    who = value.get("entity_id")
    people = [str(e) for e in (who if isinstance(who, list) else [who])]
    if any(e.startswith(("person.", "device_tracker.", "group.")) for e in people):
        for key in ("to", "from", "not_to", "not_from", "state"):
            states = value.get(key)
            for state in states if isinstance(states, list) else [states]:
                if isinstance(state, str) and state.strip().casefold() in names:
                    return True
    return any(_mentions_zone(item, entity_id, names) for item in value.values())


async def _automations_using_zone(hass, entity_id: str) -> list[str]:
    """The names of the automations that use this zone. Raises when the
    automations cannot be read: "not known" is not "not used" (APPX-2)."""
    from .owner_ha_proxy import _read_automation_configs  # noqa: PLC0415

    state = hass.states.get(entity_id)
    names = {entity_id.split(".", 1)[1], entity_id.split(".", 1)[1].replace("_", " ")}
    if state is not None:
        names.add(str(state.attributes.get("friendly_name") or state.name or ""))
    names = {name.strip().casefold() for name in names if name.strip()}

    configs = [c for c in await _read_automation_configs(hass) if isinstance(c, dict)]
    known = {str(c.get("id") or "") for c in configs} - {""}
    # And the ones from packages or split files, as Home Assistant runs them.
    component = hass.data.get("automation")
    for entity in getattr(component, "entities", None) or ():
        raw = getattr(entity, "raw_config", None)
        if isinstance(raw, dict) and str(raw.get("id") or "") not in known:
            configs.append(dict(raw))
    return sorted(
        {
            str(config.get("alias") or config.get("id") or "").strip()
            for config in configs
            if _mentions_zone(
                {k: v for k, v in config.items() if k not in ("alias", "description", "id")},
                entity_id,
                names,
            )
        }
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/delete_zone",
        vol.Required("username"): str,
        vol.Required("entity_id"): str,
    }
)
@websocket_api.async_response
async def ws_delete_zone(hass, connection, msg):
    """Delete a storage-backed HA zone for Finest owners who are not HA admins."""
    username = msg["username"]
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return

    entity_id = str(msg.get("entity_id") or "").strip().lower()
    if not entity_id.startswith("zone."):
        connection.send_error(msg["id"], "invalid_entity", "That is not a zone.")
        return
    if entity_id == "zone.home":
        connection.send_error(msg["id"], "forbidden", "The home zone cannot be deleted.")
        return

    zone_id = _zone_storage_id_from_entity_id(entity_id)
    if not zone_id:
        connection.send_error(msg["id"], "invalid_entity", "That is not a zone.")
        return

    state = hass.states.get(entity_id)
    if state is not None and not bool(state.attributes.get("editable", False)):
        connection.send_error(
            msg["id"],
            "not_deletable",
            "This zone cannot be deleted from the app.",
        )
        return

    storage = _finest_zone_storage_collection(hass)
    if storage is None:
        connection.send_error(
            msg["id"], "zone_unavailable", "Zones are not available right now."
        )
        return

    try:
        used_by = await _automations_using_zone(hass, entity_id)
    except Exception:
        _LOGGER.exception("Finest: could not check which automations use %s", entity_id)
        connection.send_error(
            msg["id"],
            "zone_use_unknown",
            "Could not check whether an automation uses this location. Try again.",
        )
        return
    if used_by:
        named = ", ".join(name for name in used_by if name) or "an automation"
        connection.send_error(
            msg["id"],
            "zone_in_use",
            # The app takes the names out of this sentence to say it in the
            # person's language (automation_zone_picker_sheet.dart): an error
            # carries nothing but its text. Keep the wording.
            f"This location is used by {named}. Change that first.",
        )
        return

    try:
        await storage.async_delete_item(zone_id)
    except Exception:
        _LOGGER.exception("Finest: could not delete the zone %s", entity_id)
        connection.send_error(
            msg["id"], "delete_failed", "Could not delete the zone. Try again."
        )
        return

    connection.send_result(
        msg["id"],
        {"status": "success", "entity_id": entity_id},
    )
