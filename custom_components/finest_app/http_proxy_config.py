"""Ensure Home Assistant trusts the Traefik add-on as a reverse proxy.

Since HA 2026.8 the ``http:`` settings (``use_x_forwarded_for`` /
``trusted_proxies``) live in the storage-backed stable/pending store
(``.storage/http``), not YAML; YAML is migrated once and then ignored. Get
this wrong and every proxied request is answered ``400 Bad Request`` — the
appliance is then unreachable through the add-on, locally and remotely.

The store makes that easy to get wrong without an operator:

- A new config is applied as a **trial**. If nobody promotes it within five
  minutes it auto-reverts and Home Assistant restarts. A sealed appliance has
  nobody to click, so a config staged by HA's own YAML migration (or by hand
  in the UI) reverts itself and the box drops back to a config with no proxy
  trust at all.
- If the config being applied cannot be bound, the store falls back
  (pending → stable → built-in default → default on the legacy port). The
  built-in default has **no** proxy trust, so a box can be serving a
  pair-less config while ``stable`` still reads perfectly in the UI.

So this module works off the config Home Assistant is *actually running*
(``active_config_type``), never off ``stable`` alone, and stages new configs
on the port Core currently holds so the staged config cannot fail to bind.

On HA < 2026.8 the store does not exist and this module is a no-op — those
installs read the ``http:`` YAML block directly.

Finest never restarts Home Assistant for this by itself. A staged config
waits for the next restart (the trial timer only runs once Home Assistant
starts on it), and the owner is told what was set: a persistent notification
and a note in the panel (Connection › Installer tools) with a Restart button
(``ha_changes.NOTICE_HTTP_PROXY``). The next start promotes it.
"""

from __future__ import annotations

import ipaddress
import logging
from typing import Any, Mapping

from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# The whole Supervisor (`hassio`) network, not just the add-on allocation
# range. Add-ons get 172.30.33.0/24 (Supervisor's DOCKER_IPV4_NETWORK_RANGE),
# but depending on how an add-on reaches Core the peer can also present as the
# bridge gateway 172.30.32.1 — trusting only the /24 then yields "X-Forwarded-For
# from an untrusted proxy" and a 400 on every request. Everything in the /23 is
# inside the sealed box, so the wider network is the safe default; it is also
# the value hand-provisioned appliances have always used.
TRAEFIK_PROXY_NETWORK = "172.30.32.0/23"

# Metadata the store attaches to each config slot; not part of the config
# itself, so stripped before comparing slots (mirrors config.py _META_KEYS).
_META_KEYS = ("created_at", "error", "error_message")


def _strip_meta(config: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in config.items() if k not in _META_KEYS}


def proxy_trust_satisfied(config: Mapping[str, Any]) -> bool:
    """Whether ``config`` honours X-Forwarded-For from the Supervisor network.

    Any configured network that covers the whole Supervisor network counts, so
    an operator's own wider entry is accepted rather than duplicated.
    """
    if not config.get("use_x_forwarded_for"):
        return False
    target = ipaddress.ip_network(TRAEFIK_PROXY_NETWORK)
    for entry in config.get("trusted_proxies") or []:
        try:
            net = ipaddress.ip_network(str(entry), strict=False)
        except ValueError:
            continue
        if net.version == target.version and net.supernet_of(target):
            return True
    return False


def build_target_config(
    running: Mapping[str, Any], *, server_port: int | None = None
) -> dict[str, Any]:
    """Return the running config plus proxy trust, on a port that binds.

    Built from the **running** config so an operator's other settings survive,
    and pinned to the port Core currently holds: staging the stored default
    instead can move Core to a port something else already owns, which fails
    to bind and drops the box onto the pair-less fallback config.
    """
    target = _strip_meta(running)
    target["use_x_forwarded_for"] = True
    proxies = [str(p) for p in target.get("trusted_proxies") or []]
    if not proxy_trust_satisfied({**target, "trusted_proxies": proxies}):
        proxies.append(TRAEFIK_PROXY_NETWORK)
    target["trusted_proxies"] = proxies
    if server_port:
        target["server_port"] = server_port
    return target


def running_config(store: Any) -> dict[str, Any]:
    """Return the config Home Assistant is actually serving with.

    ``stable`` is not it: a fallback start (bind failure) runs the built-in
    default while ``stable`` keeps whatever the operator last confirmed.
    """
    from homeassistant.components.http.config import ActiveConfigType

    active = store.active_config_type
    if active is ActiveConfigType.PENDING and store.pending is not None:
        return dict(store.pending)
    if active is ActiveConfigType.STABLE:
        return dict(store.stable)
    # DEFAULT / DEFAULT_LEGACY_PORT — the built-in default, which has no
    # proxy trust whatever the stored slots say.
    return dict(store.default)


