"""WS handlers for WebRTC/TURN settings and the nestfi remote-access
appliance (Traefik add-on, network URLs).

Part of Phase 7 Stage 3e (first sub-stage: the standalone infra-config
group). All six handlers are HA-admin-gated device/appliance configuration
that talks to `go2rtc_coturn`, `nestfi_addons`, `nestfi_access` and
`config_flow` -- none of it touches the per-user config store, dashboard
layout, or people/access domain, which is what makes this sub-stage safe to
extract on its own ahead of the higher-risk dashboard-config and
people/access groups.

`__init__.py` re-imports all six and registers them exactly as before.

core_letsencrypt + nginx collapsed into the
single Traefik add-on; Coturn gained an enable/disable toggle.
"""

from __future__ import annotations

import logging

import voluptuous as vol
from homeassistant.components import websocket_api

from .ws_auth import (
    _first_finest_options,
    _update_options_fields,
)
from . import install_mode as finstall
from .ws_common import _require_ha_admin

_LOGGER = logging.getLogger(__name__)


def _refuse_on_own_home(hass, connection, msg) -> bool:
    """Finest remote access, its add-ons and the camera relay come with a
    Finest installation. On a home the owner set up, the account service
    refuses them, so answer that plainly instead of a failed fetch."""
    if finstall.is_appliance(hass):
        return False
    connection.send_error(
        msg["id"],
        "installation_only",
        "This comes with a Finest installation. A home you set up yourself "
        "uses Home Assistant's own remote access.",
    )
    return True


