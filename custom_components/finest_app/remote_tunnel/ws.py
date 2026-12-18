"""``finest_app/get_remote_tunnel``, ``finest_app/set_remote_tunnel`` and
``finest_app/set_remote_tunnel_ha_url``.

The Finest panel's "Remote access" card. Owner only: whether the home's
traffic may go through Finest, whether Home Assistant opens a port to the
internet (an own home's Finest Direct), and whether Home Assistant's own
remote URL is the Finest address, is the owner's decision, not a co-owner's, a
resident's or a guest's. Residents and guests reach this same WebSocket, so
every command checks the caller first, from the session alone
(roles-and-authorization.md): ``_authorize_owner_or_error`` (the owner or a
co-owner, never a payload name, never Home Assistant's admin flag on its own),
then ``_session_is_main_owner`` (not a co-owner). The ``username`` field is
accepted for the panel's sake and decides nothing.

On a Finest installation the owner is the household's owner too; an installer
signed in as a Home Assistant administrator without a Finest owner role is
refused like anyone else, and sees the mode read only on the Installer tab
(``finest_app/get_nestfi_access``, administrators). Every owner chooses Off,
Finest Direct or Finest Remote (``set_remote_tunnel`` ``mode``); an own
home's owner also the Finest Direct port (``direct_port``).
``set_remote_tunnel_ha_url`` is for own homes only: an installation's Home
Assistant address is its ``e-`` name, set by Finest outside Off.
"""

from __future__ import annotations

import logging

import voluptuous as vol
from homeassistant.components import websocket_api

from .. import ws_auth as fws_auth
from .manager import (
    DATA_KEY,
    DOMAIN,
    HA_URL_RESTORE,
    HA_URL_USE,
    MODE_OFF,
    MODE_PROXY,
    REMOTE_MODES,
    HomeAssistantUrlError,
    RemoteSwitchError,
)

_LOGGER = logging.getLogger(__name__)

OWNER_ONLY = "Only the home's owner can do this."
OWN_HOME_ONLY = (
    "A Finest installation's Home Assistant already uses this home's address, "
    "with or without Finest Remote."
)


async def _authorize_owner_only(hass, connection, msg) -> bool:
    """True for the home's owner; otherwise answers the error and is False."""
    user, code, err = await fws_auth._authorize_owner_or_error(  # noqa: SLF001
        hass, connection, msg, str(msg.get("username") or "")
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return False
    try:
        data = await fws_auth._load_config_store(hass)  # noqa: SLF001
        owner = bool(await fws_auth._session_is_main_owner(hass, data, user))  # noqa: SLF001
    except Exception:  # noqa: BLE001 - cannot tell: not allowed
        _LOGGER.exception("Finest Remote: could not check who is asking")
        owner = False
    if not owner:
        connection.send_error(msg["id"], "not_owner", OWNER_ONLY)
        return False
    return True


def _manager_or_error(hass, connection, msg, *, own_home_only: bool = False):
    manager = hass.data.get(DOMAIN, {}).get(DATA_KEY)
    if manager is None:
        connection.send_error(
            msg["id"], "not_ready", "Finest is still starting. Try again in a moment."
        )
        return None
    if own_home_only and not manager.own_home():
        connection.send_error(msg["id"], "own_home_only", OWN_HOME_ONLY)
        return None
    return manager


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/get_remote_tunnel",
        vol.Optional("username"): str,
        vol.Optional("check"): bool,
    }
)
@websocket_api.async_response
async def ws_get_remote_tunnel(hass, connection, msg):
    """``check``: the card's Check again; an own home in a Finest mode asks
    the Finest service now (at most once a minute) and, in Finest Direct,
    knocks on its own port."""
    if not await _authorize_owner_only(hass, connection, msg):
        return
    manager = _manager_or_error(hass, connection, msg)
    if manager is None:
        return
    await _refresh(manager)
    if msg.get("check"):
        await manager.async_check()
    connection.send_result(msg["id"], manager.status())


