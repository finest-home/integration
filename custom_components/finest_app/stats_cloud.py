"""Stats reporting schedulers and stats-settings websocket commands."""

from __future__ import annotations

import asyncio
import logging
import sys
from datetime import timedelta

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval

from . import config_storage as fcfg
from . import stats_client as fclient
from . import stats_settings as fstats
from . import install_mode as finstall
from . import integration_updates as fupdates

_LOGGER = logging.getLogger(__name__)
DOMAIN = "finest_app"


def _finest_init_module():
    """Return the finest_app package module (``__init__.py``)."""
    return sys.modules[__package__]


async def _load_merged(hass):
    return await fcfg.load_merged(hass, DOMAIN)


async def _load_stats_from_global(hass) -> dict:
    return await fstats.get_from_global(hass)


def _home_label_from_data(data: dict, options: dict) -> str:
    label = str(options.get("home_label") or "").strip()
    if label:
        return label
    global_entry = fcfg.get_global_entry(data)
    return str(global_entry.get("home_label") or "").strip()


async def async_configure_stats_scheduler(hass, track_interval_fn=async_track_time_interval) -> None:
    prev = hass.data.get(DOMAIN, {}).pop("stats_report_unsub", None)
    if callable(prev):
        prev()

    fclient.arm_availability_settle_tracking(hass)

    options = await _load_stats_from_global(hass)
    norm = fstats.normalize_stats_options(options)
    # The tick runs whenever the home has a token: remote access
    # provisioning rides on it for appliances whether or not statistics are
    # shared. What each tick sends is decided in _run_stats_report.
    if not fstats.has_home_token(norm):
        return

    interval = timedelta(minutes=norm[fstats.CONF_STATS_REPORT_INTERVAL_MIN])

    @callback
    def _tick(_now):
        hass.async_create_task(_run_stats_report(hass))

    hass.data.setdefault(DOMAIN, {})["stats_report_unsub"] = track_interval_fn(
        hass, _tick, interval
    )
    hass.async_create_task(async_run_stats_report_now(hass))


async def _maybe_provision_nestfi_access(hass: HomeAssistant) -> None:
    """Auto-provision nestfi DNS/ACME access via the account service when unconfigured.

    Best-effort
    and idempotent — runs from the existing stats scheduler tick rather than
    a parallel one; a failure here (backend down, home not yet provisioned)
    just gets retried on the next tick.

    The "already configured, nothing to do" check must read the **config entry
    options** -- that is where ``ws_nestfi.async_apply_nestfi_access`` writes
    ``access_core``/``nestfi_*_url``. This used to read the ``__global__``
    Finest config store instead, which nothing ever writes those keys to,
    so the check never fired: every provisioned home re-fetched and
    re-applied on every single tick.
    """
    from . import nestfi_access as nestfi
    from .ws_auth import _first_finest_options

    if nestfi.read_nestfi(nestfi.entry_options(hass)).get("configured"):
        return
    stats_options = await _load_stats_from_global(hass)

    wan_ip = nestfi.normalize_public_ipv4(
        _first_finest_options(hass).get(nestfi.CONF_WAN_IP)
    )
    result = await fclient.fetch_nestfi_access(
        hass, stats_options, wan_ip=wan_ip or None
    )
    if not result.get("ok"):
        _LOGGER.debug(
            "Finest stats: nestfi access not yet available: %s",
            result.get("message"),
        )
        return
    from .config_flow import CONF_NESTFI_WAN_IP
    from .ws_auth import _update_options_fields

    resolved_wan = nestfi.normalize_public_ipv4(result.get("wan_ip"))
    if resolved_wan:
        _update_options_fields(hass, {CONF_NESTFI_WAN_IP: resolved_wan})
    fields = {"access_core": result.get("core")}
    from . import ws_nestfi as fws_nestfi

    try:
        apply_result = await fws_nestfi.async_apply_nestfi_access(hass, fields)
        if not apply_result.get("ok"):
            _LOGGER.warning(
                "Finest: could not finish setting up remote access automatically: %s",
                apply_result.get("message") or apply_result.get("error") or "unknown reason",
            )
            _LOGGER.debug(
                "Finest stats: automated nestfi provisioning did not complete: %s",
                apply_result,
            )
    except Exception:
        _LOGGER.exception("Finest: could not set up remote access automatically")