@websocket_api.websocket_command(
    {vol.Required("type"): "finest_app/get_webrtc_turn_settings"}
)
@websocket_api.async_response
async def ws_get_webrtc_turn_settings(hass, connection, msg):
    if not _require_ha_admin(connection):
        connection.send_error(msg["id"], "forbidden", "Only an administrator can do this.")
        return
    from . import go2rtc_coturn as fwebrtc
    from . import nestfi_addons as fnestfi_addons

    from . import lan_dns_check as flandns
    from . import nestfi_access as fnestfi

    from . import remote_tunnel as fremote

    settings = await fwebrtc.get_from_global(hass)
    sync = await fwebrtc.sync_webrtc_fields_from_access(hass)
    settings = sync.get("settings") or settings
    coturn = await fwebrtc.get_coturn_addon_status(hass)
    access_ready = await fnestfi_addons.nestfi_access_is_ready(hass)
    # Finest Remote on an installation: no public address, so the relay
    # cannot be reached away from home and no port forward would help.
    proxy_mode = fremote.installation_proxy_mode(hass)
    # Off: Finest provides no remote access, so the relay's Finest name has
    # no public address either; the owner's own remote access is theirs.
    remote_off = fremote.installation_remote_off(hass)
    # The LAN DNS override is the one link in the local path that nothing
    # provisions and nothing verifies; a home missing it works over hairpin and
    # says nothing, which is how a remote app session ends up believing it is
    # local and dropping TURN. Report it where the operator already looks.
    nest = fnestfi.read_nestfi(fnestfi.entry_options(hass))
    lan_dns = await flandns.async_collect_lan_dns_status(
        hass,
        local_url=str(nest.get("local_url") or ""),
        lan_ip=str(settings.get("listening_ip") or ""),
        wan_ip=str(settings.get("external_ip") or nest.get("wan_ip") or ""),
        proxy_mode=proxy_mode,
        remote_off=remote_off,
    )
    connection.send_result(
        msg["id"],
        {
            "settings": settings,
            "coturn": coturn,
            "repository_url": fwebrtc.STORE_REPOSITORY_URL,
            "port_forwards_preview": fwebrtc.build_port_forward_checklist(settings)
            if settings.get("listening_ip") and not proxy_mode and not remote_off
            else [],
            "access_ready": access_ready,
            "can_configure_webrtc": access_ready,
            "derived_from_access": sync.get("derived") or {},
            "lan_dns": lan_dns,
            "finest_remote_proxy": proxy_mode,
            "finest_remote_off": remote_off,
            # False: the relay has no public address while Finest Remote is
            # on, nor while Finest provides no remote access (Off).
            "relay_reachable_away": not (proxy_mode or remote_off),
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/save_webrtc_turn_settings",
        vol.Optional("enabled"): bool,
        vol.Optional("listening_ip"): str,
        vol.Optional("external_ip"): str,
        vol.Optional("turn_username"): str,
        vol.Optional("turn_password"): str,
        vol.Optional("turn_realm"): str,
        vol.Optional("min_port"): vol.Coerce(int),
        vol.Optional("max_port"): vol.Coerce(int),
        vol.Optional("webrtc_listen"): str,
        vol.Optional("packages_line"): vol.In(("add",)),
    }
)
@websocket_api.async_response
async def ws_save_webrtc_turn_settings(hass, connection, msg):
    if not _require_ha_admin(connection):
        connection.send_error(msg["id"], "forbidden", "Only an administrator can do this.")
        return
    if _refuse_on_own_home(hass, connection, msg):
        return
    from . import go2rtc_coturn as fwebrtc
    from . import nestfi_addons as fnestfi_addons

    current = await fwebrtc.get_from_global(hass)
    for key in (
        "enabled",
        "listening_ip",
        "external_ip",
        "turn_username",
        "turn_password",
        "turn_realm",
        "min_port",
        "max_port",
        "webrtc_listen",
    ):
        if key in msg:
            current[key] = msg[key]
    # Coturn / finest_webrtc.yaml need t-{core} from backend-brokered access.
    # Allow disable-only saves so a stuck home can turn the relay off.
    enabling_or_configuring = bool(current.get("enabled"))
    if enabling_or_configuring and not await fnestfi_addons.nestfi_access_is_ready(hass):
        connection.send_error(
            msg["id"],
            "access_not_ready",
            "Refresh the remote access details on the Access tab before setting "
            "up video calls (Coturn and WebRTC).",
        )
        return
    # Re-apply Access-derived WAN IP + realm so the form can't drift from
    # nestfi_wan_ip / t-{core} after a successful Access provision.
    sync = await fwebrtc.sync_webrtc_fields_from_access(hass)
    derived = sync.get("derived") or {}
    if derived.get("access_ready"):
        if derived.get("external_ip"):
            current["external_ip"] = derived["external_ip"]
        if derived.get("turn_realm"):
            current["turn_realm"] = derived["turn_realm"]
    err = fwebrtc.validate_webrtc_turn_settings(current)
    if err:
        connection.send_error(msg["id"], "invalid_settings", err)
        return
    allow_config_write = msg.get("packages_line") == "add"
    if current.get("enabled") and not allow_config_write:
        # Same rule as the camera relay: configuration.yaml is changed only
        # after the installer says "Add it for me" (camera_relay.py).
        include = await fwebrtc.async_packages_include_status(hass)
        if not include.get("present"):
            connection.send_result(
                msg["id"],
                {"needs_packages_line": True, "packages_include": include, "errors": []},
            )
            return
    result = await fwebrtc.apply_webrtc_turn_settings(
        hass, current, allow_config_write=allow_config_write
    )
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command(
    {vol.Required("type"): "finest_app/get_nestfi_access"}
)
@websocket_api.async_response
async def ws_get_nestfi_access(hass, connection, msg):
    if not _require_ha_admin(connection):
        connection.send_error(msg["id"], "forbidden", "Only an administrator can do this.")
        return
    from . import nestfi_addons as fnestfi_addons
    from .config_flow import nestfi_options_snapshot

    from . import remote_tunnel as fremote

    snap = nestfi_options_snapshot(_first_finest_options(hass))
    addons = await fnestfi_addons.get_nestfi_addons_status(hass)
    stored = await fnestfi_addons.read_traefik_stored_form(hass)
    access_ready = await fnestfi_addons.nestfi_access_is_ready(hass)
    finest_remote = fremote.installation_summary(hass)
    form_defaults = {
        # Full (triple-SAN) list — this is what the cert should cover, shown
        # to the operator; not the same as the HTTP router's domain set.
        "domains": fnestfi_addons.domains_from_core(snap.get("access_core") or ""),
        "turn_domain": fnestfi_addons.turn_domain_from_core(
            snap.get("access_core") or ""
        ),
        "traefik_version": stored.get("version"),
        "ready": access_ready,
    }
    connection.send_result(
        msg["id"],
        {
            "nestfi": snap,
            "addons": addons,
            "form_defaults": form_defaults,
            "access_ready": access_ready,
            "can_start_traefik": access_ready,
            # Read only, for installers: the switch is the owner's
            # (remote_tunnel/ws.py). None on an own home.
            "finest_remote": finest_remote,
        },
    )


