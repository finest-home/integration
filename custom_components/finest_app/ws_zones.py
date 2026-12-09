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