async def async_ensure_reverse_proxy_trusted(hass: HomeAssistant) -> dict[str, Any]:
    """Ensure the config Home Assistant is running trusts the add-on network.

    Returns a status dict (``ok`` plus what happened). Call this while Home
    Assistant is running and serving: a trial has to be promoted before the
    store's five-minute auto-revert fires. A newly staged config is announced
    (``restart_needed``), never applied by restarting on Finest's own.
    """
    try:
        from homeassistant.components.http.config import (
            ActiveConfigType,
            async_get_and_load_store,
        )
    except ImportError:
        # HA < 2026.8: http config is plain YAML, nothing to manage here.
        return {"ok": True, "skipped": "no http config store (HA < 2026.8)"}

    store = await async_get_and_load_store(hass)
    running = running_config(store)
    active = store.active_config_type
    server_port = getattr(getattr(hass, "http", None), "server_port", None)

    if proxy_trust_satisfied(running):
        if active is ActiveConfigType.PENDING:
            # A trial that already carries proxy trust — ours, HA's migrated
            # YAML, or one staged by hand. Home Assistant is up and serving
            # requests through it, which is exactly what promoting attests;
            # leaving it unpromoted means the auto-revert restarts the box
            # back onto a config with no proxy trust. Promotion applies
            # nothing new, it only records the running config as known-good.
            await store.async_promote_pending()
            _LOGGER.info(
                "Finest: the remote access settings are working and were kept "
                "(trusted proxies: %s)",
                running.get("trusted_proxies"),
            )
            await _async_record(hass, running, state="applied")
            return {"ok": True, "promoted": True}
        return {"ok": True, "changed": False}

    target = build_target_config(running, server_port=server_port)
    pending = store.pending
    if (
        pending is not None
        and pending.get("error") is not None
        and _strip_meta(pending) == target
    ):
        # This exact config already failed a trial; staging it again would
        # restart-loop the appliance.
        _LOGGER.warning(
            "Finest: the remote access settings did not work last time (%s), "
            "so they are not being tried again",
            pending.get("error"),
        )
        return {"ok": False, "error": "previous trial failed", "target": target}

    previous_pending = store.pending
    await store.async_set_pending(dict(target))
    if store.pending == previous_pending:
        # set_pending drops a config identical to stable. Stable is therefore
        # already correct, yet it is not what is running (or trust would be
        # satisfied) — meaning it could not be applied. Restarting would just
        # fail the same way, so report it instead of looping.
        _LOGGER.error(
            "Finest: the remote access settings are saved, but Home Assistant "
            "is still using its %s settings. Remote access through the Traefik "
            "add-on will not work until this is fixed",
            active.value if active is not None else "unknown",
        )
        return {"ok": False, "error": "stable already matches but is not applied"}

    _LOGGER.info(
        "Finest: saved new remote access settings (port %s, trusted proxies: %s, "
        "replacing the %s settings). They apply when Home Assistant restarts",
        target.get("server_port"),
        target.get("trusted_proxies"),
        active.value if active is not None else "unknown",
    )
    await _async_record(hass, target, state="staged")
    await _async_announce_restart(hass, target)
    return {"ok": True, "staged": True, "restart": False, "restart_needed": True}


def describe(config: Mapping[str, Any]) -> list[str]:
    """What Finest set, one line each, for the notification and the panel."""
    lines = [
        "Use X-Forwarded-For: on",
        "Trusted proxies: " + ", ".join(str(p) for p in config.get("trusted_proxies") or []),
    ]
    if config.get("server_port"):
        lines.append(f"Port: {config.get('server_port')}")
    return lines


async def _async_record(hass: HomeAssistant, config: Mapping[str, Any], *, state: str) -> None:
    from . import ha_changes  # noqa: PLC0415

    try:
        await ha_changes.async_record_change(
            hass,
            ha_changes.CHANGE_HTTP_PROXY,
            {
                "use_x_forwarded_for": bool(config.get("use_x_forwarded_for")),
                "trusted_proxies": [str(p) for p in config.get("trusted_proxies") or []],
                "server_port": config.get("server_port"),
                "state": state,
            },
        )
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Finest: could not record the proxy settings", exc_info=True)


async def _async_announce_restart(hass: HomeAssistant, config: Mapping[str, Any]) -> None:
    from . import ha_changes  # noqa: PLC0415

    await ha_changes.async_notice(
        hass,
        ha_changes.NOTICE_HTTP_PROXY,
        "Finest remote access",
        "Finest set Home Assistant to trust the remote access add-on (Traefik). "
        "Restart Home Assistant to apply it; until then remote access through "
        "the add-on does not work.",
        restart=True,
        area=ha_changes.AREA_INSTALLER,
        details=describe(config),
    )
