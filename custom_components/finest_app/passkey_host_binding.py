"""Passkey challenges bound to the address the app reached (host-v1).

Every home shares the RP ID ``ui.nestfi.rs`` and the same expected origins,
so nothing in a WebAuthn assertion says which home it was meant for. A server
the app is pointed at (a crafted QR, a spoofed mDNS entry, a typed address)
could fetch another home's ``login_begin`` options, hand them to the app, and
relay the assertion back to that home, which minted tokens for the victim.

With host-v1 the app sends ``binding: "host-v1"`` and the host it is talking
to. The home accepts that host only when it is one of its own addresses
(:func:`async_accepted_hosts`), stores it with the challenge, and echoes it.
The challenge the app passes to the platform is not the server's random value
but ``SHA-256(server challenge || host)`` (:func:`bound_challenge`), which the
app computes from the address it actually reached. The finish leg verifies the
assertion against the challenge derived from the stored host. A relay cannot
change what the authenticator signed and cannot make the home accept its own
address, so a relayed assertion never verifies.

The host is the URL's host name, lower-cased, without port, scheme, brackets
or a trailing dot: the app and the home normalize it the same way
(:func:`normalize_host`, ``passkeyBindingHost`` in the app).
"""

from __future__ import annotations

import hashlib
import ipaddress
import logging
import socket
from typing import Any
from urllib.parse import urlsplit

from webauthn.helpers import base64url_to_bytes, bytes_to_base64url

_LOGGER = logging.getLogger(__name__)

BINDING_V1 = "host-v1"
HOST_NOT_RECOGNIZED = "host_not_recognized"


def normalize_host(raw: Any) -> str:
    """``E-ABC.ui.nestfi.rs.`` -> ``e-abc.ui.nestfi.rs``; ``[fe80::1]`` -> ``fe80::1``."""
    host = str(raw or "").strip().lower()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    host = host.split("%", 1)[0]  # IPv6 zone id
    return host.rstrip(".")


def host_of_url(url: Any) -> str:
    text = str(url or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = f"//{text}"
    try:
        return normalize_host(urlsplit(text).hostname or "")
    except ValueError:
        return ""


def bound_challenge(challenge_b64: str, host: str) -> str:
    """The challenge the authenticator signs under host-v1."""
    digest = hashlib.sha256(
        base64url_to_bytes(challenge_b64) + normalize_host(host).encode("utf-8")
    ).digest()
    return bytes_to_base64url(digest)


def requested_host(data: Any) -> tuple[bool, str]:
    """(binding requested, normalized host) from a begin request body."""
    if not isinstance(data, dict) or data.get("binding") != BINDING_V1:
        return False, ""
    return True, normalize_host(data.get("host"))


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


async def async_accepted_hosts(hass) -> set[str]:
    """Every address of this home the app may legitimately reach.

    The nestfi names (installations), the Finest Remote name of an own home
    that has one (``remote_tunnel.accepted_host``), Home Assistant's internal
    and external URLs, the Home Assistant Cloud remote addresses (its own and every custom
    domain the remote certificate serves), this machine's network
    addresses and its ``.local`` names. Loopback is never one: nothing on the
    phone itself is this home. An own home reached under a name Home Assistant
    does not know (a reverse proxy not set as the external URL) is refused
    with ``host_not_recognized``; setting that URL in Home Assistant fixes it.
    """
    hosts: set[str] = set()

    try:
        from . import nestfi_access as nestfi  # noqa: PLC0415
        from .session_storage import _nestfi_access_snapshot  # noqa: PLC0415

        core = str(_nestfi_access_snapshot(hass).get("access_core") or "")
        hosts.update(normalize_host(h) for h in nestfi.proxy_domains_from_core(core))
    except Exception:  # noqa: BLE001
        _LOGGER.debug("passkey hosts: no nestfi names", exc_info=True)

    try:
        # Finest Remote: an own home's e- name, which ends TLS here.
        from . import remote_tunnel  # noqa: PLC0415

        hosts.add(normalize_host(remote_tunnel.accepted_host(hass)))
    except Exception:  # noqa: BLE001
        _LOGGER.debug("passkey hosts: no Finest Remote name", exc_info=True)

    config = getattr(hass, "config", None)
    for attr in ("internal_url", "external_url"):
        hosts.add(host_of_url(getattr(config, attr, None)))

    try:
        # Custom domains first, then the instance's own; Home Assistant lists
        # only the ones its remote certificate serves. async_remote_ui_url
        # alone gives just the instance's, so a home reached under its custom
        # domain was refused with host_not_recognized.
        from homeassistant.components.cloud import async_remote_ui_urls  # noqa: PLC0415

        hosts.update(host_of_url(url) for url in async_remote_ui_urls(hass))
    except Exception:  # noqa: BLE001 - no cloud, or remote UI off
        pass

    try:
        from homeassistant.components import network  # noqa: PLC0415

        for adapter in await network.async_get_adapters(hass):
            for family in ("ipv4", "ipv6"):
                for item in adapter.get(family) or []:
                    hosts.add(normalize_host(item.get("address")))
    except Exception:  # noqa: BLE001
        _LOGGER.debug("passkey hosts: no network adapters", exc_info=True)

    try:
        name = normalize_host(socket.gethostname())
        if name:
            bare = name.split(".", 1)[0]
            hosts.update({name, bare, f"{bare}.local"})
    except OSError:
        pass
    hosts.add("homeassistant.local")

    return {h for h in hosts if h and not _is_loopback(h)}