async def _refresh(manager) -> None:
    """Local reads the card needs: an installation's public address, an own
    home's address on the home network (the port forward's target)."""
    if manager.own_home():
        await manager.async_refresh_lan_address()
    else:
        await manager.async_refresh_public_address()


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/set_remote_tunnel",
        vol.Optional("username"): str,
        vol.Optional("enabled"): bool,
        vol.Optional("mode"): vol.In(list(REMOTE_MODES)),
        vol.Optional("direct_port"): vol.All(int, vol.Range(min=1, max=65535)),
    }
)
@websocket_api.async_response
async def ws_set_remote_tunnel(hass, connection, msg):
    """``mode`` (``off``, ``direct``, ``proxy``: Off, Finest Direct, Finest
    Remote) on every home (``RemoteTunnel.modes_offered``); ``enabled`` as
    before: ``true`` is ``proxy``, ``false`` is ``direct`` on an installation
    and ``off`` on an own home. ``mode`` wins when both are sent. An own home
    needs Finest Connect (``remote``) for ``direct`` and ``proxy``.
    ``direct_port`` (an own home) is the Finest Direct port, set first; it may
    be sent alone."""
    if not await _authorize_owner_only(hass, connection, msg):
        return
    manager = _manager_or_error(hass, connection, msg)
    if manager is None:
        return
    if "mode" in msg:
        mode = str(msg["mode"])
    elif "enabled" in msg:
        mode = None
    elif "direct_port" in msg:
        mode = ""
    else:
        connection.send_error(msg["id"], "invalid_format", "Send enabled or mode.")
        return
    if mode is None:
        wanted = MODE_PROXY if msg.get("enabled") else MODE_OFF
    else:
        wanted = mode
    if wanted and wanted != MODE_OFF and manager.entitled() is not True:
        connection.send_error(
            msg["id"],
            "not_included",
            "Finest Direct and Finest Remote are part of Finest Connect, which this home "
            "does not have.",
        )
        return
    try:
        if "direct_port" in msg:
            await manager.async_set_direct_port(msg["direct_port"])
        if mode is None:
            await manager.async_set_enabled(bool(msg.get("enabled")))
        elif mode:
            await manager.async_set_mode(mode)
    except RemoteSwitchError as err:
        # The Finest service did not take the mode, and it stays as it was
        # (manager._installation_switch, manager._choose_off,
        # manager._own_set_mode), or the port was refused.
        _send_switch_error(connection, msg["id"], err)
        return
    await _refresh(manager)
    connection.send_result(msg["id"], manager.status())


def _send_switch_error(connection, msg_id, err: RemoteSwitchError) -> None:
    """The refusal as a WebSocket error. ``cooldown`` also carries
    ``retry_at`` (ISO 8601 UTC) in the error object, next to ``code`` and
    ``message``, so the card can say when in the browser's own time."""
    if err.retry_at:
        payload = websocket_api.error_message(msg_id, err.code, err.message)
        payload["error"]["retry_at"] = err.retry_at
        connection.send_message(payload)
        return
    connection.send_error(msg_id, err.code, err.message)



@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/set_remote_tunnel_ha_url",
        vol.Optional("username"): str,
        vol.Required("action"): vol.In([HA_URL_USE, HA_URL_RESTORE]),
    }
)
@websocket_api.async_response
async def ws_set_remote_tunnel_ha_url(hass, connection, msg):
    """Home Assistant's own external URL: ``use`` the Finest address (only
    while it works; the URL it replaces is remembered) or ``restore`` the
    remembered one. The internal URL is never touched."""
    if not await _authorize_owner_only(hass, connection, msg):
        return
    manager = _manager_or_error(hass, connection, msg, own_home_only=True)
    if manager is None:
        return
    try:
        await manager.async_set_ha_url(str(msg["action"]))
    except HomeAssistantUrlError as err:
        connection.send_error(msg["id"], err.code, err.message)
        return
    connection.send_result(msg["id"], manager.status())


COMMANDS = (ws_get_remote_tunnel, ws_set_remote_tunnel, ws_set_remote_tunnel_ha_url)