async def _maybe_renew_certificate(hass: HomeAssistant, options: dict) -> None:
    """Run the integration's cert manager for the e-/i-/t- certificate; its
    DNS-01 challenge goes to backend-api over HTTPS (``acme.path`` in the
    access answer, else cert_manager.DEFAULT_ACME_PATH).

    The path is learned once per Home Assistant run: a configured home skips
    ``_maybe_provision_nestfi_access``'s fetch, so ask the access endpoint
    here, which answers a provisioned home from the database.

    Runs as its own task, never inline in the tick: an issuance waits on DNS
    propagation for minutes, and heartbeats held up that long would mark the
    home offline. The lock keeps two ticks from issuing at once."""
    store = hass.data.setdefault(DOMAIN, {})
    lock = store.setdefault("cert_manager_lock", asyncio.Lock())
    if lock.locked():
        return
    async with lock:
        try:
            await _renew_certificate(hass, store, options)
        except Exception:
            _LOGGER.exception("Finest: certificate check failed")


async def _renew_certificate(hass: HomeAssistant, store: dict, options: dict) -> None:
    from . import cert_manager

    norm = fstats.normalize_stats_options(options)
    if not fstats.has_home_token(norm):
        return
    acme_path = store.get("nestfi_acme_path")
    if acme_path is None:
        from . import nestfi_access as nestfi
        from .ws_auth import _first_finest_options

        # Same public WAN IP override as provisioning: a home that reaches the
        # backend over a private path (DR/LAN, a site tunnel) is otherwise
        # refused with invalid_wan_ip, and the cert manager never ran.
        wan_ip = nestfi.normalize_public_ipv4(
            _first_finest_options(hass).get(nestfi.CONF_WAN_IP)
        )
        result = await fclient.fetch_nestfi_access(hass, options, wan_ip=wan_ip or None)
        acme = (
            result.get("acme")
            if result.get("ok") and isinstance(result.get("acme"), dict)
            else {}
        )
        # Every backend since 2026.11.0 serves the endpoint; an access answer
        # that failed for another reason must not stop renewal.
        acme_path = str(acme.get("path") or "") or cert_manager.DEFAULT_ACME_PATH
        if result.get("ok"):
            store["nestfi_acme_path"] = acme_path
    summary = await cert_manager.async_maybe_renew(
        hass,
        acme_path=acme_path,
        backend_url=norm[fstats.CONF_STATS_BACKEND_URL],
        home_token=norm[fstats.CONF_STATS_HOME_TOKEN],
    )
    _LOGGER.debug("Finest: certificate check: %s", summary)


def _refuse_updates_on_own_home(hass, connection, msg) -> bool:
    """Updates from Finest are part of an installation. A home the owner set
    up updates the integration itself (the Finest add-on, HACS or by hand), and the release service refuses
    it anyway, so say that instead of showing a failed download."""
    if finstall.is_appliance(hass):
        return False
    connection.send_error(
        msg["id"],
        "installation_only",
        "On a home you set up yourself, Finest is updated through the Finest add-on or the Marketplace.",
    )
    return True


async def _run_stats_report(hass: HomeAssistant, options: dict | None = None) -> dict[str, bool]:
    """One tick. Sends only what the install type and consent allow
    (stats_settings.telemetry_plan); returns which posts succeeded, with
    posts that were not allowed reported as False."""
    options = options if isinstance(options, dict) else await _load_stats_from_global(hass)
    norm = fstats.normalize_stats_options(options)
    results = {"heartbeat": False, "inventory": False, "diagnostics": False}
    if not fstats.has_home_token(norm):
        return results
    own_home = not finstall.is_appliance(hass)
    plan = fstats.telemetry_plan(norm, own_home=own_home)
    try:
        data = await _load_merged(hass)
        label = _home_label_from_data(data, options)
        if not own_home:
            # Hosted DNS and certificates are part of an installation; an
            # own home brings its own remote access (finest-cloud.md).
            await _maybe_provision_nestfi_access(hass)
        if plan["heartbeat"]:
            results["heartbeat"] = await fclient.post_heartbeat(
                hass, options, home_label=label
            )
        if plan["inventory"]:
            results["inventory"] = await fclient.post_inventory(
                hass, options, data, home_label=label
            )
        if plan["diagnostics"]:
            results["diagnostics"] = await fclient.post_diagnostics(hass, options, data)
        if any(plan.values()) and not all(results[k] for k, on in plan.items() if on):
            _LOGGER.debug("Finest stats report partial failure: %s", results)
    except Exception:
        _LOGGER.debug("Finest stats report failed", exc_info=True)
    if not own_home:
        # After the posts and outside their try: nothing about the
        # certificate may hold up or abort a heartbeat.
        try:
            hass.async_create_task(_maybe_renew_certificate(hass, options))
        except Exception:
            _LOGGER.debug("Finest: could not schedule the certificate check", exc_info=True)
    return results


