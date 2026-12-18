"""Does this home's own DNS answer `i-{core}` with the appliance's LAN address?

The two names are split deliberately: public DNS answers
both `e-` and `i-` with the home's **WAN** address, so neither name dangles, no
RFC1918 address is published (resolvers with rebind protection would strip it),
and ACME can issue for both. The LAN fast path exists only because the home's own
DNS — the UniFi override — answers `i-{core}` with the proxy's LAN address
instead.

That override is the one part of the chain nothing provisions and nothing checks.
When it is missing the home still works, quietly, over NAT hairpin — until
something depends on local and remote being distinguishable. The app's camera
path is exactly that: on a local socket it drops TURN entirely, so a home that
only *looks* local leaves a remote camera with no reachable candidate.

This module turns that invisible dependency into a reported fact.

An installation with Finest Remote on (proxy mode) has no public address:
Finest removes the public records of ``i-`` and ``t-``, so there is no WAN to
hairpin to and the router's override is the only way phones at home find the
LAN name. Then ``proxy_mode`` is passed: no WAN comparison, and a public
answer (a resolver still holding the old record) or none at all says the
override is missing, in those words. The same holds when the owner chose Off
(``remote_off``): Finest then provides no remote access and keeps no public
address for the home.
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Any, Callable, Iterable
from urllib.parse import urlparse

#: The override is present and points at this appliance.
STATUS_OK = "ok"
#: Resolves to the home's WAN address — no override, local traffic hairpins.
STATUS_HAIRPIN = "hairpin"
#: A private address, but not this appliance's. Stale or wrong override.
STATUS_STALE_OVERRIDE = "stale_override"
#: A public address that is not even this home's WAN.
STATUS_FOREIGN = "foreign"
#: The name did not resolve at all from here.
STATUS_UNRESOLVED = "unresolved"
#: Not enough configuration to judge (no local URL, or no known LAN address).
STATUS_UNKNOWN = "unknown"


def is_private_address(value: str | None) -> bool:
    """True for loopback / RFC1918 / unique-local addresses."""
    text = str(value or "").strip()
    if not text:
        return False
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return False
    return bool(addr.is_private or addr.is_loopback or addr.is_link_local)


def host_from_url(url: str | None) -> str:
    """Hostname out of a base URL, tolerating a bare host."""
    text = str(url or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = f"https://{text}"
    try:
        return (urlparse(text).hostname or "").strip().lower()
    except ValueError:
        return ""


def evaluate_lan_dns(
    *,
    hostname: str,
    resolved: Iterable[str],
    lan_ip: str,
    wan_ip: str = "",
    proxy_mode: bool = False,
    remote_off: bool = False,
) -> dict[str, Any]:
    """Judge one resolution result. Pure; the lookup happens elsewhere.

    ``remote_off``: the owner chose Off, so Finest provides no remote access
    and keeps no public address for this home; judged as in proxy mode (no
    WAN comparison), in words that say so.

    ``lan_ip`` is what the appliance believes its own LAN address to be — the
    Coturn ``listening_ip``, which is already operator-set and already correct
    wherever TURN works at all.
    """
    addresses = [str(a).strip() for a in resolved if str(a).strip()]
    lan = str(lan_ip or "").strip()
    # In proxy mode, and with Off, Finest keeps no public address to compare with.
    why = (
        "While Finest Remote is on"
        if proxy_mode
        else "While Finest provides no remote access for this home"
    )
    proxy_mode = proxy_mode or remote_off
    wan = "" if proxy_mode else str(wan_ip or "").strip()
    host = str(hostname or "").strip().lower()

    result: dict[str, Any] = {
        "hostname": host,
        "resolved": addresses,
        "lan_ip": lan,
        "wan_ip": wan,
        "status": STATUS_UNKNOWN,
        "override_present": False,
        "summary": "",
    }

    if not host or not lan:
        result["summary"] = (
            "Not enough configuration to check the LAN DNS override "
            "(needs the home's local URL and the Coturn listening IP)."
        )
        return result

    if not addresses:
        result["status"] = STATUS_UNRESOLVED
        result["summary"] = (
            f"{host} does not resolve from the appliance. {why}, "
            f"{host} has no public record, so phones at home find this Home Assistant "
            f"only through the router's DNS: point {host} at {lan} there."
            if proxy_mode
            else f"{host} does not resolve from the appliance."
        )
        return result

    if lan in addresses:
        result["status"] = STATUS_OK
        result["override_present"] = True
        result["summary"] = f"{host} resolves to {lan} on this network. The local override is in place."
        return result

    if wan and wan in addresses:
        result["status"] = STATUS_HAIRPIN
        result["summary"] = (
            f"{host} resolves to the WAN address {wan} from inside the home, so "
            "there is no LAN DNS override and local traffic depends on NAT "
            f"hairpin. Point {host} at {lan} in the router's DNS."
        )
        return result

    if any(is_private_address(a) for a in addresses):
        result["status"] = STATUS_STALE_OVERRIDE
        result["override_present"] = True
        result["summary"] = (
            f"{host} resolves to {', '.join(addresses)}, which is a private "
            f"address but not this appliance ({lan}). The override is stale."
        )
        return result

    if proxy_mode:
        # Finest removed the public record; what answers is a cached copy.
        result["status"] = STATUS_HAIRPIN
        result["summary"] = (
            f"{host} resolves to {', '.join(addresses)}, a public address, but {why[0].lower()}{why[1:]} "
            f"{host} has no public record. Point {host} at {lan} "
            "in the router's DNS so phones at home reach this Home Assistant directly."
        )
        return result

    result["status"] = STATUS_FOREIGN
    result["summary"] = (
        f"{host} resolves to {', '.join(addresses)}, which is neither this "
        f"appliance ({lan}) nor this home's WAN address"
        + (f" ({wan})." if wan else ".")
    )
    return result


def resolve_host(hostname: str) -> list[str]:
    """Blocking A/AAAA lookup. Call via an executor, never on the event loop."""
    host = str(hostname or "").strip()
    if not host:
        return []
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except OSError:
        return []
    out: list[str] = []
    for info in infos:
        address = info[4][0] if len(info) > 4 and info[4] else None
        if address and address not in out:
            out.append(str(address))
    return out


async def async_collect_lan_dns_status(
    hass: Any,
    *,
    local_url: str,
    lan_ip: str,
    wan_ip: str = "",
    resolver: Callable[[str], list[str]] | None = None,
    proxy_mode: bool = False,
    remote_off: bool = False,
) -> dict[str, Any]:
    """Resolve the home's local hostname from the appliance and judge the answer."""
    host = host_from_url(local_url)
    if not host:
        return evaluate_lan_dns(
            hostname="", resolved=[], lan_ip=lan_ip, wan_ip=wan_ip, proxy_mode=proxy_mode,
            remote_off=remote_off,
        )
    lookup = resolver or resolve_host
    try:
        resolved = await hass.async_add_executor_job(lookup, host)
    except Exception:  # noqa: BLE001 - a failed lookup is a reportable state
        resolved = []
    return evaluate_lan_dns(
        hostname=host,
        resolved=resolved or [],
        lan_ip=lan_ip,
        wan_ip=wan_ip,
        proxy_mode=proxy_mode,
        remote_off=remote_off,
    )
