"""Camera relay: how a camera stream reaches a phone that is away from home.

A live camera view is a direct connection between the phone and Home
Assistant. When the two networks cannot reach each other directly, the video
goes through a relay (a TURN server). Home Assistant hands the app the relays
it knows about (``camera/webrtc/get_client_config``); this module decides which
relay that is:

- ``auto``: a Finest installation's own relay. The Coturn add-on runs on the
  appliance and gets its name from the installation's address
  (go2rtc_coturn.py does the work; this module only fills in what an owner
  should never have to type).
- ``addon``: the same Coturn add-on on a home the owner set up, when its Home
  Assistant can run add-ons (OS or Supervised). The owner gives one thing, the
  home's public address or dynamic DNS name, and forwards the ports; Finest
  installs the add-on and fills in everything else: this machine's address on
  the home network, a username and password, the public IPv4 the name points
  at. An owner who wants to can set the username, password, relay port range
  and home network address themselves (``addon`` in the save, checked by
  ``addon_choices_problem``). Its settings live where the installation relay's do
  (``webrtc_turn_settings``), so backups leave its password out the same way.
  A name is looked up again every 15 minutes, and Coturn is told when the
  address behind it changes (``async_refresh_addon_address``).
- ``own``: a relay the owner runs or rents (their own Coturn, or a TURN
  service such as Cloudflare, Twilio or Metered). Any home. The owner gives
  the address and the sign-in; nothing is installed.
- ``finest``: the Finest relay, part of Nestfi (cloud service ``turn``).
  Offered once it exists; until then saving it is refused.
- ``off``: no relay from Finest. For a Home Assistant Cloud subscriber the
  panel offers this twice: "Home Assistant Link" (``ha_link: true``, Home
  Assistant's own relay on) and "None" (``ha_link: false``, Home Assistant
  Cloud's ``cloud_ice_servers_enabled`` preference turned off, which Home
  Assistant applies at once). Other choices leave that preference alone.

The chosen relay is written to ``packages/finest_webrtc.yaml`` (web_rtc
ice_servers), which Home Assistant reads at start, so a change needs a
restart.

configuration.yaml has to load that folder (``packages: !include_dir_named
packages``). Finest never adds the line on its own: a save that needs it and
does not find it answers ``needs_packages_line`` with the exact lines, and the
panel asks "Add it for me" (``packages_line: "add"``, the line is written and
marked ``# added by Finest``) or "I'll add it myself" (the panel waits until
the line is there, then saves). "No relay" writes nothing, and empties an
earlier relay file that still lists relays (``relay_file_emptied``).
"""

from __future__ import annotations

import logging
import re
import secrets
import socket
from datetime import timedelta
from ipaddress import ip_address
from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant

from . import cloud_services as fcloud
from . import config_storage as fcfg
from . import go2rtc_coturn as fwebrtc
from . import install_mode as finstall
from . import nestfi_access as fnestfi_access
from . import nestfi_addons as fnestfi_addons
from .ws_common import _require_ha_admin

_LOGGER = logging.getLogger(__name__)

_DOMAIN = "finest_app"
CONF_CAMERA_RELAY = "camera_relay"

MODE_AUTO = "auto"
MODE_ADDON = "addon"
MODE_OWN = "own"
MODE_FINEST = "finest"
MODE_OFF = "off"
MODES = (MODE_AUTO, MODE_ADDON, MODE_OWN, MODE_FINEST, MODE_OFF)

DEFAULT_PORT = 3478

#: How often a dynamic DNS name behind the add-on relay is looked up again.
ADDON_REFRESH_INTERVAL = timedelta(minutes=15)
_ADDON_WATCH_KEY = "camera_relay_address_unsub"
_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)

_TURN_USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
MIN_RELAY_PASSWORD = 12
MIN_RELAY_PORTS = 10
#: The add-on relay's username when the owner leaves it blank. Never shown in
#: the panel (a blank field means "picked automatically").
AUTO_USERNAME = "finest"

#: The Finest relay is not running yet. When it is, this turns into a check
#: that it answers, and ``finest`` becomes selectable for homes with ``turn``.
FINEST_RELAY_LIVE = False


def default_own() -> dict[str, Any]:
    return {"host": "", "port": DEFAULT_PORT, "tls": False, "username": "", "password": ""}


