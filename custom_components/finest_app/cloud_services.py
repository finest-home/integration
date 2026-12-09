"""Nestfi services this home may use, as the account service decides.

The account service is the one place that decides (backend-api
src/homes/services.ts): what the install type includes, what the owner has
bought once Nestfi is on sale, and the operator's switches in
backend-admin. This module asks it (``GET /api/v1/homes/self/services`` with the
home token) at startup, every 15 minutes, and on
``finest_app/refresh_cloud_services`` (the app sends it right after a purchase
or when the services it sees change), and keeps the last answer: an outage
changes nothing, so it never takes a service away from a home that has it.

Features read :func:`has_service` and listen to :data:`SIGNAL_CLOUD_SERVICES`
to switch themselves on or off:

- ``voice``: the Finest speech engine (tts.py) exists only while it is on.
- ``remote`` and ``turn``: remote access and the Finest camera relay, once
  they exist for homes other than installations.

The answer is stored in the global config (``cloud_services``), so a restart
starts from the last known list rather than from nothing.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import aiohttp
import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval

from . import config_storage as fcfg
from . import stats_settings as fstats

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"

REMOTE = "remote"
TURN = "turn"
VOICE = "voice"
KNOWN = (REMOTE, TURN, VOICE)

SERVICES_PATH = "/api/v1/homes/self/services"
REFRESH_INTERVAL = timedelta(minutes=15)
REQUEST_TIMEOUT = 10

#: Sent with no arguments whenever the list changes.
SIGNAL_CLOUD_SERVICES = "finest_app_cloud_services"

#: Global config key holding ``{"services": [...], "fetched_at": iso}``.
CONF_CLOUD_SERVICES = "cloud_services"

_DATA_KEY = "cloud_services"
_UNSUB_KEY = "cloud_services_unsub"


def current(hass) -> frozenset[str] | None:
    """The last known services, or None until the home has had an answer."""
    value = hass.data.get(DOMAIN, {}).get(_DATA_KEY)
    return value if isinstance(value, frozenset) else None


def has_service(hass, service: str) -> bool:
    """Whether the home may use ``service``. False until known."""
    known = current(hass)
    return known is not None and service in known


def parse_services(body: Any) -> frozenset[str] | None:
    """The services in an answer from the account service, or None if it is
    not one. Unknown names are kept out, so a newer service never switches on
    something this version does not understand."""
    if not isinstance(body, dict):
        return None
    services = body.get("services")
    if not isinstance(services, list):
        return None
    return frozenset(s for s in services if isinstance(s, str) and s in KNOWN)


def _set(hass, services: frozenset[str]) -> bool:
    """Remember ``services``; True when that changed what the home has."""
    root = hass.data.setdefault(DOMAIN, {})
    previous = root.get(_DATA_KEY)
    root[_DATA_KEY] = services
    return previous != services


async def async_load_cached(hass) -> None:
    """Start from the list stored by the last successful answer."""
    store = fcfg.get_store(hass, DOMAIN, fcfg.STORAGE_KEY_CONFIG)
    raw = await store.async_load()
    global_entry = fcfg.get_global_entry(raw if isinstance(raw, dict) else {})
    cached = parse_services(global_entry.get(CONF_CLOUD_SERVICES))
    if cached is not None:
        _set(hass, cached)


async def _async_store(hass, services: frozenset[str]) -> None:
    store = fcfg.get_store(hass, DOMAIN, fcfg.STORAGE_KEY_CONFIG)
    raw = await store.async_load()
    global_entry = fcfg.get_global_entry(raw if isinstance(raw, dict) else {})
    global_entry[CONF_CLOUD_SERVICES] = {
        "services": sorted(services),
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }
    await fcfg.save_global_only(hass, DOMAIN, global_entry)


async def _async_fetch(hass) -> frozenset[str] | None:
    """Ask the account service. None when the home is not connected yet or
    the answer could not be had; the caller keeps what it knew."""
    options = fstats.normalize_stats_options(await fstats.get_from_global(hass))
    base = fstats.effective_stats_backend_url(options.get(fstats.CONF_STATS_BACKEND_URL))
    token = str(options.get(fstats.CONF_STATS_HOME_TOKEN) or "")
    if not base or not token:
        return None
    session = async_get_clientsession(hass)
    try:
        async with session.get(
            f"{base}{SERVICES_PATH}",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
        ) as resp:
            if resp.status != 200:
                _LOGGER.debug("Finest cloud services: %s answered %s", SERVICES_PATH, resp.status)
                return None
            body = await resp.json()
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Finest cloud services: request failed: %s", err)
        return None
    return parse_services(body)


#: How often a member's "ask now" reaches the account service.
MEMBER_REFRESH_MIN_INTERVAL_SEC = 60
_LAST_ASKED_KEY = "cloud_services_member_asked_at"


async def async_refresh(hass) -> frozenset[str] | None:
    """Ask now. Returns the services the home has afterwards (the stored
    list when the account service could not answer)."""
    services = await _async_fetch(hass)
    if services is None:
        return current(hass)
    if _set(hass, services):
        await _async_store(hass, services)
        _LOGGER.info("Finest cloud services for this home: %s", ", ".join(sorted(services)) or "none")
        async_dispatcher_send(hass, SIGNAL_CLOUD_SERVICES)
    return services


async def async_setup(hass) -> None:
    """Load the stored list, ask once in the background, then every 15 minutes."""
    root = hass.data.setdefault(DOMAIN, {})
    await async_load_cached(hass)
    if root.get(_UNSUB_KEY) is None:

        async def _tick(_now=None) -> None:
            await async_refresh(hass)

        root[_UNSUB_KEY] = async_track_time_interval(hass, _tick, REFRESH_INTERVAL)
        hass.async_create_task(_tick())


def async_unload(hass) -> None:
    unsub = hass.data.get(DOMAIN, {}).pop(_UNSUB_KEY, None)
    if unsub is not None:
        unsub()


@websocket_api.websocket_command(
    {vol.Required("type"): "finest_app/refresh_cloud_services"}
)
@websocket_api.async_response
async def ws_refresh_cloud_services(hass, connection, msg):
    """Ask the account service now, for any signed-in member: the app sends
    it right after a purchase so a new service switches on within seconds
    instead of at the next 15-minute check."""
    await _async_answer_refresh(hass, connection, msg)


async def _async_answer_refresh(hass, connection, msg) -> None:
    if getattr(connection, "user", None) is None:
        connection.send_error(msg["id"], "user_not_found", "You are not signed in.")
        return
    # Any member may ask, and each ask was a request to the account service
    # carrying the home's token; a loop of them was the home hammering it
    # (SEC-63). Asked again within the minute, the answer is what is known.
    root = hass.data.setdefault(DOMAIN, {})
    now = time.monotonic()
    last = root.get(_LAST_ASKED_KEY)
    if isinstance(last, (int, float)) and now - last < MEMBER_REFRESH_MIN_INTERVAL_SEC:
        services = current(hass)
    else:
        root[_LAST_ASKED_KEY] = now
        services = await async_refresh(hass)
    connection.send_result(
        msg["id"],
        {"services": sorted(services or ()), "known": services is not None},
    )