@websocket_api.websocket_command(
    {vol.Required("type"): "finest_app/ensure_nestfi_addons"}
)
@websocket_api.async_response
async def ws_ensure_nestfi_addons(hass, connection, msg):
    if not _require_ha_admin(connection):
        connection.send_error(msg["id"], "forbidden", "Only an administrator can do this.")
        return
    if _refuse_on_own_home(hass, connection, msg):
        return
    from . import nestfi_addons as fnestfi_addons

    result = await fnestfi_addons.ensure_nestfi_addons_stopped(hass)
    connection.send_result(msg["id"], result)


async def async_apply_nestfi_access(
    hass,
    fields: dict,
    *,
    skip_validate: bool = False,
    allow_core_change: bool = False,
) -> dict:
    """Apply nestfi access fields: config store + HA network + Traefik/Coturn.

    Single apply path for the backend-brokered access core, used by both the
    operator-triggered ``finest_app/refetch_nestfi_access`` WS command and the
    automated stats-scheduler path. There is no manual/CLI provisioning path
    anymore; the account service is the sole source of ``fields`` here.
    ``skip_validate`` remains for a caller that has already validated upstream.
    The home receives no DNS credentials: the certificate comes from
    cert_manager.py over HTTPS, and Traefik 1.1.0+ serves it from /ssl.

    A core that differs from the one this home already runs is **refused**
    unless ``allow_core_change`` is set: swapping it renames every hostname,
    invalidates the certificate, and strands every app install that still
    holds the old URL. Only an operator staring at the Access panel may
    confirm that; the automated stats-scheduler path never passes the flag.
    """
    from . import go2rtc_coturn as fwebrtc
    from . import nestfi_access as nestfi
    from . import nestfi_addons as fnestfi_addons
    from .config_flow import (
        CONF_ACCESS_CORE,
        CONF_NESTFI_LOCAL_URL,
        CONF_NESTFI_REMOTE_URL,
        nestfi_options_snapshot,
    )

    if not skip_validate:
        err = fnestfi_addons.validate_access_form(fields)
        if err:
            return {"ok": False, "error": "invalid_settings", "message": err}

    incoming = nestfi.normalize_core(fields["access_core"])
    snap_before = nestfi_options_snapshot(_first_finest_options(hass))
    current_core = str(snap_before.get("access_core") or "")
    if not allow_core_change and nestfi.is_core_replacement(current_core, incoming):
        message = (
            f"The Finest cloud sent a new access code ({incoming!r}), but this home "
            f"uses {current_core!r}. It was not applied, because changing it changes "
            "this home's remote addresses and certificate, and every phone using the "
            "old address would lose access. If this home really was set up again, "
            "confirm the change on the Access tab."
        )
        _LOGGER.error("Finest: %s", message)
        return {
            "ok": False,
            "error": "core_changed",
            "message": message,
            "current_core": current_core,
            "incoming_core": incoming,
            "nestfi": snap_before,
        }

    core = incoming
    remote, local = nestfi.urls_from_core(core)
    _update_options_fields(
        hass,
        {
            CONF_ACCESS_CORE: core,
            CONF_NESTFI_REMOTE_URL: remote,
            CONF_NESTFI_LOCAL_URL: local,
        },
    )

    # Drive HA System → Network (+ mDNS TXT) so discovery stops advertising old hosts.
    # Off (the owner's choice, remote_tunnel): Finest provides no remote
    # access, so Home Assistant's external URL is the owner's and stays as
    # it is; choosing Finest Direct or Finest Remote again sets the e- address.
    from . import remote_tunnel as fremote

    remote_off = fremote.installation_remote_off(hass)
    ha_network = {
        "ok": False,
        "internal_url": local,
        "external_url": remote,
        "error": None,
    }
    try:
        before = (
            str(getattr(hass.config, "internal_url", "") or ""),
            str(getattr(hass.config, "external_url", "") or ""),
        )
        if remote_off:
            ha_network["external_url"] = before[1]
            await hass.config.async_update(internal_url=local)
        else:
            await hass.config.async_update(internal_url=local, external_url=remote)
        ha_network["ok"] = True
        if remote_off and before[0] != str(local or ""):
            from . import ha_changes  # noqa: PLC0415

            # Only the local URL; the record keeps the remote one Finest set
            # and the owner's from before, for Finest Direct or Finest Remote again.
            record = ha_changes.changes(hass).get(ha_changes.CHANGE_CORE_URLS)
            await ha_changes.async_record_change(
                hass,
                ha_changes.CHANGE_CORE_URLS,
                {
                    **(record if isinstance(record, dict) else {}),
                    "internal_url": local,
                    "previous_internal_url": before[0],
                },
            )
            ha_changes.log_entry(
                hass,
                f"Finest set Home Assistant's local URL to {local or '(none)'} (was "
                f"{before[0] or '(none)'}), the installation's own address; its remote URL "
                "stays the owner's while Finest provides no remote access",
            )
        elif not remote_off and before != (str(local or ""), str(remote or "")):
            # Often from the stats timer, with nobody watching: say it where
            # the owner looks, and keep it for Installer tools.
            from . import ha_changes  # noqa: PLC0415
            from .remote_tunnel.manager import is_finest_remote_url

            previous_external = before[1]
            record = ha_changes.changes(hass).get(ha_changes.CHANGE_CORE_URLS)
            if is_finest_remote_url(previous_external) and isinstance(record, dict):
                # Finest's own address before (another core): keep the
                # owner's from before Finest, which Off puts back.
                previous_external = str(record.get("previous_external_url") or "")
            await ha_changes.async_record_change(
                hass,
                ha_changes.CHANGE_CORE_URLS,
                {
                    "internal_url": local,
                    "external_url": remote,
                    "previous_internal_url": before[0],
                    "previous_external_url": previous_external,
                },
            )
            ha_changes.log_entry(
                hass,
                f"Finest set Home Assistant's local URL to {local or '(none)'} and its "
                f"remote URL to {remote or '(none)'} (were {before[0] or '(none)'} and "
                f"{before[1] or '(none)'}), the installation's own addresses",
            )
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception("Finest: could not set the local and remote addresses of Home Assistant")
        ha_network["error"] = str(err)

    traefik_result = {"ok": False, "error": "not_supervised"}
    coturn_result = None

    if fwebrtc.is_supervised_host(hass):
        # Ensure the add-on exists; do not stop a running Traefik on re-apply.
        await fnestfi_addons.ensure_nestfi_addons_installed(
            hass, stop_if_running=False
        )
        traefik_slug = await fnestfi_addons.resolve_proxy_store_slug(hass)
        if not traefik_slug:
            traefik_result = {
                "ok": False,
                "error": "traefik_addon_not_in_store",
                "slug": None,
            }
        else:
            # Preserve turn_domains/turn_upstream* — those are owned by the
            # WebRTC toggle (go2rtc_coturn.apply_webrtc_turn_settings), not
            # by this form. Merge rather than overwrite the whole options body.
            existing = await fnestfi_addons.addon_info(hass, traefik_slug)
            merged = fnestfi_addons.traefik_options_for_addon(fields, existing)
            # A running Traefik keeps the options it started with until it
            # restarts: without this it went on routing only the add-on's
            # default host and answered 404 for this home's names.
            traefik_result = await fnestfi_addons.apply_addon_options(
                hass,
                traefik_slug,
                merged,
                boot="auto",
                watchdog=True,
                restart_if_running=True,
            )
            traefik_result["slug"] = traefik_slug

        # The realm depends on access_core, which only this handler writes —
        # re-apply Coturn options here too so the two save paths can't drift
        # on it. No-op-ish when Coturn is
        # disabled: still re-applies options, but boot/watchdog stay whatever
        # the WebRTC toggle last set (this call always uses apply_addon_options,
        # never start/stop).
        try:
            await fwebrtc.sync_webrtc_fields_from_access(hass)
            webrtc_settings = await fwebrtc.get_from_global(hass)
            turn_domain, has_turn_san = await fwebrtc.resolve_turn_domain_and_cert_status(
                hass
            )
            coturn_slug = await fnestfi_addons.resolve_coturn_store_slug(hass)
            if coturn_slug:
                existing = await fnestfi_addons.addon_info(hass, coturn_slug)
                existing_opts = dict((existing or {}).get("options") or {})
                coturn_opts = fwebrtc.coturn_addon_options(
                    webrtc_settings,
                    turn_domain=turn_domain,
                    has_turn_san=has_turn_san,
                    existing=existing_opts,
                )
                coturn_result = await fnestfi_addons.apply_addon_options(
                    hass,
                    coturn_slug,
                    coturn_opts,
                    boot="auto" if webrtc_settings.get("enabled") else "manual",
                    watchdog=bool(webrtc_settings.get("enabled")),
                    restart_if_running=coturn_opts != existing_opts,
                )
                coturn_result["slug"] = coturn_slug
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Re-apply Coturn options after access change failed: %s", err)

    snap = nestfi_options_snapshot(_first_finest_options(hass))
    addons = await fnestfi_addons.get_nestfi_addons_status(hass)
    stored = await fnestfi_addons.read_traefik_stored_form(hass)
    form_defaults = {
        "domains": fnestfi_addons.domains_from_core(core),
        "turn_domain": fnestfi_addons.turn_domain_from_core(core),
        "traefik_version": stored.get("version"),
        "ready": await fnestfi_addons.nestfi_access_is_ready(hass),
    }
    return {
        "ok": bool(traefik_result.get("ok")) and bool(ha_network.get("ok")),
        "nestfi": snap,
        "traefik": traefik_result,
        "coturn": coturn_result,
        "ha_network": ha_network,
        "addons": addons,
        "form_defaults": form_defaults,
        "domains": fnestfi_addons.domains_from_core(core),
        "remote_url": remote,
        "local_url": local,
    }


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/refetch_nestfi_access",
        vol.Optional("wan_ip"): str,
        vol.Optional("confirm_core_change"): bool,
    }
)
@websocket_api.async_response
async def ws_refetch_nestfi_access(hass, connection, msg):
    """Operator-triggered re-fetch of backend-brokered DNS/ACME credentials.

    The Access tab's re-fetch button — the panel no longer accepts a pasted
    access_core; it asks the account service for the home's current
    (or newly-provisioned) access via the same automated path the stats
    scheduler uses, then applies it through the shared apply function.

    ``confirm_core_change`` is the operator's explicit yes to a backend that
    came back with a *different* core than this home already runs -- see
    ``async_apply_nestfi_access``. Without it that response is reported and
    discarded, never applied.
    """
    if not _require_ha_admin(connection):
        connection.send_error(msg["id"], "forbidden", "Only an administrator can do this.")
        return
    if _refuse_on_own_home(hass, connection, msg):
        return
    from . import nestfi_access as nestfi
    from . import stats_client as fclient
    from . import stats_settings as fstats
    from .config_flow import CONF_NESTFI_WAN_IP

    if "wan_ip" in msg:
        raw = str(msg.get("wan_ip") or "").strip()
        if raw and not nestfi.normalize_public_ipv4(raw):
            connection.send_error(
                msg["id"],
                "invalid_wan_ip",
                "Enter the home's public internet address (an IPv4 address).",
            )
            return
        _update_options_fields(
            hass, {CONF_NESTFI_WAN_IP: nestfi.normalize_public_ipv4(raw)}
        )

    stats_options = await fstats.get_from_global(hass)
    if not fstats.has_home_token(stats_options):
        connection.send_error(
            msg["id"],
            "stats_not_configured",
            "Connect this home to the Finest cloud on the Access tab first, so "
            "the remote access details can be fetched automatically.",
        )
        return
    wan_ip = nestfi.normalize_public_ipv4(
        _first_finest_options(hass).get(nestfi.CONF_WAN_IP)
    )
    fetch_result = await fclient.fetch_nestfi_access(
        hass, stats_options, wan_ip=wan_ip or None
    )
    if not fetch_result.get("ok"):
        connection.send_result(
            msg["id"],
            {
                "ok": False,
                "message": fetch_result.get("message")
                or "Could not get the remote access details from the Finest cloud.",
            },
        )
        return
    # Persist the IP actually used for DNS A records so WebRTC Coturn can
    # mirror it as external_ip (observed public or Access override).
    resolved_wan = nestfi.normalize_public_ipv4(fetch_result.get("wan_ip"))
    if resolved_wan:
        _update_options_fields(hass, {CONF_NESTFI_WAN_IP: resolved_wan})
    fields = {"access_core": fetch_result.get("core")}
    apply_result = await async_apply_nestfi_access(
        hass,
        fields,
        allow_core_change=bool(msg.get("confirm_core_change")),
    )
    result = {
        "ok": bool(apply_result.get("ok")),
        "fetched": {
            "core": fetch_result.get("core"),
            "provisioned_at": fetch_result.get("provisioned_at"),
            "wan_ip": fetch_result.get("wan_ip"),
            "wan_ip_source": fetch_result.get("wan_ip_source"),
        },
        "apply": apply_result,
    }
    # Hoist a refusal so the panel can offer the confirm without digging.
    if apply_result.get("error") == "core_changed":
        result["error"] = "core_changed"
        result["message"] = apply_result.get("message") or ""
        result["current_core"] = apply_result.get("current_core") or ""
        result["incoming_core"] = apply_result.get("incoming_core") or ""
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/start_nestfi_addon",
        vol.Required("addon"): vol.In(["traefik", "coturn"]),
    }
)
@websocket_api.async_response
async def ws_start_nestfi_addon(hass, connection, msg):
    if not _require_ha_admin(connection):
        connection.send_error(msg["id"], "forbidden", "Only an administrator can do this.")
        return
    if _refuse_on_own_home(hass, connection, msg):
        return
    from . import nestfi_addons as fnestfi_addons
    from . import go2rtc_coturn as fwebrtc

    if not fwebrtc.is_supervised_host(hass):
        connection.send_error(msg["id"], "not_supervised", "This needs a Home Assistant installation that supports add-ons.")
        return
    which = str(msg.get("addon") or "").strip().lower()
    if which == "traefik":
        if not await fnestfi_addons.nestfi_access_is_ready(hass):
            connection.send_error(
                msg["id"],
                "access_not_ready",
                "Refresh the remote access details on the Access tab before starting Traefik.",
            )
            return
        slug = await fnestfi_addons.resolve_proxy_store_slug(hass)
        if not slug:
            connection.send_error(
                msg["id"], "traefik_missing", "The Traefik add-on was not found in the add-on store."
            )
            return
        # Write this home's names first: a Traefik fresh from the store holds
        # the add-on's default host and would answer 404 for them.
        synced = await fnestfi_addons.sync_traefik_access_options(
            hass, slug, restart_if_changed=False
        )
        if not synced.get("ok"):
            connection.send_error(
                msg["id"],
                "start_failed",
                synced.get("error") or "The Traefik add-on's addresses could not be saved.",
            )
            return
        result = await fnestfi_addons.start_addon(
            hass, slug, boot="auto", watchdog=True
        )
    else:
        if not await fnestfi_addons.nestfi_access_is_ready(hass):
            connection.send_error(
                msg["id"],
                "access_not_ready",
                "Refresh the remote access details on the Access tab before starting Coturn.",
            )
            return
        slug = await fnestfi_addons.resolve_coturn_store_slug(hass)
        if not slug:
            connection.send_error(
                msg["id"], "coturn_missing", "The Coturn add-on was not found in the add-on store."
            )
            return
        settings = await fwebrtc.get_from_global(hass)
        if not settings.get("enabled"):
            connection.send_error(
                msg["id"],
                "webrtc_disabled",
                "Turn on the video call relay on the WebRTC tab before starting Coturn.",
            )
            return
        result = await fnestfi_addons.start_addon(
            hass,
            slug,
            boot="auto",
            watchdog=True,
        )
    if not result.get("ok"):
        connection.send_error(
            msg["id"], "start_failed", result.get("error") or "The add-on could not be started."
        )
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/save_nestfi_android_certs",
        vol.Optional("android_sha256_certs_text"): str,
        vol.Optional("include_debug_android_certs"): bool,
    }
)
@websocket_api.async_response
async def ws_save_nestfi_android_certs(hass, connection, msg):
    """Save Android WebAuthn signing certs (Gate 2) from the Access panel.

    Apex ``assetlinks.json`` is Gate 1 (OS). This list is Gate 2 (py_webauthn
    ``expected_origins``). Both must include a build's fingerprint for Android
    passkeys to work. Debug builds can use ``include_debug_android_certs``
    instead of pasting the shared debug fingerprint by hand.
    """
    if not _require_ha_admin(connection):
        connection.send_error(msg["id"], "forbidden", "Only an administrator can do this.")
        return
    from .config_flow import (
        CONF_ANDROID_SHA256_CERTS,
        CONF_INCLUDE_DEBUG_ANDROID_CERTS,
        _normalize_sha256_certs,
        nestfi_options_snapshot,
    )

    updates: dict = {}
    if "android_sha256_certs_text" in msg:
        updates[CONF_ANDROID_SHA256_CERTS] = _normalize_sha256_certs(
            msg.get("android_sha256_certs_text")
        )
    if "include_debug_android_certs" in msg:
        updates[CONF_INCLUDE_DEBUG_ANDROID_CERTS] = bool(
            msg.get("include_debug_android_certs")
        )
    if updates:
        _update_options_fields(hass, updates)
    snap = nestfi_options_snapshot(_first_finest_options(hass))
    connection.send_result(msg["id"], {"ok": True, "nestfi": snap})
