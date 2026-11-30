"""Which Mobile App webhook commands a household member's phone may use.

Every member holds a Mobile App registration (the Finest app makes one, and any
client may make its own), and ``POST /api/webhook/<webhook_id>`` needs no token:
the id is the whole credential. Home Assistant then runs the command as the
registering user and checks nothing more for most of them:

- ``fire_event`` puts any event on the bus with any data. Home Assistant keeps
  the WebSocket ``fire_event`` for administrators; the webhook does not. Events
  other code trusts (``user_removed``, ``device_registry_updated``, Finest's own
  ``finest_app_*``) could be forged by any guest.
- ``render_template`` reads every state; the WebSocket form is admin-only.
- ``call_service``, ``conversation_process``, ``stream_camera`` and ``scan_tag``
  act as the registering user even after that user is switched off (Home
  Assistant's permission check reads group policies, never ``is_active``).

So a registration whose user is not an active Home Assistant administrator may
use only the commands the Finest app sends (location, sensors, its own
registration) plus the read-only ones the Home Assistant app needs to stay
registered. A switched-off user's registration may use none. A Finest app
registration (``app_name`` "Finest") gets only the four commands the app sends,
whoever it belongs to: the webhook cannot tell who is calling, and an
administrator's id in the wrong hands would otherwise give ``call_service``
(FIX-REVIEW-2-INTEGRATION-1). Other apps' administrator registrations keep
everything, so an own-home owner's Home Assistant app works as before.

The ids themselves are not readable by members any more: a Mobile App sensor's
``unique_id`` starts with its webhook id, and ``config/entity_registry/list``,
``get`` and ``get_entries`` are open to every signed-in user, so for anyone
who is not an administrator those answers carry ``unique_id`` blank on
``mobile_app`` entities (:func:`install_registry_guard`).

The registry is module-level in ``mobile_app.webhook`` and ``handle_webhook``
looks a command up on every request, so replacing the entries once at start-up
covers every registration. Pinned by ``tests/test_mobile_app_guard.py``.

The same registration gives the phone Home Assistant's own ``notify``
services (``notify.mobile_app_<phone>``, and ``notify.notify`` when it is
mobile_app's), which any signed-in user may call and which hand ``data`` to
the connected app unchanged over the LAN channel. A member's call to one of
them gets the cut Finest's ``notify.<phone>`` applies (SEC-25): only
``push_payload.MEMBER_DATA_KEYS``, and no location request
(FIX-REVIEW-4, :func:`install_notify_guard`).
"""

from __future__ import annotations

from http import HTTPStatus
import logging
from types import SimpleNamespace
from typing import Any

_LOGGER = logging.getLogger(__name__)

# What a member's registration may still send. The first four are everything the
# app sends (``mobile_app_service.dart``, the native location bridges);
# ``get_config``, ``get_zones`` and ``enable_encryption`` only read or harden the
# caller's own registration.
MEMBER_WEBHOOK_COMMANDS = frozenset(
    {
        "update_location",
        "update_registration",
        "register_sensor",
        "update_sensor_states",
        "get_config",
        "get_zones",
        "enable_encryption",
    }
)

#: Everything the Finest app itself sends (``mobile_app_service.dart``, the
#: native location bridges).
FINEST_APP_WEBHOOK_COMMANDS = frozenset(
    {"update_location", "update_registration", "register_sensor", "update_sensor_states"}
)
FINEST_APP_NAME = "Finest"

_GUARD_MARK = "_finest_member_guard"


async def _registration_user(hass: Any, config_entry: Any) -> Any:
    user_id = (getattr(config_entry, "data", None) or {}).get("user_id")
    if not user_id:
        return None
    try:
        return await hass.auth.async_get_user(user_id)
    except Exception:  # noqa: BLE001 - an unknown user is refused, never allowed
        return None


async def async_command_allowed(hass: Any, config_entry: Any, command: str) -> bool:
    """True when this registration may run ``command`` through its webhook."""
    user = await _registration_user(hass, config_entry)
    if user is None or not getattr(user, "is_active", False):
        return False
    data = getattr(config_entry, "data", None) or {}
    if data.get("app_name") == FINEST_APP_NAME:
        return command in FINEST_APP_WEBHOOK_COMMANDS
    if getattr(user, "is_admin", False) is True:
        return True
    return command in MEMBER_WEBHOOK_COMMANDS


def _refusal() -> Any:
    # The shape of mobile_app.helpers.error_response, built here so this module
    # does not import mobile_app's helpers (they pull in camera and stream).
    from aiohttp import web

    return web.json_response(
        {
            "success": False,
            "error": {
                "code": "not_allowed",
                "message": "This command is not available to this registration",
            },
        },
        status=HTTPStatus.FORBIDDEN,
    )


def _guard(command: str, handler: Any) -> Any:
    async def guarded(hass: Any, config_entry: Any, data: Any) -> Any:
        if not await async_command_allowed(hass, config_entry, command):
            _LOGGER.warning(
                "Refused Mobile App webhook %s from %s: not available to this user",
                command,
                (getattr(config_entry, "data", None) or {}).get("device_name"),
            )
            return _refusal()
        return await handler(hass, config_entry, data)

    setattr(guarded, _GUARD_MARK, True)
    guarded.__wrapped__ = handler  # type: ignore[attr-defined]
    return guarded