def normalize_own(raw: Any) -> dict[str, Any]:
    out = default_own()
    if not isinstance(raw, dict):
        return out
    host = str(raw.get("host") or "").strip()
    # Pasted URLs: "turn:relay.example.com:3478?transport=udp" or
    # "https://relay.example.com" both mean the host.
    for prefix in ("turns:", "turn:", "https://", "http://"):
        if host.lower().startswith(prefix):
            host = host[len(prefix):]
    host = host.split("?", 1)[0].split("/", 1)[0]
    if host.count(":") == 1:
        host, _, port = host.partition(":")
        if port.isdigit():
            out["port"] = int(port)
    out["host"] = host.strip()
    try:
        port = int(raw.get("port") or out["port"])
    except (TypeError, ValueError):
        port = out["port"]
    out["port"] = port if 1 <= port <= 65535 else DEFAULT_PORT
    out["tls"] = bool(raw.get("tls"))
    out["username"] = str(raw.get("username") or "").strip()
    out["password"] = str(raw.get("password") or "")
    return out


def own_ice_servers(own: dict[str, Any]) -> list[dict[str, str]]:
    """The relay entries Home Assistant hands to the app, cheapest first."""
    o = normalize_own(own)
    if not o["host"]:
        return []
    if o["tls"]:
        urls = [f"turns:{o['host']}:{o['port']}?transport=tcp"]
    else:
        urls = [
            f"turn:{o['host']}:{o['port']}?transport=udp",
            f"turn:{o['host']}:{o['port']}?transport=tcp",
        ]
    return [{"url": u, "username": o["username"], "credential": o["password"]} for u in urls]


def validate_own(own: dict[str, Any]) -> str | None:
    o = normalize_own(own)
    if not o["host"]:
        return "Enter the relay's address."
    if not o["username"] or not o["password"]:
        return "Enter the relay's username and password."
    return None


# ---- The add-on relay on an own home ---------------------------------------