async def async_run_stats_report_now(hass: HomeAssistant) -> None:
    """Send heartbeat, inventory, and diagnostics immediately."""
    await _run_stats_report(hass)


def _merge_test_stats_options(
    options: dict,
    *,
    url_override: str | None = None,
    token_override: str | None = None,
) -> dict:
    """Saved settings with the panel's unsaved URL and token on top.

    SEC-9: this used to force ``stats_enabled`` on and run a full report, so
    pressing "Test connection" sent usernames, device ids and Wi-Fi names
    before anyone had opted in. It now changes only where to connect; the
    test itself is a single heartbeat marked ``test`` (stats_client.test_connection).
    """
    merged = dict(options or {})
    token = str(token_override or "").strip()
    if url_override is not None:
        merged[fstats.CONF_STATS_BACKEND_URL] = url_override
        saved_url = fstats.effective_stats_backend_url(
            (options or {}).get(fstats.CONF_STATS_BACKEND_URL)
        )
        if fstats.effective_stats_backend_url(url_override) != saved_url and not token:
            # SEC-18: the saved token is only ever sent to the saved address.
            # Testing another address needs a token typed for it; otherwise
            # "Test" would hand the home's token to any server a co-owner
            # names, while the panel shows them only its first characters.
            merged[fstats.CONF_STATS_HOME_TOKEN] = ""
    if token:
        merged[fstats.CONF_STATS_HOME_TOKEN] = token
    return merged


def _backend_url_allowed_for(connection, url: str | None) -> bool:
    """SEC-18: owners choose finest.rs addresses; Home Assistant admins any https host."""
    user = getattr(connection, "user", None)
    return fstats.backend_url_allowed(
        url, any_https_host=bool(getattr(user, "is_admin", False))
    )


async def _stats_settings_public_view(hass: HomeAssistant) -> dict:
    norm = fstats.normalize_stats_options(await _load_stats_from_global(hass))
    token = norm[fstats.CONF_STATS_HOME_TOKEN]
    return {
        "stats_enabled": norm[fstats.CONF_STATS_ENABLED],
        "stats_backend_url": norm[fstats.CONF_STATS_BACKEND_URL],
        "stats_home_token_set": bool(token),
        "stats_home_token_prefix": token[:8] if token else "",
        "stats_report_interval_min": norm[fstats.CONF_STATS_REPORT_INTERVAL_MIN],
        "stats_configured": fstats.stats_configured(norm),
        "install_type": finstall.mode(hass),
        fstats.CONF_TELEMETRY_BASIC: norm[fstats.CONF_TELEMETRY_BASIC],
        fstats.CONF_TELEMETRY_DIAGNOSTICS: norm[fstats.CONF_TELEMETRY_DIAGNOSTICS],
    }


async def _authorize_qr_manager(hass, connection, msg, username: str):
    return await _finest_init_module()._authorize_qr_manager(
        hass, connection, msg, username
    )


async def _caller_runs_the_home(hass, connection) -> bool:
    """A Home Assistant administrator, or the owner (not a co-owner).

    For the two settings that decide what code this home runs and which
    account it belongs to (SEC-66). A co-owner manages people and devices;
    replacing the home's connection code moved the home to another account
    (push stops, the install type can change) and installing an older release
    brought back what later releases fixed.
    """
    user = getattr(connection, "user", None)
    if user is None:
        return False
    if getattr(user, "is_admin", False) or getattr(user, "is_owner", False):
        return True
    init = _finest_init_module()
    try:
        data = await init._load_config_store(hass)
        return bool(await init._session_is_main_owner(hass, data, user))
    except Exception:  # noqa: BLE001 - cannot tell: not allowed
        _LOGGER.exception("Finest: could not check who is changing the home's settings")
        return False


_OWNER_ONLY = "Only the owner or a Home Assistant administrator can do this."


