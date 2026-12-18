"""Remote access from Finest: the owner chooses Off, Finest Direct or Finest
Remote, on an own home and on a Finest installation alike.

Finest Remote: the home dials out to the tunnel server at every Finest site
and keeps a few idle links there. A phone that connects to the home's remote
name, ``https://e-<core>.ui.nestfi.rs``, is joined to one of them, and the
phone's TLS session ends here, inside Home Assistant, with the home's own Let's
Encrypt certificate; Home Assistant's own web app serves it. Finest carries
encrypted bytes it cannot read. No add-on, no port forward, no domain.

Finest Direct: the same name points at the home's own public address. An
installation's add-on answers there; on an own home the integration opens a
TLS port itself (``direct.py``) that the owner forwards port 443 to, and
ends the TLS exactly as the tunnel's phones are.

- ``client.py``: the tunnel protocol, per site (links, keepalive, backoff).
- ``tls_server.py``: the phone's TLS session and the address Home Assistant sees.
- ``direct.py``: an own home's Finest Direct port, its limits and a local check.
- ``cert.py``: an own home's ``e-`` certificate, its renewal and the weekly
  budget wait; an installation's own e-/i-/t- certificate, read only.
- ``manager.py``: the owner's choice, the address, and starting and stopping;
  the remote mode the Finest service keeps.
- ``ws.py``: ``finest_app/get_remote_tunnel`` / ``set_remote_tunnel`` /
  ``set_remote_tunnel_ha_url`` (owner only; the last one own homes only).

Only once the owner chose it. An installation's address does not change: the
same ``e-<core>`` name leads to the tunnel instead of its public address.
"""

from __future__ import annotations

import logging

from .manager import DATA_KEY, DOMAIN, RemoteTunnel, remote_url
from .cert import remote_name
from .ws import COMMANDS

_LOGGER = logging.getLogger(__name__)

__all__ = [
    "COMMANDS",
    "RemoteTunnel",
    "accepted_host",
    "async_setup",
    "async_unload",
    "finest_remote_enabled",
    "get_manager",
    "installation_proxy_mode",
    "installation_remote_mode",
    "installation_remote_off",
    "installation_summary",
    "serving_remote_url",
]


def get_manager(hass) -> RemoteTunnel | None:
    # Not isinstance: a test harness (or a module reload) can leave two copies
    # of the class around, and the one in hass.data is the one that runs.
    manager = hass.data.get(DOMAIN, {}).get(DATA_KEY)
    return manager if hasattr(manager, "serving") and hasattr(manager, "core") else None


def serving_remote_url(hass) -> str:
    """An own home's ``https://e-<core>.ui.nestfi.rs`` while Finest Remote is
    on, has its certificate and has a link waiting at some site, or Finest
    Direct is chosen, has its certificate and its port is open; otherwise "". An installation's remote URL is its own in either mode
    (``ws_auth._resolve_qr_urls`` answers it as ``nestfi``), so "" there."""
    manager = get_manager(hass)
    if manager is None:
        return ""
    try:
        if not manager.own_home():
            return ""
        return remote_url(manager.core) if manager.serving else ""
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Finest Remote: serving check failed", exc_info=True)
        return ""


def finest_remote_enabled(hass) -> bool | None:
    """Whether Finest provides an own home's remote address, for
    ``get_home_endpoints`` (``resolution.finest_remote_enabled``): True in
    Finest Remote and Finest Direct, False in Off. None (the key is left out)
    on an installation, whose remote URL is its own in every mode, and while
    the Finest service has not said whether the home has ``remote`` (no
    entitlement information yet)."""
    manager = get_manager(hass)
    if manager is None:
        return None
    try:
        if not manager.own_home() or manager.entitled() is None:
            return None
        return bool(manager.finest_active())
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Finest Remote: switch not readable", exc_info=True)
        return None


def installation_proxy_mode(hass) -> bool:
    """An installation whose name leads to Finest's tunnel (Finest Remote
    switched on): it has no public address, so nothing that needs one (the
    camera relay away from home, the hairpin check) applies."""
    manager = get_manager(hass)
    if manager is None:
        return False
    try:
        return bool(manager.proxy_mode())
    except Exception:  # noqa: BLE001
        return False


def installation_remote_mode(hass) -> str | None:
    """The remote mode an installation's owner chose (``off``, ``direct``,
    ``proxy``); None on an own home, whose answers (endpoints, camera relay,
    the LAN name check) are its own in every mode."""
    manager = get_manager(hass)
    if manager is None:
        return None
    try:
        if not manager.installation():
            return None
        return manager.remote_mode()
    except Exception:  # noqa: BLE001
        return None


def installation_remote_off(hass) -> bool:
    """Off: Finest provides no remote access for this home (its own, if it
    has any, is the remote address). The app is answered as an own home is;
    the camera relay and the LAN name check say Finest's own address is not
    there away from home."""
    return installation_remote_mode(hass) == "off"


def installation_summary(hass) -> dict | None:
    """What the installer's Remote access card may show (read only, no
    switch): None on an own home or before Finest has started."""
    manager = get_manager(hass)
    if manager is None:
        return None
    try:
        if not manager.installation():
            return None
        status = manager.status()
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Finest Remote: summary failed", exc_info=True)
        return None
    return {
        "enabled": status["enabled"],
        "mode": status["mode"],
        "state": status["state"],
        "serving": status["serving"],
        "direct_refused": status["direct_refused"],
        "public_address": status["public_address"],
        "remote_mode": status["remote_mode"],
        "remote_mode_pending": status["remote_mode_pending"],
    }


def accepted_host(hass) -> str:
    """The remote name of an own home that has one (for passkey host binding)."""
    manager = get_manager(hass)
    if manager is None or not manager.core:
        return ""
    try:
        return remote_name(manager.core) if manager.own_home() else ""
    except Exception:  # noqa: BLE001
        return ""


async def async_setup(hass) -> None:
    """Load the stored state and wait for Home Assistant to start. Never raises."""
    root = hass.data.setdefault(DOMAIN, {})
    if get_manager(hass) is not None:
        return
    manager = RemoteTunnel(hass)
    root[DATA_KEY] = manager
    try:
        await manager.async_setup()
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Finest Remote: could not start")


async def async_unload(hass) -> None:
    """Close every link, phones' streams included."""
    manager = hass.data.get(DOMAIN, {}).pop(DATA_KEY, None)
    if manager is not None and hasattr(manager, "async_unload"):
        try:
            await manager.async_unload()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Finest Remote: could not stop cleanly")