def install(registry: Any = None) -> int:
    """Wrap every Mobile App webhook command; idempotent. Returns how many."""
    if registry is None:
        try:
            from homeassistant.components.mobile_app import webhook as mobile_webhook
        except Exception as err:  # noqa: BLE001 - mobile_app cannot run either
            # The manifest lists mobile_app in after_dependencies, so where it
            # is set up it is set up first. A module that cannot be imported
            # is one Home Assistant cannot run, so no webhook of it exists;
            # said at warning level all the same.
            _LOGGER.warning("Mobile App webhook guard not installed: %s", err)
            return 0
        registry = mobile_webhook.WEBHOOK_COMMANDS
    wrapped = 0
    for command, handler in list(registry.items()):
        if getattr(handler, _GUARD_MARK, False):
            continue
        registry[command] = _guard(command, handler)
        wrapped += 1
    return wrapped


# --- Webhook ids out of the entity registry for members --------------------------

REGISTRY_READ_COMMANDS = (
    "config/entity_registry/list",
    "config/entity_registry/get",
    "config/entity_registry/get_entries",
)
_REGISTRY_GUARD_MARK = "_finest_registry_guard"


def blank_mobile_app_ids(row: Any) -> Any:
    """A registry row with ``unique_id`` (which starts with the webhook id)
    blanked when it belongs to mobile_app; other rows unchanged."""
    if not isinstance(row, dict) or row.get("platform") != "mobile_app":
        return row
    out = dict(row)
    for key in ("unique_id", "previous_unique_id"):
        if key in out:
            out[key] = ""
    return out


def _member_registry_answer(hass: Any, msg: dict) -> dict:
    from homeassistant.components import websocket_api  # noqa: PLC0415
    from homeassistant.helpers import entity_registry as er  # noqa: PLC0415

    registry = er.async_get(hass)
    kind = msg.get("type")
    if kind == "config/entity_registry/list":
        rows = [blank_mobile_app_ids(e.as_partial_dict) for e in registry.entities.values()]
        return websocket_api.result_message(msg["id"], rows)
    if kind == "config/entity_registry/get":
        entry = registry.entities.get(msg["entity_id"])
        if entry is None:
            return websocket_api.error_message(
                msg["id"], websocket_api.ERR_NOT_FOUND, "Entity not found"
            )
        return websocket_api.result_message(msg["id"], blank_mobile_app_ids(entry.extended_dict))
    entries = {}
    for entity_id in msg.get("entity_ids") or []:
        entry = registry.entities.get(entity_id)
        entries[entity_id] = blank_mobile_app_ids(entry.extended_dict) if entry else None
    return websocket_api.result_message(msg["id"], entries)


def _guard_registry_handler(handler: Any) -> Any:
    def guarded(hass: Any, connection: Any, msg: dict) -> Any:
        user = getattr(connection, "user", None)
        if user is not None and getattr(user, "is_admin", False) is True:
            return handler(hass, connection, msg)
        connection.send_message(_member_registry_answer(hass, msg))
        return None

    setattr(guarded, _REGISTRY_GUARD_MARK, True)
    guarded.__wrapped__ = handler  # type: ignore[attr-defined]
    return guarded


def wrap_registry_commands(handlers: dict) -> int:
    """Wrap the three registry reads in a websocket_api handlers dict; idempotent."""
    wrapped = 0
    for command in REGISTRY_READ_COMMANDS:
        item = handlers.get(command)
        if not item:
            continue
        handler, schema = item
        if getattr(handler, _REGISTRY_GUARD_MARK, False):
            continue
        handlers[command] = (_guard_registry_handler(handler), schema)
        wrapped += 1
    return wrapped


def install_registry_guard(hass: Any) -> Any:
    """Wrap the registry reads now, and again whenever the config component
    (which registers them) loads later. Returns the listener's undo."""
    from homeassistant.components.websocket_api import DOMAIN as WS_DOMAIN  # noqa: PLC0415
    from homeassistant.const import EVENT_COMPONENT_LOADED  # noqa: PLC0415
    from homeassistant.core import callback  # noqa: PLC0415

    def _wrap() -> None:
        handlers = hass.data.get(WS_DOMAIN)
        if isinstance(handlers, dict):
            wrap_registry_commands(handlers)

    _wrap()

    @callback
    def _on_loaded(_event: Any) -> None:
        _wrap()

    return hass.bus.async_listen(EVENT_COMPONENT_LOADED, _on_loaded)


# --- Home Assistant's own notify services for Mobile App phones ---------------

_NOTIFY_GUARD_MARK = "_finest_member_notify_guard"


def _is_mobile_app_notify_handler(hass: Any, handler: Any) -> bool:
    owner = getattr(handler, "__self__", None)
    if owner is None:
        return False
    root = (getattr(hass, "data", None) or {}).get("mobile_app")
    if isinstance(root, dict) and root.get("notify") is owner:
        return True
    return type(owner).__name__ == "MobileAppNotificationService"


