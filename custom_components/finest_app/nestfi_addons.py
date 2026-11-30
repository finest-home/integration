"""Ensure the Traefik (+ Coturn) add-ons and apply nestfi provision options.

Traefik serves the certificate the integration issues (cert_manager.py), so
there is exactly one proxy add-on to install/configure/status-check.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from homeassistant.core import HomeAssistant

from . import go2rtc_coturn as fsup
from . import nestfi_access as nestfi

_LOGGER = logging.getLogger(__name__)

TRAEFIK_SLUG_SUFFIX = "traefik"
COTURN_SLUG_SUFFIX = "coturn"

# Re-export form builders for callers/tests.
DEFAULT_LE_EMAIL = nestfi.DEFAULT_LE_EMAIL
domains_from_core = nestfi.domains_from_core
proxy_domains_from_core = nestfi.proxy_domains_from_core
turn_domain_from_core = nestfi.turn_domain_from_core
traefik_options_from_form = nestfi.traefik_options_from_form
validate_access_form = nestfi.validate_access_form


def traefik_options_for_addon(
    fields: dict[str, Any], info: dict[str, Any] | None
) -> dict[str, Any]:
    """The Traefik add-on's full options after applying ``fields``: what it
    already holds (turn_domains and friends are owned elsewhere) with the
    access fields on top."""
    existing = dict((info or {}).get("options") or {})
    return {**existing, **traefik_options_from_form(fields)}


async def sync_traefik_access_options(
    hass: HomeAssistant,
    slug: str | None = None,
    *,
    restart_if_changed: bool = True,
) -> dict[str, Any]:
    """Write this home's e-/i-/t- names into the Traefik add-on's options.

    Supervisor hands an add-on its options only when the container starts, and
    a fresh install from the store holds the add-on's defaults
    (``domains: [home.example.com]``). A Traefik started on those answers 404
    for every Finest name while serving the right certificate (it is chosen by
    SNI, not by the router), which is how the HQ home looked on 2026-11-29
    after it moved to the finest-home/addons store. So the names are written
    before a start, and a running Traefik is restarted when they change.

    Keeps the add-on's own ``hsts`` and everything the WebRTC toggle owns.
    """
    result: dict[str, Any] = {
        "ok": False,
        "slug": slug,
        "changed": False,
        "restarted": False,
        "error": None,
    }
    try:
        core = _configured_access_core(hass)
        if not core:
            result["error"] = "access_not_ready"
            return result
        slug = slug or await resolve_proxy_store_slug(hass)
        result["slug"] = slug
        if not slug:
            result["error"] = "traefik_addon_not_in_store"
            return result
        data = await _addon_info(hass, slug)
        if not fsup._addon_is_installed(data):
            result["error"] = "not_installed"
            return result
        current = dict((data or {}).get("options") or {})
        wanted = traefik_options_for_addon(
            {"access_core": core, "hsts": current.get("hsts")}, data
        )
        if wanted != current:
            # options only: boot and watchdog stay as they are.
            await fsup._supervisor_request(
                hass, "POST", f"/addons/{slug}/options", json_body={"options": wanted}
            )
            result["changed"] = True
            state = str((data or {}).get("state") or "").lower()
            if restart_if_changed and state == "started":
                await fsup._supervisor_request(hass, "POST", f"/addons/{slug}/restart")
                result["restarted"] = True
        result["ok"] = True
        return result
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception(
            "Finest: could not give the Traefik add-on this home's addresses: %s", err
        )
        result["error"] = str(err)
        return result




async def read_traefik_stored_form(hass: HomeAssistant) -> dict[str, Any]:
    """What the Access panel shows about the Traefik add-on."""
    out: dict[str, Any] = {"version": None}
    try:
        slug = await resolve_proxy_store_slug(hass)
        if not slug:
            return out
        data = await _addon_info(hass, slug)
        if isinstance(data, dict):
            out["version"] = str(data.get("version") or "") or None
        return out
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("read_traefik_stored_form failed: %s", err)
        return out


def _configured_access_core(hass: HomeAssistant) -> str:
    """Return normalized access_core from the Finest config entry options."""
    from .ws_auth import _first_finest_options

    return nestfi.normalize_core(
        _first_finest_options(hass).get(nestfi.CONF_ACCESS_CORE)
    )


async def nestfi_access_is_ready(hass: HomeAssistant) -> bool:
    """True once the home has its access_core: Traefik serves the certificate
    the integration keeps in /ssl (cert_manager.py), so nothing else is
    needed before it may start."""
    return bool(_configured_access_core(hass))


async def ensure_finest_addons_repository(hass: HomeAssistant) -> bool:
    """Register github.com/finest-home/addons once. True only if this call added it.

    Thin wrapper: go2rtc_coturn.ensure_store_repository is the single
    registration path for the store, so Traefik and Coturn cannot each
    add the repository under a differently-formed URL. See that function for
    why a plain POST here duplicated the repository.
    """
    return await fsup.ensure_store_repository(hass)


async def _resolve_store_slug(hass: HomeAssistant, suffix: str) -> str | None:
    """Resolve an addon slug by suffix from the Finest add-on store repository.

    Delegates so Traefik and Coturn share one set of rules. It matters
    that they do: when two registrations of the store coexist, picking the
    not-installed copy of an add-on that is already running would reinstall it.
    See go2rtc_coturn._resolve_store_addon_slug.
    """
    return await fsup._resolve_store_addon_slug(hass, suffix)


async def resolve_proxy_store_slug(hass: HomeAssistant) -> str | None:
    """Resolve the Traefik addon slug from the Finest add-on store repository."""
    return await _resolve_store_slug(hass, TRAEFIK_SLUG_SUFFIX)


async def resolve_coturn_store_slug(hass: HomeAssistant) -> str | None:
    """Resolve the Coturn addon slug from the Finest add-on store repository."""
    return await _resolve_store_slug(hass, COTURN_SLUG_SUFFIX)


async def _addon_info(hass: HomeAssistant, slug: str) -> dict[str, Any] | None:
    try:
        info = await fsup._supervisor_request(hass, "GET", f"/addons/{slug}/info")
        data = info.get("data") if isinstance(info, dict) else None
        return data if isinstance(data, dict) else None
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Addon info %s failed: %s", slug, err)
        return None


# Public alias for callers outside this module (e.g. ws_nestfi.py merging
# existing Traefik options before a partial update).
addon_info = _addon_info


async def _wait_until_installed(
    hass: HomeAssistant, slug: str, *, attempts: int = 10, delay: float = 3.0
) -> dict[str, Any] | None:
    """Poll until Supervisor reports the add-on installed.

    The install request should already have completed by the time we get here.
    This covers the other direction -- a Supervisor build that answers the POST
    before the add-on is queryable -- so that boot/watchdog are not written
    against an add-on that does not exist yet.
    """
    data = await _addon_info(hass, slug)
    for _ in range(attempts):
        if fsup._addon_is_installed(data):
            return data
        await asyncio.sleep(delay)
        data = await _addon_info(hass, slug)
    return data


async def ensure_addon_installed(
    hass: HomeAssistant,
    slug: str,
    *,
    from_store: bool = True,
    boot: str = "manual",
    watchdog: bool = False,
    stop_if_running: bool = False,
    rewrite_boot: bool = True,
) -> dict[str, Any]:
    """Install addon if needed; optionally set boot/watchdog; optionally stop if running."""
    result: dict[str, Any] = {
        "ok": False,
        "slug": slug,
        "installed_now": False,
        "stopped_now": False,
        "state": None,
        "boot": boot,
        "watchdog": watchdog,
        "error": None,
    }
    try:
        data = await _addon_info(hass, slug)
        already = fsup._addon_is_installed(data)
        if not already:
            path = (
                f"/store/addons/{slug}/install"
                if from_store
                else f"/addons/{slug}/install"
            )
            # Supervisor holds this request open until the add-on is built, and
            # an add-on with no prebuilt image is compiled on the appliance. At
            # the default budget that request times out while Supervisor -- which
            # shields the install task -- carries on and finishes it. The add-on
            # then exists, but every line below here was skipped, which is how an
            # add-on ends up installed with none of the boot/watchdog it asked
            # for. Give the build room instead.
            await fsup._supervisor_request(
                hass, "POST", path, timeout=fsup.SUPERVISOR_INSTALL_TIMEOUT
            )
            result["installed_now"] = True
            data = await _wait_until_installed(hass, slug) or data
            # Fresh install always applies boot/watchdog defaults.
            rewrite_boot = True

        if rewrite_boot:
            # boot/watchdog only -- deliberately not `options`. Supervisor
            # validates the whole body before applying any of it, so echoing
            # options back means one unsatisfied option schema silently discards
            # the boot and watchdog write too. We never wanted to rewrite them:
            # omitting the key leaves the stored options untouched.
            await fsup._supervisor_request(
                hass,
                "POST",
                f"/addons/{slug}/options",
                json_body={"boot": boot, "watchdog": watchdog},
            )
            data = await _addon_info(hass, slug) or data

        state = str((data or {}).get("state") or "").lower()
        result["state"] = state or None
        result["boot"] = str((data or {}).get("boot") or "") or boot
        result["watchdog"] = (
            (data or {}).get("watchdog") if data is not None else watchdog
        )
        if stop_if_running and state == "started":
            await fsup._supervisor_request(hass, "POST", f"/addons/{slug}/stop")
            result["stopped_now"] = True
            data = await _addon_info(hass, slug) or data
            result["state"] = str((data or {}).get("state") or "").lower() or None
        result["ok"] = True
        return result
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception("Finest: could not install the %s add-on: %s", slug, err)
        result["error"] = str(err)
        return result


async def set_addon_boot_watchdog(
    hass: HomeAssistant,
    slug: str,
    *,
    boot: str,
    watchdog: bool,
) -> dict[str, Any]:
    """Update boot/watchdog without rewriting options body unnecessarily."""
    result: dict[str, Any] = {
        "ok": False,
        "slug": slug,
        "boot": boot,
        "watchdog": watchdog,
        "error": None,
    }
    try:
        data = await _addon_info(hass, slug)
        if not fsup._addon_is_installed(data):
            result["error"] = "not_installed"
            return result
        options = {}
        if isinstance(data, dict) and isinstance(data.get("options"), dict):
            options = dict(data["options"])
        await fsup._supervisor_request(
            hass,
            "POST",
            f"/addons/{slug}/options",
            json_body={
                "options": options,
                "boot": boot,
                "watchdog": watchdog,
            },
        )
        result["ok"] = True
        return result
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception(
            "Finest: could not change the start settings of the %s add-on: %s",
            slug,
            err,
        )
        result["error"] = str(err)
        return result


async def start_addon(
    hass: HomeAssistant,
    slug: str,
    *,
    boot: str | None = None,
    watchdog: bool | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {"ok": False, "slug": slug, "error": None, "state": None}
    try:
        data = await _addon_info(hass, slug)
        if not fsup._addon_is_installed(data):
            result["error"] = "not_installed"
            return result
        if boot is not None or watchdog is not None:
            options = {}
            if isinstance(data, dict) and isinstance(data.get("options"), dict):
                options = dict(data["options"])
            await fsup._supervisor_request(
                hass,
                "POST",
                f"/addons/{slug}/options",
                json_body={
                    "options": options,
                    "boot": boot if boot is not None else (data or {}).get("boot") or "manual",
                    "watchdog": (
                        watchdog
                        if watchdog is not None
                        else bool((data or {}).get("watchdog"))
                    ),
                },
            )
            data = await _addon_info(hass, slug) or data
        state = str((data or {}).get("state") or "").lower()
        if state == "started":
            await fsup._supervisor_request(hass, "POST", f"/addons/{slug}/restart")
        else:
            await fsup._supervisor_request(hass, "POST", f"/addons/{slug}/start")
        data = await _addon_info(hass, slug)
        result["state"] = str((data or {}).get("state") or "").lower() or None
        result["boot"] = str((data or {}).get("boot") or "") or None
        result["watchdog"] = (data or {}).get("watchdog")
        result["ok"] = True
        return result
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception("Finest: could not start the %s add-on: %s", slug, err)
        result["error"] = str(err)
        return result


async def _addon_status_row(hass: HomeAssistant, slug: str | None) -> dict[str, Any]:
    row: dict[str, Any] = {
        "slug": slug,
        "installed": False,
        "running": False,
        "state": None,
        "boot": None,
        "watchdog": None,
        "error": None,
    }
    if not slug:
        row["error"] = "slug_unresolved"
        return row
    try:
        data = await _addon_info(hass, slug)
        if not fsup._addon_is_installed(data):
            return row
        state = str((data or {}).get("state") or "").lower()
        row["installed"] = True
        row["state"] = state or None
        row["running"] = state == "started"
        row["boot"] = str((data or {}).get("boot") or "") or None
        row["watchdog"] = (data or {}).get("watchdog")
    except Exception as err:  # noqa: BLE001
        row["error"] = str(err)
    return row


async def ensure_nestfi_addons_installed(
    hass: HomeAssistant, *, stop_if_running: bool = False
) -> dict[str, Any]:
    """Install the Traefik add-on with boot=manual.

    Never promotes Traefik to boot=auto — that only happens after
    ``async_apply_nestfi_access`` writes backend-brokered ACME credentials
    (or an explicit Start once access is ready). Coturn's install/boot/start
    is owned by go2rtc_coturn.apply_webrtc_turn_settings.
    """
    out: dict[str, Any] = {
        "ok": False,
        "supervised": fsup.is_supervised_host(hass),
        "traefik": None,
        "error": None,
    }
    if not out["supervised"]:
        out["error"] = "not_supervised"
        return out
    try:
        try:
            await ensure_finest_addons_repository(hass)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Add the Finest add-on repository: %s", err)

        traefik_slug = await resolve_proxy_store_slug(hass)
        if not traefik_slug:
            out["traefik"] = {
                "ok": False,
                "slug": None,
                "error": "traefik_addon_not_in_store",
            }
        else:
            # Fresh install / ensure-stopped: always boot=manual.
            # Present path (stop_if_running=False): leave an already-auto
            # provisioned Traefik alone (rewrite_boot=False); claw-back of a
            # premature auto happens in ensure_nestfi_addons_present.
            out["traefik"] = await ensure_addon_installed(
                hass,
                traefik_slug,
                from_store=True,
                boot="manual",
                watchdog=False,
                stop_if_running=stop_if_running,
                rewrite_boot=stop_if_running,
            )

        tfk = out["traefik"] or {}
        out["ok"] = bool(tfk.get("ok"))
        if not out["ok"] and not out["error"]:
            out["error"] = f"traefik: {tfk.get('error') or 'failed'}"
        return out
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception("Finest: could not install the remote access add-ons: %s", err)
        out["error"] = str(err)
        return out


async def ensure_nestfi_addons_present(hass: HomeAssistant) -> dict[str, Any]:
    """Install Traefik if missing; demote boot=auto when access is not ready.

    Does not stop a running Traefik. If backend credentials have not landed
    yet, forces boot=manual/watchdog=off so HA restarts cannot start an
    unconfigured proxy.
    """
    out = await ensure_nestfi_addons_installed(hass, stop_if_running=False)
    if not out.get("supervised"):
        return out
    if await nestfi_access_is_ready(hass):
        # A Traefik installed from the store, or one an older release wrote
        # options to without a restart, gets this home's names now.
        if (out.get("traefik") or {}).get("ok"):
            out["traefik"]["access_options"] = await sync_traefik_access_options(
                hass, (out.get("traefik") or {}).get("slug")
            )
        return out
    slug = (out.get("traefik") or {}).get("slug") or await resolve_proxy_store_slug(hass)
    if not slug:
        return out
    data = await _addon_info(hass, slug)
    if not fsup._addon_is_installed(data):
        return out
    demote = await set_addon_boot_watchdog(
        hass, slug, boot="manual", watchdog=False
    )
    if demote.get("ok") and isinstance(out.get("traefik"), dict):
        out["traefik"]["boot"] = "manual"
        out["traefik"]["watchdog"] = False
    return out


async def ensure_nestfi_addons_stopped(hass: HomeAssistant) -> dict[str, Any]:
    """Install Traefik with boot=manual; stop if running (explicit panel action)."""
    return await ensure_nestfi_addons_installed(hass, stop_if_running=True)


async def get_nestfi_addons_status(hass: HomeAssistant) -> dict[str, Any]:
    supervised = fsup.is_supervised_host(hass)
    status: dict[str, Any] = {
        "supervised": supervised,
        "repository_url": fsup.STORE_REPOSITORY_URL,
        "traefik": {
            "slug": None,
            "installed": False,
            "running": False,
            "state": None,
            "boot": None,
            "watchdog": None,
            "error": None if supervised else "not_supervised",
        },
        "coturn": {
            "slug": None,
            "installed": False,
            "running": False,
            "state": None,
            "boot": None,
            "watchdog": None,
            "error": None if supervised else "not_supervised",
        },
    }
    if not supervised:
        return status
    traefik_slug = await resolve_proxy_store_slug(hass)
    status["traefik"] = await _addon_status_row(hass, traefik_slug)
    if traefik_slug:
        status["traefik"]["slug"] = traefik_slug
    coturn_slug = await resolve_coturn_store_slug(hass)
    status["coturn"] = await _addon_status_row(hass, coturn_slug)
    if coturn_slug:
        status["coturn"]["slug"] = coturn_slug
    return status


async def apply_addon_options(
    hass: HomeAssistant,
    slug: str,
    options: dict[str, Any],
    *,
    boot: str = "manual",
    watchdog: bool = False,
    restart_if_running: bool = False,
) -> dict[str, Any]:
    """Write options and boot/watchdog. Does not start a stopped add-on.

    Supervisor gives an add-on new options only when it starts, so with
    ``restart_if_running`` a running one is restarted to take them."""
    result: dict[str, Any] = {
        "ok": False,
        "slug": slug,
        "boot": boot,
        "watchdog": watchdog,
        "restarted": False,
        "error": None,
    }
    try:
        await fsup._supervisor_request(
            hass,
            "POST",
            f"/addons/{slug}/options",
            json_body={
                "options": options,
                "boot": boot,
                "watchdog": watchdog,
            },
        )
        if restart_if_running:
            data = await _addon_info(hass, slug)
            if str((data or {}).get("state") or "").lower() == "started":
                await fsup._supervisor_request(hass, "POST", f"/addons/{slug}/restart")
                result["restarted"] = True
        result["ok"] = True
        return result
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception(
            "Finest: could not save the settings of the %s add-on: %s", slug, err
        )
        result["error"] = str(err)
        return result