def normalize_address(raw: Any) -> str:
    """The home's public address or dynamic DNS name, as typed or pasted
    (a URL or ``host:port`` means the host)."""
    text = str(raw or "").strip().lower()
    for prefix in ("turns:", "turn:", "https://", "http://"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    text = text.split("?", 1)[0].split("/", 1)[0]
    if text.count(":") == 1:
        text = text.split(":", 1)[0]
    return text.strip().rstrip(".")


def _ip_literal(address: str):
    try:
        return ip_address(address)
    except ValueError:
        return None


def address_problem(address: str) -> str | None:
    """Why this cannot be the add-on relay's public address, or None."""
    if not address:
        return "Enter your home's public address or dynamic DNS name."
    literal = _ip_literal(address)
    if literal is not None:
        if literal.version != 4:
            return "Enter an IPv4 address or a name; the relay does not use IPv6 here."
        if not literal.is_global:
            return (
                f"{address} is an address inside a network, not your home's public "
                "address. A “what is my IP” website shows the public one."
            )
        return None
    if not _HOSTNAME_RE.match(address):
        return "That is not an address or a name."
    return None


def _resolve_ipv4_sync(name: str) -> list[str]:
    rows = socket.getaddrinfo(name, None, socket.AF_INET, socket.SOCK_DGRAM)
    return [row[4][0] for row in rows]


async def async_resolve_public_ipv4(hass: HomeAssistant, address: str) -> str:
    """The public IPv4 behind the address. Raises ValueError with a message
    worth showing when there is none."""
    problem = address_problem(address)
    if problem:
        raise ValueError(problem)
    if _ip_literal(address) is not None:
        return address
    try:
        found = await hass.async_add_executor_job(_resolve_ipv4_sync, address)
    except OSError as err:
        raise ValueError(
            f"{address} could not be looked up. Check the name, and that it has an IPv4 (A) record."
        ) from err
    for ip in found:
        if fnestfi_access.normalize_public_ipv4(ip):
            return ip
    shown = ", ".join(dict.fromkeys(found)) or "nothing"
    raise ValueError(
        f"{address} points at {shown}, which is not a public address. "
        "Point the name at your home's public address."
    )


def addon_ice_servers(address: str, username: str, password: str) -> list[dict[str, str]]:
    """The relay entries Home Assistant hands to the app for the add-on relay."""
    if not address:
        return []
    return own_ice_servers(
        {"host": address, "port": DEFAULT_PORT, "username": username, "password": password}
    )


def addon_port_forwards(coturn: dict[str, Any]) -> list[str]:
    """The router rules the add-on relay needs, to this machine's address."""
    s = fwebrtc.normalize_webrtc_turn_settings(coturn)
    target = s["listening_ip"] or "this Home Assistant"
    return [
        f"UDP {DEFAULT_PORT} to {target}",
        f"TCP {DEFAULT_PORT} to {target}",
        f"UDP {s['min_port']}–{s['max_port']} to {target}",
    ]


def addon_supported(hass: HomeAssistant) -> bool:
    """An own home whose Home Assistant can run add-ons. An installation runs
    the same add-on as ``auto``."""
    return fwebrtc.is_supervised_host(hass) and not finstall.is_appliance(hass)


async def _source_ip(hass: HomeAssistant) -> str:
    try:
        from homeassistant.components.network import async_get_source_ip  # noqa: PLC0415

        return await async_get_source_ip(hass) or ""
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Camera relay: could not find the home network address", exc_info=True)
        return ""


async def _host_ipv4s(hass: HomeAssistant) -> set[str]:
    """This machine's IPv4 addresses, or an empty set when Home Assistant
    cannot list them (then a typed address is taken on trust)."""
    try:
        from homeassistant.components.network import async_get_adapters  # noqa: PLC0415

        adapters = await async_get_adapters(hass)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Camera relay: could not list the network adapters", exc_info=True)
        return set()
    found: set[str] = set()
    for adapter in adapters or []:
        for row in (adapter or {}).get("ipv4") or []:
            if row.get("address"):
                found.add(str(row["address"]))
    return found


def normalize_addon_choices(raw: Any) -> dict[str, Any]:
    """What the owner may set on the add-on relay, as the panel sends it.
    A key left out keeps what is stored; a blank password keeps the stored
    one; a blank username or home network address means "pick it"."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for key in ("username", "password", "listening_ip"):
        if key in raw:
            out[key] = str(raw.get(key) or "").strip()
    for key in ("min_port", "max_port"):
        if raw.get(key) not in (None, ""):
            try:
                out[key] = int(raw[key])
            except (TypeError, ValueError):
                out[key] = -1
    return out


def addon_choices_problem(
    choices: dict[str, Any],
    *,
    min_port: int,
    max_port: int,
    host_ips: set[str] | None = None,
) -> str | None:
    """Why the owner's add-on relay settings cannot be used, or None.
    ``min_port``/``max_port`` are the range that would apply (the choice, or
    the stored one)."""
    username = choices.get("username") or ""
    if username and not _TURN_USERNAME_RE.match(username):
        return "The relay username can use letters, digits, dots, dashes and underscores, up to 64."
    password = choices.get("password") or ""
    if password:
        if len(password) < MIN_RELAY_PASSWORD:
            return f"Make the relay password at least {MIN_RELAY_PASSWORD} characters long."
        if len(password) > 128 or any(c.isspace() for c in password):
            return "The relay password cannot contain spaces and can be up to 128 characters."
        if password.lower().startswith("0x"):
            return "The relay password cannot start with 0x: Coturn reads that as a key, not a password."
    for port in (min_port, max_port):
        if not 1024 <= port <= 65535:
            return "Relay ports go from 1024 to 65535."
    if max_port < min_port:
        return "The highest relay port must be above the lowest."
    if max_port - min_port + 1 < MIN_RELAY_PORTS:
        return f"Give the relay at least {MIN_RELAY_PORTS} ports; each camera view uses some."
    if min_port <= DEFAULT_PORT <= max_port:
        return f"Keep port {DEFAULT_PORT} out of the relay range: the relay listens on it."
    listening_ip = choices.get("listening_ip") or ""
    if listening_ip:
        literal = _ip_literal(listening_ip)
        if literal is None or literal.version != 4:
            return "Enter this machine's home network address as an IPv4 address, like 192.168.1.10."
        if not literal.is_private or literal.is_loopback or literal.is_link_local:
            return f"{listening_ip} is not an address on a home network."
        if host_ips and listening_ip not in host_ips:
            shown = ", ".join(sorted(host_ips))
            return f"{listening_ip} is not an address of this machine. Its addresses: {shown}."
    return None


async def _addon_settings(
    hass: HomeAssistant,
    address: str,
    external_ip: str,
    choices: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The Coturn settings for the add-on relay: the stored ones (username,
    password, ports) with the owner's choices on top, this machine's home
    network address (theirs, or found now) and the public address filled in.
    Raises ValueError when one cannot be used or found."""
    choices = choices or {}
    coturn = fwebrtc.normalize_webrtc_turn_settings(await fwebrtc.get_from_global(hass))
    min_port = choices.get("min_port", coturn["min_port"])
    max_port = choices.get("max_port", coturn["max_port"])
    host_ips = await _host_ipv4s(hass) if choices.get("listening_ip") else None
    problem = addon_choices_problem(choices, min_port=min_port, max_port=max_port, host_ips=host_ips)
    if problem:
        raise ValueError(problem)
    coturn["enabled"] = True
    coturn["min_port"], coturn["max_port"] = min_port, max_port
    coturn["listening_ip"] = (
        choices.get("listening_ip") or await _source_ip(hass) or coturn["listening_ip"]
    )
    if not coturn["listening_ip"]:
        raise ValueError(
            "This Home Assistant's address on the home network could not be found. "
            "Enter it under Advanced, or check Settings › System › Network."
        )
    # The add-on's own default username is "turnuser"; this relay signs in as
    # AUTO_USERNAME unless the owner chose one, with a password of its own.
    coturn["turn_username"] = choices.get("username") or AUTO_USERNAME
    if choices.get("password"):
        coturn["turn_password"] = choices["password"]
    coturn = await async_fill_auto_defaults(hass, coturn)
    coturn["external_ip"] = external_ip
    coturn["turn_realm"] = address
    err = fwebrtc.validate_webrtc_turn_settings(coturn)
    if err:
        raise ValueError(err)
    return coturn


async def _async_apply_addon(
    hass: HomeAssistant,
    address: str,
    coturn: dict[str, Any],
    *,
    allow_config_write: bool,
) -> dict[str, Any]:
    """Store the Coturn settings, hand Home Assistant the relay, and install,
    set up and start the add-on."""
    coturn = await fwebrtc.set_on_global(hass, coturn)
    result = await fwebrtc.async_write_ice_servers(
        hass,
        addon_ice_servers(address, coturn["turn_username"], coturn["turn_password"]),
        allow_config_write=allow_config_write,
    )
    addon = await fwebrtc.install_and_configure_coturn(hass, coturn)
    result["coturn"] = addon
    if not addon.get("ok"):
        result["errors"].append(f"Coturn add-on: {addon.get('error') or 'could not be started'}")
    result["port_forwards"] = addon_port_forwards(coturn)
    return result


async def _async_stop_addon(hass: HomeAssistant, result: dict[str, Any]) -> None:
    """Leaving the add-on relay: Coturn stops and stays stopped (nothing is
    uninstalled; Settings › Add-ons does that)."""
    coturn = fwebrtc.normalize_webrtc_turn_settings(await fwebrtc.get_from_global(hass))
    if coturn["enabled"]:
        await fwebrtc.set_on_global(hass, {**coturn, "enabled": False})
    stopped = await fwebrtc.async_stop_coturn(hass)
    result["coturn"] = stopped
    if not stopped.get("ok"):
        result.setdefault("errors", []).append(
            f"Coturn add-on: {stopped.get('error') or 'could not be stopped'}"
        )


async def async_refresh_addon_address(hass: HomeAssistant) -> bool:
    """Look the add-on relay's name up again, and when it points somewhere new,
    tell Coturn (its options and a restart). Returns whether it changed.

    The app reaches the relay by name, so only Coturn's announced address goes
    stale when a dynamic address changes."""
    if finstall.is_appliance(hass):
        return False
    block = await _load_block(hass)
    if block.get("mode") != MODE_ADDON:
        return False
    address = normalize_address((block.get("addon") or {}).get("address"))
    if not address or _ip_literal(address) is not None:
        return False
    try:
        external_ip = await async_resolve_public_ipv4(hass, address)
    except ValueError as err:
        _LOGGER.debug("Camera relay: %s", err)
        return False
    coturn = fwebrtc.normalize_webrtc_turn_settings(await fwebrtc.get_from_global(hass))
    if not coturn["enabled"] or coturn["external_ip"] == external_ip:
        return False
    coturn = await fwebrtc.set_on_global(hass, {**coturn, "external_ip": external_ip})
    result = await fwebrtc.install_and_configure_coturn(hass, coturn)
    if result.get("ok"):
        _LOGGER.info("Camera relay: %s now points at a new address; Coturn restarted with it", address)
    else:
        _LOGGER.warning("Camera relay: could not give Coturn the new address: %s", result.get("error"))
    return True


def async_start_address_watch(hass: HomeAssistant) -> None:
    """Check the add-on relay's name now and every ADDON_REFRESH_INTERVAL."""
    from homeassistant.helpers.event import async_track_time_interval  # noqa: PLC0415

    data = hass.data.setdefault(_DOMAIN, {})
    if data.get(_ADDON_WATCH_KEY):
        return

    async def _check(_now=None) -> None:
        try:
            await async_refresh_addon_address(hass)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Camera relay: the address check failed")

    data[_ADDON_WATCH_KEY] = async_track_time_interval(hass, _check, ADDON_REFRESH_INTERVAL)
    hass.async_create_background_task(_check(), "finest camera relay address check")


def async_stop_address_watch(hass: HomeAssistant) -> None:
    unsub = hass.data.get(_DOMAIN, {}).pop(_ADDON_WATCH_KEY, None)
    if callable(unsub):
        unsub()


async def _load_block(hass: HomeAssistant) -> dict[str, Any]:
    store = fcfg.get_store(hass, _DOMAIN, fcfg.STORAGE_KEY_CONFIG)
    raw = await store.async_load()
    block = fcfg.get_global_entry(raw if isinstance(raw, dict) else {}).get(CONF_CAMERA_RELAY)
    return dict(block) if isinstance(block, dict) else {}


async def _save_block(hass: HomeAssistant, block: dict[str, Any]) -> None:
    await fcfg.edit_global(
        hass, _DOMAIN, lambda entry: entry.update({CONF_CAMERA_RELAY: block})
    )


def default_mode(hass: HomeAssistant, coturn_enabled: bool) -> str:
    """Before anyone chose: an installation whose relay is on is ``auto``."""
    return MODE_AUTO if finstall.is_appliance(hass) and coturn_enabled else MODE_OFF


async def async_get(hass: HomeAssistant) -> dict[str, Any]:
    """The stored choice, with the mode resolved for homes that never chose."""
    block = await _load_block(hass)
    mode = block.get("mode")
    if mode not in MODES:
        coturn = fwebrtc.normalize_webrtc_turn_settings(await fwebrtc.get_from_global(hass))
        mode = default_mode(hass, coturn["enabled"])
    elif mode == MODE_ADDON and finstall.is_appliance(hass):
        # An own home that became an installation: the same Coturn, now run
        # by Finest.
        mode = MODE_AUTO
    addon = block.get("addon") if isinstance(block.get("addon"), dict) else {}
    return {
        "mode": mode,
        "own": normalize_own(block.get("own")),
        "addon": {
            "address": normalize_address(addon.get("address")),
            # Blank: picked automatically (this machine's address, AUTO_USERNAME).
            "listening_ip": str(addon.get("listening_ip") or "").strip(),
            "username": str(addon.get("username") or "").strip(),
        },
    }


def finest_available(hass: HomeAssistant) -> bool:
    return FINEST_RELAY_LIVE and fcloud.has_service(hass, fcloud.TURN)


def ha_cloud_relay(hass: HomeAssistant) -> bool:
    """Home Assistant Cloud subscribers get Home Assistant's own relay."""
    try:
        from homeassistant.components import cloud  # noqa: PLC0415

        return bool(cloud.async_active_subscription(hass))
    except Exception:  # noqa: BLE001 - cloud not loaded or API changed
        return False


def _cloud_prefs(hass: HomeAssistant) -> Any:
    """Home Assistant Cloud's preferences, or None without a cloud login."""
    try:
        from homeassistant.components.cloud.const import DATA_CLOUD  # noqa: PLC0415

        cloud = hass.data.get(DATA_CLOUD)
        return cloud.client.prefs if cloud is not None else None
    except Exception:  # noqa: BLE001 - cloud not loaded or API changed
        return None


def ha_cloud_relay_enabled(hass: HomeAssistant) -> bool:
    """Whether Home Assistant hands out Home Assistant Cloud's relay (the
    subscriber's own setting; on unless someone turned it off)."""
    prefs = _cloud_prefs(hass)
    try:
        return bool(prefs.cloud_ice_servers_enabled) if prefs is not None else False
    except Exception:  # noqa: BLE001
        return False


async def async_set_ha_cloud_relay(hass: HomeAssistant, enabled: bool) -> bool:
    """Turn Home Assistant Cloud's relay on or off. True when it changed."""
    prefs = _cloud_prefs(hass)
    if prefs is None or ha_cloud_relay_enabled(hass) == enabled:
        return False
    await prefs.async_update(cloud_ice_servers_enabled=enabled)
    return True


def _finest_remote_proxy(hass: HomeAssistant) -> bool:
    try:
        from . import remote_tunnel  # noqa: PLC0415

        return remote_tunnel.installation_proxy_mode(hass)
    except Exception:  # noqa: BLE001
        return False


def _finest_remote_off(hass: HomeAssistant) -> bool:
    try:
        from . import remote_tunnel  # noqa: PLC0415

        return remote_tunnel.installation_remote_off(hass)
    except Exception:  # noqa: BLE001
        return False


async def async_public_view(hass: HomeAssistant) -> dict[str, Any]:
    current = await async_get(hass)
    own = current["own"]
    proxy = _finest_remote_proxy(hass)
    remote_off = _finest_remote_off(hass)
    return {
        "mode": current["mode"],
        "own": {
            "host": own["host"],
            "port": own["port"],
            "tls": own["tls"],
            "username": own["username"],
            "password_set": bool(own["password"]),
        },
        "installation": finstall.is_appliance(hass),
        # An installation reached through Finest Remote has no public address:
        # its own relay (auto) works at home but not away from it.
        "finest_remote_proxy": proxy,
        # Off: Finest provides no remote access, so the installation's own
        # relay (its Finest t- name) is not reachable away from home either;
        # the owner's own remote access to Home Assistant is not affected.
        "finest_remote_off": remote_off,
        "relay_reachable_away": not ((proxy or remote_off) and current["mode"] == MODE_AUTO),
        "addon_supported": addon_supported(hass),
        "addon": await _addon_view(hass, current),
        "finest_service": fcloud.has_service(hass, fcloud.TURN),
        "finest_available": finest_available(hass),
        "ha_cloud_relay": ha_cloud_relay(hass),
        "ha_cloud_relay_enabled": ha_cloud_relay_enabled(hass),
        "packages_include": await fwebrtc.async_packages_include_status(hass),
    }


async def _addon_view(hass: HomeAssistant, current: dict[str, Any]) -> dict[str, Any]:
    """The add-on relay as the panel shows it. The add-on's state is only
    asked for while it is the choice (it is a Supervisor round trip)."""
    view: dict[str, Any] = {"address": current["addon"]["address"]}
    if not addon_supported(hass):
        return view
    coturn = fwebrtc.normalize_webrtc_turn_settings(await fwebrtc.get_from_global(hass))
    password_set = bool(coturn["turn_password"])
    # What the Advanced fields show, also before the first Save, so the panel
    # can list the port forwards before anything is installed.
    view["settings"] = {
        # Only one the owner chose; blank means picked automatically.
        "username": current["addon"]["username"],
        "password_set": password_set,
        "min_port": coturn["min_port"],
        "max_port": coturn["max_port"],
        "listening_ip": current["addon"]["listening_ip"],
        "detected_listening_ip": await _source_ip(hass),
        "relay_port": DEFAULT_PORT,
    }
    if current["mode"] != MODE_ADDON:
        return view
    status = await fwebrtc.get_coturn_addon_status(hass)
    view.update(
        {
            "listening_ip": coturn["listening_ip"],
            "external_ip": coturn["external_ip"],
            "username": coturn["turn_username"],
            "port_forwards": addon_port_forwards(coturn),
            "coturn": {
                "installed": bool(status.get("installed")),
                "running": bool(status.get("running")),
                "error": status.get("error"),
            },
        }
    )
    return view


async def async_package_servers(hass: HomeAssistant) -> list[dict[str, str]] | None:
    """Relays for ``finest_webrtc.yaml`` when the owner chose their own, else
    None (the installation relay's own entries, or none, apply)."""
    current = await async_get(hass)
    if current["mode"] == MODE_OWN:
        return own_ice_servers(current["own"])
    return None


async def async_fill_auto_defaults(hass: HomeAssistant, settings: dict[str, Any]) -> dict[str, Any]:
    """What an installation's relay needs that nobody should have to type:
    this machine's address on the home network and a relay password."""
    out = dict(settings)
    if not str(out.get("listening_ip") or "").strip():
        try:
            from homeassistant.components.network import async_get_source_ip  # noqa: PLC0415

            out["listening_ip"] = await async_get_source_ip(hass) or ""
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Camera relay: could not find the home network address", exc_info=True)
    if not str(out.get("turn_username") or "").strip():
        out["turn_username"] = "finest"
    if not str(out.get("turn_password") or "").strip():
        out["turn_password"] = secrets.token_urlsafe(18)
    return out


PACKAGES_LINE_ADD = "add"


async def async_save(
    hass: HomeAssistant,
    mode: str,
    own: dict[str, Any] | None = None,
    *,
    packages_line: str | None = None,
    addon: dict[str, Any] | None = None,
    ha_link: bool | None = None,
) -> dict[str, Any]:
    """Store the choice and apply it. Raises ValueError with a message worth
    showing when the choice cannot be made.

    A relay (any mode but ``off``) needs configuration.yaml to load
    ``packages/``. Without that line and without ``packages_line="add"``
    nothing is stored or written: the answer is ``needs_packages_line`` with
    the lines, for the panel to ask.

    ``addon`` holds the add-on relay's public address or name (``address``)
    and what the owner set under Advanced (``username``, ``password``,
    ``min_port``, ``max_port``, ``listening_ip``, see
    ``normalize_addon_choices``); a key left out keeps what is stored."""
    if mode not in MODES:
        raise ValueError("Unknown relay choice.")
    installation = finstall.is_appliance(hass)
    if mode == MODE_AUTO and not installation:
        raise ValueError("The automatic relay comes with a Finest installation.")
    if mode == MODE_FINEST and not finest_available(hass):
        raise ValueError("The Finest relay is not available for this home yet.")
    if mode == MODE_ADDON and installation:
        raise ValueError("On a Finest installation, Self-hosted relay runs this relay for you.")
    if mode == MODE_ADDON and not fwebrtc.is_supervised_host(hass):
        raise ValueError(
            "Running the relay here needs Home Assistant OS or a Supervised installation, "
            "which can run add-ons. Choose My own relay instead."
        )

    block = await _load_block(hass)
    previous_mode = block.get("mode")
    previous_addon = block.get("addon") if isinstance(block.get("addon"), dict) else {}
    address = normalize_address(
        addon["address"] if addon and "address" in addon else previous_addon.get("address")
    )
    choices = normalize_addon_choices(addon)
    for key in ("listening_ip", "username"):
        if key not in choices and previous_addon.get(key):
            choices[key] = str(previous_addon[key]).strip()
    previous_own = normalize_own(block.get("own"))
    if own is not None:
        merged = {**previous_own, **{k: v for k, v in own.items() if v is not None}}
        # A blank password in the form means "keep the one you have".
        if not str((own or {}).get("password") or ""):
            merged["password"] = previous_own["password"]
        new_own = normalize_own(merged)
    else:
        new_own = previous_own
    if mode == MODE_OWN:
        err = validate_own(new_own)
        if err:
            raise ValueError(err)

    if mode == MODE_AUTO and not await fnestfi_addons.nestfi_access_is_ready(hass):
        raise ValueError("Set up remote access first; the relay takes its name from it.")

    addon_coturn: dict[str, Any] | None = None
    if mode == MODE_ADDON:
        external_ip = await async_resolve_public_ipv4(hass, address)
        addon_coturn = await _addon_settings(hass, address, external_ip, choices)

    allow_config_write = packages_line == PACKAGES_LINE_ADD
    if mode != MODE_OFF:
        include = await fwebrtc.async_packages_include_status(hass)
        if not include.get("present") and not allow_config_write:
            return {
                "needs_packages_line": True,
                "packages_include": include,
                "core_restart_recommended": False,
                "errors": [],
                "relay": await async_public_view(hass),
            }

    await _save_block(
        hass,
        {
            "mode": mode,
            "own": new_own,
            "addon": {
                "address": address,
                # Only checked ones are kept (they are checked in addon mode).
                **{
                    key: choices.get(key, "")
                    if mode == MODE_ADDON
                    else str(previous_addon.get(key) or "").strip()
                    for key in ("listening_ip", "username")
                },
            },
        },
    )

    coturn = fwebrtc.normalize_webrtc_turn_settings(await fwebrtc.get_from_global(hass))
    if installation:
        # The installation path writes the package (with the owner's relay in
        # own mode, see go2rtc_coturn.apply_webrtc_turn_settings) and starts
        # or stops Coturn.
        coturn["enabled"] = mode == MODE_AUTO
        if coturn["enabled"]:
            coturn = await async_fill_auto_defaults(hass, coturn)
            sync = await fwebrtc.sync_webrtc_fields_from_access(hass)
            derived = sync.get("derived") or {}
            for key, field in (("external_ip", "external_ip"), ("turn_realm", "turn_realm")):
                if derived.get(key):
                    coturn[field] = derived[key]
            err = fwebrtc.validate_webrtc_turn_settings(coturn)
            if err:
                raise ValueError(err)
        result = await fwebrtc.apply_webrtc_turn_settings(
            hass, coturn, allow_config_write=allow_config_write
        )
    elif mode == MODE_ADDON:
        result = await _async_apply_addon(
            hass, address, addon_coturn, allow_config_write=allow_config_write
        )
    else:
        servers = own_ice_servers(new_own) if mode == MODE_OWN else []
        result = await fwebrtc.async_write_ice_servers(
            hass, servers, allow_config_write=allow_config_write
        )
        if previous_mode == MODE_ADDON or coturn["enabled"]:
            await _async_stop_addon(hass, result)
    if mode == MODE_OFF and ha_link is not None and ha_cloud_relay(hass):
        result["ha_link_changed"] = await async_set_ha_cloud_relay(hass, ha_link)
    return {**result, "relay": await async_public_view(hass)}


@websocket_api.websocket_command({vol.Required("type"): "finest_app/get_camera_relay"})
@websocket_api.async_response
async def ws_get_camera_relay(hass, connection, msg):
    if not _require_ha_admin(connection):
        connection.send_error(msg["id"], "forbidden", "Only an administrator can do this.")
        return
    connection.send_result(msg["id"], await async_public_view(hass))


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/save_camera_relay",
        vol.Required("mode"): vol.In(MODES),
        vol.Optional("own"): {
            vol.Optional("host"): str,
            vol.Optional("port"): vol.Coerce(int),
            vol.Optional("tls"): bool,
            vol.Optional("username"): str,
            vol.Optional("password"): str,
        },
        vol.Optional("addon"): {
            vol.Optional("address"): str,
            vol.Optional("username"): str,
            vol.Optional("password"): str,
            vol.Optional("min_port"): vol.Any(None, vol.Coerce(int)),
            vol.Optional("max_port"): vol.Any(None, vol.Coerce(int)),
            vol.Optional("listening_ip"): str,
        },
        vol.Optional("packages_line"): vol.In((PACKAGES_LINE_ADD,)),
        vol.Optional("ha_link"): bool,
    }
)
@websocket_api.async_response
async def ws_save_camera_relay(hass, connection, msg):
    if not _require_ha_admin(connection):
        connection.send_error(msg["id"], "forbidden", "Only an administrator can do this.")
        return
    try:
        result = await async_save(
            hass,
            msg["mode"],
            msg.get("own"),
            packages_line=msg.get("packages_line"),
            addon=msg.get("addon"),
            ha_link=msg.get("ha_link"),
        )
    except ValueError as err:
        connection.send_error(msg["id"], "invalid_settings", str(err))
        return
    connection.send_result(msg["id"], result)