async def _called_by_member(hass: Any, call: Any) -> bool:
    """The same answer as ``notify.<phone>``: a resident or guest, not an
    administrator, a Finest owner or co-owner, or an automation."""
    user_id = getattr(getattr(call, "context", None), "user_id", None)
    if not user_id:
        return False  # automations and Finest itself
    try:
        from . import _service_called_by_member  # noqa: PLC0415

        return await _service_called_by_member(hass, call)
    except Exception:  # noqa: BLE001 - no answer is "member"
        return True


def _guard_notify_handler(hass: Any, handler: Any) -> Any:
    from homeassistant.core import ServiceCall

    from . import push_payload

    async def guarded(call: Any) -> Any:
        if await _called_by_member(hass, call):
            data = dict(call.data)
            if push_payload.is_location_request(data.get("message")):
                _LOGGER.info(
                    "Refused notify.%s from a member: a location request", call.service
                )
                return None
            if "data" in data:
                data["data"] = push_payload.member_data(data.get("data"))
            call = ServiceCall(
                hass,
                call.domain,
                call.service,
                data,
                call.context,
                getattr(call, "return_response", False),
            )
        result = handler(call)
        if hasattr(result, "__await__"):
            result = await result
        return result

    setattr(guarded, _NOTIFY_GUARD_MARK, True)
    guarded.__wrapped__ = handler  # type: ignore[attr-defined]
    return guarded


def guard_notify_service(hass: Any, service_name: str) -> bool:
    """Re-register one notify service with the member cut if it is mobile_app's."""
    try:
        services = hass.services.async_services_for_domain("notify")
    except Exception:  # noqa: BLE001
        return False
    service = services.get(service_name)
    if service is None:
        return False
    handler = getattr(getattr(service, "job", None), "target", None)
    if handler is None or getattr(handler, _NOTIFY_GUARD_MARK, False):
        return False
    if not _is_mobile_app_notify_handler(hass, handler):
        return False
    kwargs: dict[str, Any] = {"schema": service.schema}
    supports = getattr(service, "supports_response", None)
    if supports is not None:
        kwargs["supports_response"] = supports
    hass.services.async_register(
        "notify", service_name, _guard_notify_handler(hass, handler), **kwargs
    )
    return True


_NOTIFY_ENTITY_GUARD_MARK = "_finest_member_notify_entity_guard"


def guard_notify_entity_class(cls: Any) -> bool:
    """Wrap ``async_send_message`` of mobile_app's notify entity class; idempotent.

    ``notify.send_message`` on a phone's ``notify.*`` entity is an entity
    service of the notify component, not a mobile_app notify service, so
    :func:`guard_notify_service` never saw it, and the entity hands
    ``{message, title}`` straight to the app's push channel: a member could
    still send another member's phone the silent location request
    (FIX-REVIEW-2-INTEGRATION-4). Home Assistant sets the caller's context on
    the entity before the call, so the wrapper drops a member's location
    request the way ``notify.<phone>`` does.
    """
    original = getattr(cls, "async_send_message", None)
    if original is None:
        return False
    if getattr(original, _NOTIFY_ENTITY_GUARD_MARK, False):
        return True
    from . import push_payload  # noqa: PLC0415

    async def guarded(self: Any, message: str, title: str | None = None) -> None:
        call = SimpleNamespace(context=getattr(self, "_context", None), data={})
        if push_payload.is_location_request(message) and await _called_by_member(
            self.hass, call
        ):
            _LOGGER.info("Refused notify.send_message from a member: a location request")
            return None
        return await original(self, message, title)

    setattr(guarded, _NOTIFY_ENTITY_GUARD_MARK, True)
    guarded.__wrapped__ = original  # type: ignore[attr-defined]
    cls.async_send_message = guarded
    return True


def install_notify_guard(hass: Any) -> Any:
    """Guard mobile_app's notify services now and whenever they are registered.

    Home Assistant registers them when the platform loads and again whenever a
    phone registers or changes its name, so a listener re-applies the guard.
    The notify entity class is wrapped once (:func:`guard_notify_entity_class`).
    Returns the listener's unsubscribe callable.
    """
    from homeassistant.const import EVENT_SERVICE_REGISTERED
    from homeassistant.core import callback

    try:
        from homeassistant.components.mobile_app import notify as mobile_notify  # noqa: PLC0415

        guard_notify_entity_class(mobile_notify.MobileAppNotifyEntity)
    except Exception as err:  # noqa: BLE001 - mobile_app cannot run either
        _LOGGER.warning("Mobile App notify entity guard not installed: %s", err)

    try:
        for name in list(hass.services.async_services_for_domain("notify")):
            guard_notify_service(hass, name)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Finest: could not guard the notify services yet", exc_info=True)

    @callback
    def _registered(event: Any) -> None:
        if event.data.get("domain") != "notify":
            return
        guard_notify_service(hass, str(event.data.get("service") or ""))

    return hass.bus.async_listen(EVENT_SERVICE_REGISTERED, _registered)