async def _save_stats_to_global(hass: HomeAssistant, data: dict) -> None:
    await fstats.set_on_global(hass, data)
    try:
        from . import home_identity as fhomeid  # noqa: PLC0415

        await fhomeid.async_cache_token(hass)
    except Exception:  # noqa: BLE001 - the relay client falls back to the store
        _LOGGER.debug("Finest stats: token cache refresh failed", exc_info=True)
    from . import cloud_services as fcloud  # noqa: PLC0415

    hass.async_create_task(fcloud.async_refresh(hass))


def register_websocket_commands(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_get_stats_settings)
    websocket_api.async_register_command(hass, ws_save_stats_settings)
    websocket_api.async_register_command(hass, ws_test_stats_connection)
    websocket_api.async_register_command(hass, ws_list_integration_releases)
    websocket_api.async_register_command(hass, ws_get_integration_rollback_status)
    websocket_api.async_register_command(hass, ws_install_integration_release)
    websocket_api.async_register_command(hass, ws_restore_integration_rollback)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/get_stats_settings",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_get_stats_settings(hass, connection, msg):
    try:
        username = msg["username"]
        _, code, err = await _authorize_qr_manager(hass, connection, msg, username)
        if code:
            connection.send_error(msg["id"], code, err or code)
            return
        connection.send_result(msg["id"], await _stats_settings_public_view(hass))
    except asyncio.CancelledError:
        raise
    except Exception:
        _LOGGER.exception("Finest: could not load the Finest cloud settings")
        connection.send_error(
            msg["id"],
            "stats_settings_error",
            "Could not load the Finest cloud settings. Try again.",
        )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/save_stats_settings",
        vol.Required("username"): str,
        vol.Optional(fstats.CONF_STATS_ENABLED): bool,
        vol.Optional(fstats.CONF_STATS_BACKEND_URL): str,
        vol.Optional(fstats.CONF_STATS_HOME_TOKEN): str,
        vol.Optional(fstats.CONF_STATS_REPORT_INTERVAL_MIN): vol.All(
            vol.Coerce(int), vol.Range(min=5, max=1440)
        ),
        vol.Optional(fstats.CONF_TELEMETRY_BASIC): bool,
        vol.Optional(fstats.CONF_TELEMETRY_DIAGNOSTICS): bool,
    }
)
@websocket_api.async_response
async def ws_save_stats_settings(hass, connection, msg):
    try:
        username = msg["username"]
        _, code, err = await _authorize_qr_manager(hass, connection, msg, username)
        if code:
            connection.send_error(msg["id"], code, err or code)
            return

        current = fstats.normalize_stats_options(await _load_stats_from_global(hass))
        raw_updates = {
            fstats.CONF_STATS_ENABLED: msg.get(fstats.CONF_STATS_ENABLED),
            fstats.CONF_STATS_BACKEND_URL: msg.get(fstats.CONF_STATS_BACKEND_URL),
            fstats.CONF_STATS_HOME_TOKEN: msg.get(fstats.CONF_STATS_HOME_TOKEN),
            fstats.CONF_STATS_REPORT_INTERVAL_MIN: msg.get(
                fstats.CONF_STATS_REPORT_INTERVAL_MIN
            ),
            fstats.CONF_TELEMETRY_BASIC: msg.get(fstats.CONF_TELEMETRY_BASIC),
            fstats.CONF_TELEMETRY_DIAGNOSTICS: msg.get(fstats.CONF_TELEMETRY_DIAGNOSTICS),
        }
        merged = {**current}
        for key, value in raw_updates.items():
            if value is None:
                continue
            if key == fstats.CONF_STATS_HOME_TOKEN:
                token = str(value or "").strip()
                if token:
                    merged[key] = token
                continue
            if key in (
                fstats.CONF_STATS_ENABLED,
                fstats.CONF_TELEMETRY_BASIC,
                fstats.CONF_TELEMETRY_DIAGNOSTICS,
            ):
                merged[key] = bool(value)
                continue
            if key == fstats.CONF_STATS_BACKEND_URL:
                candidate = str(value or "").strip().rstrip("/")
                if not _backend_url_allowed_for(connection, candidate):
                    connection.send_error(
                        msg["id"],
                        "invalid_backend_url",
                        "The Finest cloud address must be an https:// address on finest.rs.",
                    )
                    return
                merged[key] = candidate
                continue
            merged[key] = value
        if not finstall.is_appliance(hass):
            # Own homes share only what the two consent switches allow;
            # the installation-wide reporting switch is not theirs to turn on.
            merged[fstats.CONF_STATS_ENABLED] = current[fstats.CONF_STATS_ENABLED]
        new_token = (
            merged[fstats.CONF_STATS_HOME_TOKEN] != current[fstats.CONF_STATS_HOME_TOKEN]
        )
        if (
            new_token
            and current[fstats.CONF_STATS_HOME_TOKEN]
            and not await _caller_runs_the_home(hass, connection)
        ):
            # Connecting a home that has no code yet stays any manager's.
            connection.send_error(msg["id"], "forbidden", _OWNER_ONLY)
            return

        normalized = fstats.normalize_stats_options(merged)
        await _save_stats_to_global(
            hass,
            {
                fstats.CONF_STATS_ENABLED: normalized[fstats.CONF_STATS_ENABLED],
                fstats.CONF_STATS_BACKEND_URL: normalized[fstats.CONF_STATS_BACKEND_URL],
                fstats.CONF_STATS_HOME_TOKEN: normalized[fstats.CONF_STATS_HOME_TOKEN],
                fstats.CONF_STATS_REPORT_INTERVAL_MIN: normalized[
                    fstats.CONF_STATS_REPORT_INTERVAL_MIN
                ],
                fstats.CONF_TELEMETRY_BASIC: normalized[fstats.CONF_TELEMETRY_BASIC],
                fstats.CONF_TELEMETRY_DIAGNOSTICS: normalized[
                    fstats.CONF_TELEMETRY_DIAGNOSTICS
                ],
            },
        )
        if new_token:
            # An installer's connection code names the home Finest created for
            # this installation. Register again so the install type comes from
            # that home, not from the own home this box registered as
            # before the code was entered.
            from . import home_identity as fhomeid  # noqa: PLC0415

            await fhomeid.async_forget_registration(hass)
            await fhomeid.async_ensure_registered(hass)
            await fhomeid.async_cache_token(hass)
        await async_configure_stats_scheduler(hass)
        connection.send_result(msg["id"], await _stats_settings_public_view(hass))
    except asyncio.CancelledError:
        raise
    except Exception:
        _LOGGER.exception("Finest: could not save the Finest cloud settings")
        connection.send_error(
            msg["id"],
            "stats_settings_error",
            "Could not save the Finest cloud settings. Try again.",
        )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/test_stats_connection",
        vol.Required("username"): str,
        vol.Optional(fstats.CONF_STATS_BACKEND_URL): str,
        vol.Optional(fstats.CONF_STATS_HOME_TOKEN): str,
    }
)
@websocket_api.async_response
async def ws_test_stats_connection(hass, connection, msg):
    try:
        username = msg["username"]
        _, code, err = await _authorize_qr_manager(hass, connection, msg, username)
        if code:
            connection.send_error(msg["id"], code, err or code)
            return
        options = await _load_stats_from_global(hass)
        url_override = msg.get(fstats.CONF_STATS_BACKEND_URL)
        if url_override is not None and not _backend_url_allowed_for(
            connection, str(url_override or "").strip().rstrip("/")
        ):
            connection.send_error(
                msg["id"],
                "invalid_backend_url",
                "The Finest cloud address must be an https:// address on finest.rs.",
            )
            return
        test_options = _merge_test_stats_options(
            options,
            url_override=url_override,
            token_override=msg.get(fstats.CONF_STATS_HOME_TOKEN),
        )
        norm = fstats.normalize_stats_options(test_options)
        if not norm[fstats.CONF_STATS_HOME_TOKEN]:
            connection.send_result(
                msg["id"],
                {
                    "ok": False,
                    "message": "Enter this home's Finest cloud token.",
                    "backend_url": norm[fstats.CONF_STATS_BACKEND_URL],
                },
            )
            return
        if not fstats.has_home_token(norm):
            connection.send_result(
                msg["id"],
                {
                    "ok": False,
                    "message": "Enter the Finest cloud address and token.",
                    "backend_url": norm[fstats.CONF_STATS_BACKEND_URL],
                },
            )
            return
        # One heartbeat marked as a test; no inventory, no diagnostics, and
        # the saved settings are not touched (SEC-9).
        result = await fclient.test_connection(hass, test_options)
        connection.send_result(msg["id"], result)
    except asyncio.CancelledError:
        raise
    except Exception:
        _LOGGER.exception("Finest: could not test the connection to the Finest cloud")
        connection.send_error(
            msg["id"],
            "stats_connection_test_error",
            "Could not test the connection to the Finest cloud. Try again.",
        )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/list_integration_releases",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_list_integration_releases(hass, connection, msg):
    try:
        username = msg["username"]
        _, code, err = await _authorize_qr_manager(hass, connection, msg, username)
        if code:
            connection.send_error(msg["id"], code, err or code)
            return
        if _refuse_updates_on_own_home(hass, connection, msg):
            return
        result = await fupdates.async_list_releases(hass)
        if result.get("error"):
            connection.send_error(
                msg["id"],
                str(result.get("error")),
                str(result.get("message") or result.get("error")),
            )
            return
        connection.send_result(msg["id"], result)
    except asyncio.CancelledError:
        raise
    except Exception:
        _LOGGER.exception("Finest: could not load the list of Finest versions")
        connection.send_error(
            msg["id"],
            "integration_releases_error",
            "Could not load the list of Finest versions. Try again.",
        )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/get_integration_rollback_status",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_get_integration_rollback_status(hass, connection, msg):
    try:
        username = msg["username"]
        _, code, err = await _authorize_qr_manager(hass, connection, msg, username)
        if code:
            connection.send_error(msg["id"], code, err or code)
            return
        if _refuse_updates_on_own_home(hass, connection, msg):
            return
        connection.send_result(msg["id"], await fupdates.async_get_rollback_status(hass))
    except asyncio.CancelledError:
        raise
    except Exception:
        _LOGGER.exception("Finest: could not check for an earlier Finest version")
        connection.send_error(
            msg["id"],
            "integration_rollback_error",
            "Could not check for an earlier Finest version. Try again.",
        )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/install_integration_release",
        vol.Required("username"): str,
        vol.Required("version"): str,
    }
)
@websocket_api.async_response
async def ws_install_integration_release(hass, connection, msg):
    try:
        username = msg["username"]
        _, code, err = await _authorize_qr_manager(hass, connection, msg, username)
        if code:
            connection.send_error(msg["id"], code, err or code)
            return
        if _refuse_updates_on_own_home(hass, connection, msg):
            return
        version = str(msg.get("version") or "").strip()
        if fupdates.release_version_key(version) is None:
            connection.send_error(msg["id"], "invalid_version", "Choose a version.")
            return
        installed = await hass.async_add_executor_job(
            fupdates._live_manifest_version, hass
        )
        if (
            version != installed
            and fupdates.release_is_older(version, installed)
            and not await _caller_runs_the_home(hass, connection)
        ):
            connection.send_error(msg["id"], "forbidden", _OWNER_ONLY)
            return
        result = await fupdates.async_install_release(hass, version)
        if result.get("error"):
            connection.send_error(
                msg["id"],
                str(result.get("error")),
                str(result.get("message") or result.get("error")),
            )
            return
        connection.send_result(msg["id"], result)
    except asyncio.CancelledError:
        raise
    except Exception:
        _LOGGER.exception("Finest: could not install the Finest update")
        connection.send_error(
            msg["id"],
            "integration_install_error",
            "Could not install the Finest update. Try again.",
        )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/restore_integration_rollback",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_restore_integration_rollback(hass, connection, msg):
    try:
        username = msg["username"]
        _, code, err = await _authorize_qr_manager(hass, connection, msg, username)
        if code:
            connection.send_error(msg["id"], code, err or code)
            return
        if _refuse_updates_on_own_home(hass, connection, msg):
            return
        if not await _caller_runs_the_home(hass, connection):
            # The earlier version is, by definition, an older release (SEC-66).
            connection.send_error(msg["id"], "forbidden", _OWNER_ONLY)
            return
        result = await fupdates.async_restore_rollback(hass)
        if result.get("error"):
            connection.send_error(
                msg["id"],
                str(result.get("error")),
                str(result.get("message") or result.get("error")),
            )
            return
        connection.send_result(msg["id"], result)
    except asyncio.CancelledError:
        raise
    except Exception:
        _LOGGER.exception("Finest: could not go back to the earlier Finest version")
        connection.send_error(
            msg["id"],
            "integration_restore_error",
            "Could not go back to the earlier Finest version. Try again.",
        )
