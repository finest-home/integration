"""Manage the HA WebRTC ICE package and Coturn add-on sync."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util.file import write_utf8_file_atomic
from homeassistant.util.yaml import dump, load_yaml

from . import config_storage as fcfg
from . import nestfi_access as nestfi

_LOGGER = logging.getLogger(__name__)

_DOMAIN = "finest_app"
CONF_WEBRTC_TURN_SETTINGS = "webrtc_turn_settings"

HA_WEBRTC_PACKAGE_PATH = "packages/finest_webrtc.yaml"
DEFAULT_WEBRTC_LISTEN = ":18555"
DEFAULT_MIN_PORT = 48000
DEFAULT_MAX_PORT = 49000
# Supervisor store source: the public Finest add-on store (Traefik, Coturn and
# the Finest add-on). Public, so Supervisor clones it with no credentials.
STORE_REPOSITORY_URL = "https://github.com/finest-home/addons"
STORE_REPO_MARKER = "finest-home/addons"
COTURN_SLUG_SUFFIX = "coturn"

PACKAGES_INCLUDE_MARKER = "!include_dir_named packages"
#: Every line Finest adds to configuration.yaml ends with this, so a removal
#: takes out exactly what Finest added and nothing an owner wrote.
FINEST_LINE_MARKER = "# added by Finest"
PACKAGES_LINE = f"  packages: !include_dir_named packages  {FINEST_LINE_MARKER}\n"
HOMEASSISTANT_LINE = f"homeassistant:  {FINEST_LINE_MARKER}\n"

_YAML_LOAD_EMPTY = object()


DEFAULT_TURN_TLS_PORT = 5349
DEFAULT_TURN_TLS_ALT_PORT = 443


def default_webrtc_turn_settings() -> dict[str, Any]:
    return {
        # Opt-in: with no install base to protect,
        # a relay is not something every home needs. A stored blob with no
        # `enabled` key (pre-toggle upgrades) normalizes to False here, which
        # is what keeps Coturn installed-but-stopped until someone flips it.
        "enabled": False,
        "listening_ip": "",
        "external_ip": "",
        "turn_username": "turnuser",
        "turn_password": "",
        "turn_realm": "turn.local",
        "min_port": DEFAULT_MIN_PORT,
        "max_port": DEFAULT_MAX_PORT,
        "webrtc_listen": DEFAULT_WEBRTC_LISTEN,
        "turn_tls_port": DEFAULT_TURN_TLS_PORT,
        "turn_tls_alt_port": DEFAULT_TURN_TLS_ALT_PORT,
    }


def normalize_webrtc_turn_settings(raw: dict | None) -> dict[str, Any]:
    base = default_webrtc_turn_settings()
    if not isinstance(raw, dict):
        return base
    base["enabled"] = bool(raw.get("enabled", base["enabled"]))
    for key in (
        "listening_ip",
        "external_ip",
        "turn_username",
        "turn_password",
        "turn_realm",
        "webrtc_listen",
    ):
        base[key] = str(raw.get(key, base[key]) or "").strip()
    if not base["webrtc_listen"]:
        base["webrtc_listen"] = DEFAULT_WEBRTC_LISTEN
    try:
        base["min_port"] = int(raw.get("min_port", base["min_port"]))
    except (TypeError, ValueError):
        base["min_port"] = DEFAULT_MIN_PORT
    try:
        base["max_port"] = int(raw.get("max_port", base["max_port"]))
    except (TypeError, ValueError):
        base["max_port"] = DEFAULT_MAX_PORT
    base["min_port"] = max(1024, min(65535, base["min_port"]))
    base["max_port"] = max(1024, min(65535, base["max_port"]))
    if base["max_port"] < base["min_port"]:
        base["max_port"] = base["min_port"]
    try:
        base["turn_tls_port"] = int(raw.get("turn_tls_port", base["turn_tls_port"]))
    except (TypeError, ValueError):
        base["turn_tls_port"] = DEFAULT_TURN_TLS_PORT
    try:
        base["turn_tls_alt_port"] = int(
            raw.get("turn_tls_alt_port", base["turn_tls_alt_port"])
        )
    except (TypeError, ValueError):
        base["turn_tls_alt_port"] = DEFAULT_TURN_TLS_ALT_PORT
    # turn_domain is deliberately NOT part of this schema — it's derived from
    # access_core at use time (resolve_turn_domain_and_cert_status), so the
    # two save paths (this form and apply_nestfi_access) can't drift on it.
    return base


def validate_webrtc_turn_settings(settings: dict[str, Any]) -> str | None:
    """Return an error message when required fields for Save are missing.

    When `enabled` is False the whole point is to allow saving a mostly-empty
    settings blob (coturn is off; nothing downstream needs these fields).
    """
    s = normalize_webrtc_turn_settings(settings)
    if not s["enabled"]:
        return None
    if not s["listening_ip"]:
        return "LAN / listening IP is required"
    if not s["external_ip"]:
        return "WAN / external IP is required"
    if not s["turn_username"]:
        return "TURN username is required"
    if not s["turn_password"]:
        return "TURN password is required"
    if not s["turn_realm"]:
        return "TURN realm is required"
    return None


async def get_from_global(hass: HomeAssistant) -> dict[str, Any]:
    store = fcfg.get_store(hass, _DOMAIN, fcfg.STORAGE_KEY_CONFIG)
    raw = await store.async_load()
    global_entry = fcfg.get_global_entry(raw if isinstance(raw, dict) else {})
    raw_settings = global_entry.get(CONF_WEBRTC_TURN_SETTINGS)
    return normalize_webrtc_turn_settings(
        raw_settings if isinstance(raw_settings, dict) else {}
    )


async def set_on_global(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, Any]:
    normalized = normalize_webrtc_turn_settings(data)
    store = fcfg.get_store(hass, _DOMAIN, fcfg.STORAGE_KEY_CONFIG)
    raw = await store.async_load()
    if not isinstance(raw, dict):
        raw = {}
    global_entry = fcfg.get_global_entry(raw)
    global_entry[CONF_WEBRTC_TURN_SETTINGS] = normalized
    await fcfg.save_global_only(hass, _DOMAIN, global_entry)
    return normalized


def derive_webrtc_fields_from_access(
    settings: dict[str, Any],
    *,
    access_ready: bool,
    access_core: str = "",
    wan_ip: str = "",
) -> tuple[dict[str, Any], dict[str, Any], bool]:
    """Compute Access-derived Coturn WAN IP + realm; optionally mutate settings.

    Returns ``(settings, derived, changed)``. ``settings`` is updated in place
    when Access is ready and derived values differ from the stored ones.
    """
    core = nestfi.normalize_core(access_core)
    turn_realm = nestfi.turn_domain_from_core(core)
    external_ip = nestfi.normalize_public_ipv4(wan_ip)
    changed = False
    if access_ready and turn_realm and settings.get("turn_realm") != turn_realm:
        settings["turn_realm"] = turn_realm
        changed = True
    if access_ready and external_ip and settings.get("external_ip") != external_ip:
        settings["external_ip"] = external_ip
        changed = True
    derived = {
        "external_ip": external_ip,
        "turn_realm": turn_realm,
        "access_ready": access_ready,
        "synced": changed,
    }
    return settings, derived, changed


async def sync_webrtc_fields_from_access(hass: HomeAssistant) -> dict[str, Any]:
    """Align Coturn WAN IP + realm with nestfi Access when provisioned.

    - ``turn_realm`` ← ``t-{access_core}.ui.nestfi.rs``
    - ``external_ip`` ← Public WAN IPv4 stored on Access (observed or override)

    LAN listening IP stays operator-set (home LAN address). Returns the
    (possibly updated) settings plus a ``derived`` block for the panel.
    """
    from . import nestfi_addons as fnestfi_addons
    from .ws_auth import _first_finest_options

    opts = _first_finest_options(hass)
    access_ready = await fnestfi_addons.nestfi_access_is_ready(hass)
    settings = await get_from_global(hass)
    settings, derived, changed = derive_webrtc_fields_from_access(
        settings,
        access_ready=access_ready,
        access_core=str(opts.get(nestfi.CONF_ACCESS_CORE) or ""),
        wan_ip=str(opts.get(nestfi.CONF_WAN_IP) or ""),
    )
    if changed:
        settings = await set_on_global(hass, settings)
        derived = {**derived, "synced": True}
    return {
        "settings": settings,
        "derived": derived,
    }


def turn_ice_urls(
    settings: dict[str, Any], *, host: str, turn_domain: str = "", has_turn_san: bool = False
) -> list[str]:
    """Ordered ICE URL list — cheapest transport first.

    1. turn udp 3478   2. turn tcp 3478   3. turns tcp 5349   4. turns tcp 443

    (3) and (4) only appear when both a turn_domain is known AND the current
    certificate already covers it (has_turn_san) — otherwise TLS would fail
    immediately on a cert that doesn't have the SAN yet.
    """
    s = normalize_webrtc_turn_settings(settings)
    urls = [
        f"turn:{host}:3478?transport=udp",
        f"turn:{host}:3478?transport=tcp",
    ]
    if turn_domain and has_turn_san:
        urls.append(f"turns:{turn_domain}:{s['turn_tls_port']}?transport=tcp")
        urls.append(f"turns:{turn_domain}:{s['turn_tls_alt_port']}?transport=tcp")
    return urls


def _yaml_quoted_str(value: str) -> str:
    """JSON double-quoted string (matches go2rtc-style quoted scalars)."""
    return json.dumps(str(value), ensure_ascii=False)


def build_ha_webrtc_package(
    settings: dict[str, Any], *, turn_domain: str = "", has_turn_san: bool = False
) -> dict[str, Any]:
    """Build ICE config for the top-level ``web_rtc`` domain.

    Must NOT be nested under ``homeassistant:`` in a package file — HA's package
    merger skips the ``homeassistant`` key entirely (except customize), so a
    ``homeassistant.webrtc`` package never reaches Core.

    Empty ice_servers (disabled, or no turn_username configured) is written
    deliberately rather than omitting the file:
    the file itself stays a recognized backup default
    (``backup_storage._read_yaml_files_sync``), only its contents change.
    """
    s = normalize_webrtc_turn_settings(settings)
    if not s["enabled"]:
        return {"web_rtc": {"ice_servers": []}}
    wan = s["external_ip"]
    user = s["turn_username"]
    password = s["turn_password"]
    urls = turn_ice_urls(s, host=wan, turn_domain=turn_domain, has_turn_san=has_turn_san)
    return {
        "web_rtc": {
            "ice_servers": [
                {"url": url, "username": user, "credential": password} for url in urls
            ]
        }
    }


def dump_ha_webrtc_package(data: dict[str, Any]) -> str:
    """Serialize packages/finest_webrtc.yaml (top-level web_rtc domain).

    Target::

        web_rtc:
          ice_servers:
            - url: turn:<WAN>:3478?transport=udp
              username: "turnuser"
              credential: "<password>"
            - url: turn:<WAN>:3478?transport=tcp
              username: "turnuser"
              credential: "<password>"
    """
    servers = (
        data.get("web_rtc", {}).get("ice_servers")
        if isinstance(data, dict)
        else None
    )
    # Backward-compat: accept / rewrite old homeassistant.webrtc package shape.
    if not isinstance(servers, list) and isinstance(data, dict):
        servers = (
            data.get("homeassistant", {})
            .get("webrtc", {})
            .get("ice_servers")
        )
    if not isinstance(servers, list):
        return dump(data)

    if not servers:
        return "web_rtc:\n  ice_servers: []\n"

    lines = [
        "web_rtc:",
        "  ice_servers:",
    ]
    for server in servers:
        if not isinstance(server, dict):
            continue
        url = str(server.get("url") or "")
        username = str(server.get("username") or "")
        credential = str(server.get("credential") or "")
        lines.append(f"    - url: {url}")
        lines.append(f"      username: {_yaml_quoted_str(username)}")
        lines.append(f"      credential: {_yaml_quoted_str(credential)}")
    return "\n".join(lines) + "\n"

def build_port_forward_checklist(settings: dict[str, Any]) -> list[str]:
    s = normalize_webrtc_turn_settings(settings)
    if not s["enabled"]:
        return []
    return [
        f"UDP 3478 to {s['listening_ip']} (TURN/STUN)",
        f"TCP 3478 to {s['listening_ip']} (TURN over TCP)",
        f"TCP {s['turn_tls_port']} to {s['listening_ip']} (TURNS)",
        (
            f"UDP {s['min_port']}–{s['max_port']} to {s['listening_ip']} "
            "(TURN relay media)"
        ),
        (
            "Do not WAN-forward go2rtc WebRTC listen "
            f"({s['webrtc_listen']} / LAN candidate only)"
        ),
        (
            f"443 needs no new forward. The Traefik add-on already owns it and "
            f"SNI-passthroughs TURNS to {s['listening_ip']}:{s['turn_tls_port']}"
        ),
    ]


def coturn_addon_options(
    settings: dict[str, Any],
    *,
    turn_domain: str = "",
    has_turn_san: bool = False,
    existing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Options pushed to the Coturn add-on.

    `use_tls` is gated on has_turn_san (not just `enabled`/turn_domain) so
    Coturn never tries to serve TLS with a cert that doesn't cover
    turn_domain yet. The realm doesn't need
    to match the cert for RFC 8489 long-term credentials to work, but setting
    it to turn_domain is self-documenting in logs/captures once it exists.
    """
    s = normalize_webrtc_turn_settings(settings)
    use_tls = bool(s["enabled"] and turn_domain and has_turn_san)
    log_level = "info"
    if isinstance(existing, dict):
        prev = str(existing.get("log_level") or "").strip().lower()
        if prev in ("info", "verbose", "debug"):
            log_level = prev
    return {
        "username": s["turn_username"],
        "password": s["turn_password"],
        "realm": turn_domain or s["turn_realm"],
        "listening_ip": s["listening_ip"],
        "external_ip": s["external_ip"],
        "min_port": s["min_port"],
        "max_port": s["max_port"],
        "use_tls": use_tls,
        "tls_listening_port": s["turn_tls_port"],
        "turn_domain": turn_domain,
        "cert_file": "fullchain.pem",
        "key_file": "privkey.pem",
        "log_level": log_level,
    }


def configuration_has_packages_include(raw: str) -> bool:
    return PACKAGES_INCLUDE_MARKER in (raw or "")


def ensure_packages_include_in_configuration_yaml(raw: str) -> tuple[str, bool, str | None]:
    """
    Ensure homeassistant.packages include_dir_named packages.

    Returns (new_text, changed, error_or_none). Every line added ends with
    :data:`FINEST_LINE_MARKER`. Only called once the owner said "Add it for
    me" (camera_relay.async_save); :func:`packages_include_proposal` shows
    them exactly these lines first.
    """
    text = raw if isinstance(raw, str) else ""
    if configuration_has_packages_include(text):
        return text, False, None

    if not text.strip():
        new = HOMEASSISTANT_LINE + PACKAGES_LINE
        return new, True, None

    # Find a homeassistant: mapping key at column 0.
    ha_match = re.search(r"(?m)^homeassistant:\s*(?:#.*)?$", text)
    if not ha_match:
        # Prepend a minimal homeassistant block.
        prefix = HOMEASSISTANT_LINE + PACKAGES_LINE + "\n"
        return prefix + text, True, None

    insert_at = ha_match.end()
    # Skip trailing newline of the matched line so we insert on the next line.
    if insert_at < len(text) and text[insert_at] == "\n":
        insert_at += 1
    elif insert_at >= len(text):
        text += "\n"
        insert_at = len(text)
    new = text[:insert_at] + PACKAGES_LINE + text[insert_at:]
    return new, True, None


def packages_include_proposal(raw: str) -> list[str]:
    """The exact lines :func:`ensure_packages_include_in_configuration_yaml`
    would add (without newlines), for the panel to show before asking."""
    text = raw if isinstance(raw, str) else ""
    if configuration_has_packages_include(text):
        return []
    if text.strip() and re.search(r"(?m)^homeassistant:\s*(?:#.*)?$", text):
        return [PACKAGES_LINE.rstrip("\n")]
    return [HOMEASSISTANT_LINE.rstrip("\n"), PACKAGES_LINE.rstrip("\n")]


def finest_marked_lines(raw: str) -> list[str]:
    return [
        line
        for line in (raw or "").splitlines()
        if line.rstrip().endswith(FINEST_LINE_MARKER)
    ]


def remove_finest_lines(raw: str) -> tuple[str, list[str]]:
    """Take out the lines Finest added to configuration.yaml.

    The packages line goes. A ``homeassistant:`` line Finest added goes only
    when nothing is left under it, so an owner's own settings added there
    later keep their parent. Returns (new_text, removed_lines).
    """
    lines = (raw or "").splitlines(keepends=True)
    removed: list[str] = []
    kept: list[str] = []
    for line in lines:
        if line.rstrip().endswith(FINEST_LINE_MARKER) and PACKAGES_INCLUDE_MARKER in line:
            removed.append(line.rstrip("\n"))
            continue
        kept.append(line)
    out: list[str] = []
    for index, line in enumerate(kept):
        if line.rstrip().endswith(FINEST_LINE_MARKER) and line.startswith("homeassistant:"):
            following = next(
                (
                    nxt
                    for nxt in kept[index + 1 :]
                    if nxt.strip() and not nxt.lstrip().startswith("#")
                ),
                "",
            )
            if not following[:1].isspace():
                removed.append(line.rstrip("\n"))
                # The blank line Finest put after a prepended block.
                if index + 1 < len(kept) and not kept[index + 1].strip():
                    kept[index + 1] = ""
                continue
        out.append(line)
    return "".join(out), removed


def _load_yaml_file_sync(path: str) -> Any:
    if not os.path.isfile(path):
        return _YAML_LOAD_EMPTY
    try:
        return load_yaml(path)
    except Exception as err:  # noqa: BLE001 — surface as empty/corrupt
        _LOGGER.warning("Finest: could not read %s: %s", path, err)
        return _YAML_LOAD_EMPTY


def _read_text_sync(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except FileNotFoundError:
        return ""


def _write_text_sync(path: str, contents: str) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    write_utf8_file_atomic(path, contents)


async def build_ha_webrtc_package_data(
    hass: HomeAssistant,
    settings: dict[str, Any],
    *,
    turn_domain: str = "",
    has_turn_san: bool = False,
) -> dict[str, Any]:
    """What packages/finest_webrtc.yaml should say: the owner's own relay in
    ``own`` mode (camera_relay.py), else the installation relay's entries."""
    from . import camera_relay as frelay  # noqa: PLC0415

    own = await frelay.async_package_servers(hass)
    if own is not None:
        return {"web_rtc": {"ice_servers": own}}
    return build_ha_webrtc_package(settings, turn_domain=turn_domain, has_turn_san=has_turn_san)


async def _async_write_package_data(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, Any]:
    path = hass.config.path(HA_WEBRTC_PACKAGE_PATH)
    contents = dump_ha_webrtc_package(data)

    def _job() -> dict[str, Any]:
        previous = _read_text_sync(path)
        changed = previous != contents
        if changed:
            _write_text_sync(path, contents)
        return {"path": path, "changed": changed}

    return await hass.async_add_executor_job(_job)


async def async_packages_include_status(hass: HomeAssistant) -> dict[str, Any]:
    """Whether configuration.yaml loads ``packages/``, whether Finest added
    that line, and the lines Finest would add."""
    path = hass.config.path("configuration.yaml")

    def _job() -> dict[str, Any]:
        raw = _read_text_sync(path)
        marked = [line for line in finest_marked_lines(raw) if PACKAGES_INCLUDE_MARKER in line]
        return {
            "present": configuration_has_packages_include(raw),
            "added_by_finest": bool(marked),
            "proposed_lines": packages_include_proposal(raw),
            "path": path,
        }

    return await hass.async_add_executor_job(_job)


async def ensure_configuration_packages_hook(
    hass: HomeAssistant, *, allow_write: bool = False
) -> dict[str, Any]:
    """Make configuration.yaml load packages/ -- only with ``allow_write``,
    which is the owner's "Add it for me". Without it nothing is written and a
    missing line comes back as ``missing`` with the lines to add."""
    path = hass.config.path("configuration.yaml")

    def _job() -> dict[str, Any]:
        raw = _read_text_sync(path)
        if configuration_has_packages_include(raw):
            return {"ok": True, "changed": False, "path": path, "already_present": True}
        if not allow_write:
            return {
                "ok": True,
                "changed": False,
                "path": path,
                "missing": True,
                "proposed_lines": packages_include_proposal(raw),
            }
        new_text, changed, err = ensure_packages_include_in_configuration_yaml(raw)
        if err:
            return {"ok": False, "changed": False, "error": err, "path": path}
        if changed:
            _write_text_sync(path, new_text)
        return {
            "ok": True,
            "changed": changed,
            "path": path,
            "already_present": False,
            "added_lines": packages_include_proposal(raw) if changed else [],
        }

    return await hass.async_add_executor_job(_job)


async def async_remove_finest_files(hass: HomeAssistant) -> dict[str, Any]:
    """On removal: delete packages/finest_webrtc.yaml and the configuration.yaml
    lines Finest marked as its own. A packages line without the marker (an
    owner's, or one written before Finest marked its lines) stays."""
    package = hass.config.path(HA_WEBRTC_PACKAGE_PATH)
    config = hass.config.path("configuration.yaml")

    def _job() -> dict[str, Any]:
        out: dict[str, Any] = {"package_removed": False, "removed_lines": [], "kept_include": False}
        try:
            os.remove(package)
            out["package_removed"] = True
        except FileNotFoundError:
            pass
        raw = _read_text_sync(config)
        if raw:
            new_text, removed = remove_finest_lines(raw)
            if removed:
                _write_text_sync(config, new_text)
                out["removed_lines"] = removed
            out["kept_include"] = configuration_has_packages_include(new_text)
        return out

    return await hass.async_add_executor_job(_job)


def is_supervised_host(hass: HomeAssistant) -> bool:
    try:
        from homeassistant.helpers.hassio import is_hassio

        return bool(is_hassio(hass))
    except Exception:  # noqa: BLE001
        return bool(os.environ.get("SUPERVISOR_TOKEN"))


# Supervisor blocks the install request until the add-on is built. Add-ons
# without a prebuilt `image:` are compiled on the appliance, which can take
# minutes on appliance-class hardware, well past the default budget.
SUPERVISOR_TIMEOUT = 120
SUPERVISOR_INSTALL_TIMEOUT = 1800


async def _supervisor_request(
    hass: HomeAssistant,
    method: str,
    path: str,
    *,
    json_body: dict | None = None,
    timeout: int = SUPERVISOR_TIMEOUT,
) -> dict[str, Any]:
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        raise RuntimeError("This Home Assistant installation does not support add-ons.")
    session = async_get_clientsession(hass)
    url = f"http://supervisor{path}"
    headers = {"Authorization": f"Bearer {token}"}
    async with session.request(
        method, url, headers=headers, json=json_body, timeout=timeout
    ) as resp:
        payload = await resp.json(content_type=None)
        if resp.status >= 400:
            message = ""
            if isinstance(payload, dict):
                message = str(payload.get("message") or payload.get("error") or "")
            _LOGGER.debug("Supervisor %s %s failed (%s)", method, path, resp.status)
            raise RuntimeError(
                message or "Home Assistant could not complete the add-on request."
            )
        if not isinstance(payload, dict):
            return {"data": payload}
        return payload


def _repository_source_matches_finest(source: str) -> bool:
    return STORE_REPO_MARKER in str(source or "").lower()


def _addon_is_installed(info_data: dict[str, Any] | None) -> bool:
    if not isinstance(info_data, dict):
        return False
    if "installed" in info_data:
        return bool(info_data.get("installed"))
    version = info_data.get("version")
    if version in (None, "", "none", "null"):
        state = str(info_data.get("state") or "").lower()
        return bool(state) and state not in ("unknown", "none", "not_installed")
    return True


async def _finest_store_repositories(hass: HomeAssistant) -> list[dict[str, str]]:
    """Registered Finest add-on store repositories as ``{"slug", "source"}`` rows.

    ``source`` is the URL Supervisor was handed, reported back verbatim
    (api/store.py ``_generate_repository_information``); the ``url`` field
    reads back from repository.yaml.
    """
    rows_out: list[dict[str, str]] = []
    try:
        repos = await _supervisor_request(hass, "GET", "/store/repositories")
        data = repos.get("data") if isinstance(repos, dict) else None
        rows = data if isinstance(data, list) else []
        if isinstance(data, dict):
            rows = data.get("repositories") or data.get("data") or []
        if not isinstance(rows, list):
            # Some Supervisor builds return /store with nested repositories.
            store = await _supervisor_request(hass, "GET", "/store")
            store_data = store.get("data") if isinstance(store, dict) else None
            if isinstance(store_data, dict):
                rows = store_data.get("repositories") or []
        for item in rows:
            if not isinstance(item, dict):
                continue
            source = str(item.get("source") or "").strip()
            blob = source or str(
                item.get("url") or item.get("repository") or ""
            ).strip()
            if not _repository_source_matches_finest(blob):
                continue
            slug = str(item.get("slug") or "").strip()
            if slug:
                rows_out.append({"slug": slug, "source": source})
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("List store repositories failed: %s", err)
    return rows_out


async def _preferred_repository_slugs(
    hass: HomeAssistant,
) -> tuple[set[str], str | None]:
    """(every Finest store repo slug, the one registered with our exact URL).

    Supervisor refuses to remove a repository that installed add-ons belong
    to, so a home can carry more than one registration of the store (one
    added by hand under another URL form, say). The one with our URL wins.
    """
    rows = await _finest_store_repositories(hass)
    slugs = {row["slug"] for row in rows}
    preferred = next(
        (row["slug"] for row in rows if row["source"] == STORE_REPOSITORY_URL), None
    )
    return slugs, preferred


async def _resolve_store_addon_slug(
    hass: HomeAssistant, suffix: str
) -> str | None:
    """Resolve one add-on slug by suffix, across our store repositories.

    Supervisor namespaces an add-on as ``<repo_slug>_<addon_slug>``, so when two
    registrations of the store coexist the same add-on appears twice under
    different slugs -- and the copy from the newer repository reads as *not
    installed*. Returning that copy would make ensure_addon_installed install a
    second Traefik or a second Coturn: Coturn is host_network with fixed ports
    and Traefik is the ingress proxy, so either is an outage, not a duplicate.

    Hence the order: anything already installed wins, no matter which
    repository it came from. Only when nothing is installed does the
    registration with our exact URL win. The last resort preserves
    single-registration behaviour unchanged.
    """
    repo_slugs, preferred_repo = await _preferred_repository_slugs(hass)
    if not repo_slugs:
        return None
    try:
        store = await _supervisor_request(hass, "GET", "/store")
        data = store.get("data") if isinstance(store, dict) else None
        addons = data.get("addons") if isinstance(data, dict) else None
        if not isinstance(addons, list):
            return None

        candidates: list[tuple[str, str, bool]] = []
        for item in addons:
            if not isinstance(item, dict):
                continue
            slug = str(item.get("slug") or "").strip()
            if not slug or slug.startswith("local_"):
                continue
            repo = str(item.get("repository") or "").strip()
            if repo not in repo_slugs:
                continue
            if not (
                slug == suffix
                or slug.endswith(f"_{suffix}")
                or slug.endswith(f"-{suffix}")
            ):
                continue
            candidates.append((slug, repo, bool(item.get("installed"))))

        for slug, _repo, installed in candidates:
            if installed:
                return slug
        if preferred_repo:
            for slug, repo, _installed in candidates:
                if repo == preferred_repo:
                    return slug
        return candidates[0][0] if candidates else None
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Resolve %s store slug failed: %s", suffix, err)
    return None


async def resolve_finest_coturn_store_slug(hass: HomeAssistant) -> str | None:
    """Resolve Coturn only from the Finest GitHub add-on store repository."""
    return await _resolve_store_addon_slug(hass, COTURN_SLUG_SUFFIX)


async def get_coturn_addon_status(hass: HomeAssistant) -> dict[str, Any]:
    supervised = is_supervised_host(hass)
    status: dict[str, Any] = {
        "supervised": supervised,
        "installed": False,
        "running": False,
        "slug": None,
        "state": None,
        "repository_url": STORE_REPOSITORY_URL,
        "error": None,
    }
    if not supervised:
        status["error"] = "Host is not Home Assistant OS / Supervised"
        return status
    try:
        slug = await resolve_finest_coturn_store_slug(hass)
        status["slug"] = slug
        if not slug:
            return status
        info = await _supervisor_request(hass, "GET", f"/addons/{slug}/info")
        data = info.get("data") if isinstance(info, dict) else None
        if not _addon_is_installed(data if isinstance(data, dict) else None):
            return status
        if isinstance(data, dict):
            state = str(data.get("state") or "").lower()
            status["installed"] = True
            status["state"] = state or None
            status["running"] = state == "started"
            options = data.get("options")
            if isinstance(options, dict):
                status["options"] = {
                    k: options.get(k)
                    for k in (
                        "username",
                        "realm",
                        "listening_ip",
                        "external_ip",
                        "min_port",
                        "max_port",
                    )
                }
    except Exception as err:  # noqa: BLE001
        status["error"] = str(err)
    return status


async def ensure_store_repository(hass: HomeAssistant) -> bool:
    """Register github.com/finest-home/addons once; True only if this call added it.

    The one registration path for the store, so Traefik and Coturn cannot each
    add it under a differently formed URL: Supervisor keys a repository by
    ``sha1(url.lower())[:8]``, so another form is another repository and every
    add-on would appear twice. Any registration of the store already there is
    left alone. Supervisor clones inside the POST and raises if that fails.
    """
    if await _finest_store_repositories(hass):
        return False
    await _supervisor_request(
        hass,
        "POST",
        "/store/repositories",
        json_body={"repository": STORE_REPOSITORY_URL},
    )
    try:
        await _supervisor_request(hass, "POST", "/store/reload")
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Supervisor store reload failed: %s", err)
    return True


async def resolve_turn_domain_and_cert_status(hass: HomeAssistant) -> tuple[str, bool]:
    """Derive (turn_domain, has_turn_san) from access_core + the on-disk cert.

    Both save paths that touch Coturn/Traefik options — ws_save_webrtc_turn_settings
    and ws_apply_nestfi_access — call this instead of storing turn_domain
    themselves, so they can't drift on it.
    """
    from .ws_auth import _first_finest_options

    core = nestfi.normalize_core(_first_finest_options(hass).get(nestfi.CONF_ACCESS_CORE))
    turn_domain = nestfi.turn_domain_from_core(core)
    if not turn_domain:
        return "", False
    status = await hass.async_add_executor_job(nestfi.collect_nestfi_ssl_cert_status)
    has_turn_san = nestfi.cert_status_has_turn_domain(status, turn_domain)
    return turn_domain, has_turn_san


async def _ensure_coturn_installed_stopped(hass: HomeAssistant) -> dict[str, Any]:
    """Install Coturn if missing; force boot=manual; stop if running.

    Mirrors nestfi_addons.ensure_addon_installed(boot="manual",
    stop_if_running=True) without importing
    that module at load time (nestfi_addons imports this module already —
    see the local import in apply_webrtc_turn_settings for the reverse edge).
    """
    result: dict[str, Any] = {
        "ok": False,
        "installed_now": False,
        "stopped_now": False,
        "slug": None,
        "error": None,
    }
    if not is_supervised_host(hass):
        result["error"] = "not_supervised"
        return result
    try:
        try:
            await ensure_store_repository(hass)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Add Coturn repository: %s", err)

        slug = await resolve_finest_coturn_store_slug(hass)
        if not slug:
            result["error"] = "coturn_addon_not_in_store"
            return result
        result["slug"] = slug

        info = await _supervisor_request(hass, "GET", f"/addons/{slug}/info")
        data = info.get("data") if isinstance(info, dict) else None
        already = _addon_is_installed(data if isinstance(data, dict) else None)
        if not already:
            await _supervisor_request(
                hass, "POST", f"/store/addons/{slug}/install", timeout=SUPERVISOR_INSTALL_TIMEOUT
            )
            result["installed_now"] = True
            await asyncio.sleep(1)
            info = await _supervisor_request(hass, "GET", f"/addons/{slug}/info")
            data = info.get("data") if isinstance(info, dict) else data

        options = {}
        if isinstance(data, dict) and isinstance(data.get("options"), dict):
            options = dict(data["options"])
        await _supervisor_request(
            hass,
            "POST",
            f"/addons/{slug}/options",
            json_body={"options": options, "boot": "manual", "watchdog": False},
        )
        info = await _supervisor_request(hass, "GET", f"/addons/{slug}/info")
        data = info.get("data") if isinstance(info, dict) else {}
        state = str((data or {}).get("state") or "").lower()
        if state == "started":
            await _supervisor_request(hass, "POST", f"/addons/{slug}/stop")
            result["stopped_now"] = True
        result["ok"] = True
        return result
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception("Finest: could not stop the Coturn add-on: %s", err)
        result["error"] = str(err)
        return result


async def async_stop_coturn(hass: HomeAssistant) -> dict[str, Any]:
    """Stop Coturn and keep it from starting at boot, when it is installed.
    Unlike _ensure_coturn_installed_stopped, never installs it: leaving the
    own-home add-on relay (camera_relay.py) must not add an add-on."""
    result: dict[str, Any] = {"ok": False, "stopped_now": False, "slug": None, "error": None}
    if not is_supervised_host(hass):
        result["error"] = "not_supervised"
        return result
    try:
        slug = await resolve_finest_coturn_store_slug(hass)
        result["slug"] = slug
        data = await _addon_info_local(hass, slug) if slug else None
        if not _addon_is_installed(data):
            result["ok"] = True
            return result
        options = dict(data.get("options") or {}) if isinstance(data, dict) else {}
        await _supervisor_request(
            hass,
            "POST",
            f"/addons/{slug}/options",
            json_body={"options": options, "boot": "manual", "watchdog": False},
        )
        if str((data or {}).get("state") or "").lower() == "started":
            await _supervisor_request(hass, "POST", f"/addons/{slug}/stop")
            result["stopped_now"] = True
        result["ok"] = True
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Finest: could not stop the Coturn add-on: %s", err)
        result["error"] = str(err)
    return result


async def install_and_configure_coturn(
    hass: HomeAssistant,
    settings: dict[str, Any],
    *,
    turn_domain: str = "",
    has_turn_san: bool = False,
) -> dict[str, Any]:
    """Always add store repo + install Finest Coturn (ignore local remnants)."""
    result: dict[str, Any] = {
        "ok": False,
        "installed_now": False,
        "slug": None,
        "error": None,
    }
    if not is_supervised_host(hass):
        result["error"] = "not_supervised"
        return result

    try:
        try:
            await ensure_store_repository(hass)
        except Exception as err:  # noqa: BLE001
            # Repo may already be registered.
            _LOGGER.debug("Add Coturn repository: %s", err)

        slug = await resolve_finest_coturn_store_slug(hass)
        if not slug:
            raise RuntimeError(
                "The Coturn add-on was not found in the add-on store."
            )
        result["slug"] = slug

        existing_opts: dict[str, Any] = {}
        already = False
        try:
            info = await _supervisor_request(hass, "GET", f"/addons/{slug}/info")
            data = info.get("data") if isinstance(info, dict) else None
            already = _addon_is_installed(data if isinstance(data, dict) else None)
            if isinstance(data, dict) and isinstance(data.get("options"), dict):
                existing_opts = dict(data["options"])
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Coturn store install status check failed: %s", err)

        if not already:
            await _supervisor_request(
                hass, "POST", f"/store/addons/{slug}/install", timeout=SUPERVISOR_INSTALL_TIMEOUT
            )
            result["installed_now"] = True
            await asyncio.sleep(1)

        options = coturn_addon_options(
            settings,
            turn_domain=turn_domain,
            has_turn_san=has_turn_san,
            existing=existing_opts,
        )
        await _supervisor_request(
            hass,
            "POST",
            f"/addons/{slug}/options",
            json_body={
                "options": options,
                "boot": "auto",
                "watchdog": True,
            },
        )
        info = await _supervisor_request(hass, "GET", f"/addons/{slug}/info")
        data = info.get("data") if isinstance(info, dict) else {}
        state = str((data or {}).get("state") or "").lower()
        if state == "started":
            await _supervisor_request(hass, "POST", f"/addons/{slug}/restart")
        else:
            await _supervisor_request(hass, "POST", f"/addons/{slug}/start")
        result["ok"] = True
        return result
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception("Finest: could not install or set up the Coturn add-on: %s", err)
        result["error"] = str(err)
        return result


async def _async_empty_package_if_it_has_servers(hass: HomeAssistant) -> bool:
    """"No relay": an existing relay file with entries is emptied; a missing
    one is not created. Returns whether the file was emptied."""
    path = hass.config.path(HA_WEBRTC_PACKAGE_PATH)

    def _job() -> bool:
        if not os.path.isfile(path):
            return False
        loaded = _load_yaml_file_sync(path)
        servers = (
            (loaded.get("web_rtc") or {}).get("ice_servers")
            if isinstance(loaded, dict)
            else None
        )
        if not servers:
            return False
        _write_text_sync(path, dump_ha_webrtc_package({"web_rtc": {"ice_servers": []}}))
        return True

    return await hass.async_add_executor_job(_job)


async def _async_write_package_and_hook(
    hass: HomeAssistant, data: dict[str, Any], out: dict[str, Any], *, allow_config_write: bool
) -> None:
    servers = (data.get("web_rtc") or {}).get("ice_servers") if isinstance(data, dict) else None
    if not servers:
        # Nothing to hand Home Assistant: write nothing new, and touch
        # configuration.yaml never. A file that still lists relays is emptied.
        try:
            emptied = await _async_empty_package_if_it_has_servers(hass)
        except Exception as err:  # noqa: BLE001
            out["errors"].append(f"{HA_WEBRTC_PACKAGE_PATH}: {err}")
            return
        out["relay_file_emptied"] = emptied
        if emptied:
            out["ha_webrtc_package_path"] = hass.config.path(HA_WEBRTC_PACKAGE_PATH)
            out["core_restart_recommended"] = True
        return
    try:
        result = await _async_write_package_data(hass, data)
        out["ha_webrtc_package_path"] = result.get("path")
        if result.get("changed"):
            out["core_restart_recommended"] = True
    except Exception as err:  # noqa: BLE001
        out["errors"].append(f"{HA_WEBRTC_PACKAGE_PATH}: {err}")
    try:
        out["packages_hook"] = await ensure_configuration_packages_hook(
            hass, allow_write=allow_config_write
        )
        if not out["packages_hook"].get("ok"):
            out["errors"].append(
                out["packages_hook"].get("error")
                or "Failed to ensure packages include in configuration.yaml"
            )
        elif out["packages_hook"].get("changed"):
            out["core_restart_recommended"] = True
    except Exception as err:  # noqa: BLE001
        out["errors"].append(f"configuration.yaml packages hook: {err}")


async def async_write_ice_servers(
    hass: HomeAssistant,
    servers: list[dict[str, str]],
    *,
    allow_config_write: bool = False,
) -> dict[str, Any]:
    """Hand Home Assistant exactly these relays (a home without the
    installation relay: the owner's own, or none). Same file and packages
    hook as the installation path; Home Assistant reads it at start.

    No relays writes nothing (an old file with relays is emptied, and
    ``relay_file_emptied`` says so). configuration.yaml is only changed with
    ``allow_config_write`` -- the owner's "Add it for me"."""
    out: dict[str, Any] = {
        "ha_webrtc_package_path": None,
        "packages_hook": None,
        "core_restart_recommended": False,
        "relay_file_emptied": False,
        "errors": [],
    }
    await _async_write_package_and_hook(
        hass,
        {"web_rtc": {"ice_servers": servers}},
        out,
        allow_config_write=allow_config_write,
    )
    return out


async def apply_webrtc_turn_settings(
    hass: HomeAssistant,
    settings: dict[str, Any],
    *,
    allow_config_write: bool = False,
) -> dict[str, Any]:
    """Persist settings and apply HA ICE + Coturn + Traefik. Call after validate."""
    normalized = await set_on_global(hass, settings)
    turn_domain, has_turn_san = await resolve_turn_domain_and_cert_status(hass)
    out: dict[str, Any] = {
        "settings": normalized,
        "ha_webrtc_package_path": None,
        "packages_hook": None,
        "coturn": None,
        "port_forwards": build_port_forward_checklist(normalized),
        "core_restart_recommended": False,
        "relay_file_emptied": False,
        "errors": [],
    }

    if normalized.get("enabled") and not turn_domain:
        out["errors"].append(
            "Refresh the remote access details on the Access tab before turning "
            "on Coturn."
        )
        # Do not install/start Coturn or write TURN ICE URLs without t-{core}.
        normalized = await set_on_global(hass, {**normalized, "enabled": False})
        out["settings"] = normalized
        out["coturn"] = await _ensure_coturn_installed_stopped(hass)
        return out

    try:
        package_data = await build_ha_webrtc_package_data(
            hass, normalized, turn_domain=turn_domain, has_turn_san=has_turn_san
        )
    except Exception as err:  # noqa: BLE001
        package_data = None
        out["errors"].append(f"{HA_WEBRTC_PACKAGE_PATH}: {err}")
    if package_data is not None:
        await _async_write_package_and_hook(
            hass, package_data, out, allow_config_write=allow_config_write
        )

    if is_supervised_host(hass):
        if normalized["enabled"]:
            out["coturn"] = await install_and_configure_coturn(
                hass, normalized, turn_domain=turn_domain, has_turn_san=has_turn_san
            )
        else:
            out["coturn"] = await _ensure_coturn_installed_stopped(hass)
        if not out["coturn"].get("ok"):
            err = out["coturn"].get("error") or "Coturn sync failed"
            out["errors"].append(f"coturn: {err}")

        # Keep the Traefik add-on's TURN routing in sync with the toggle —
        # this is the fix for the "two save paths drift on the realm/routing"
        # risk: this is the ONLY place turn_domains gets written from the
        # WebRTC form; apply_nestfi_access (ws_nestfi.py) re-applies Coturn
        # options from this same module instead of duplicating the logic.
        try:
            from . import nestfi_addons as fnestfi_addons

            proxy_slug = await fnestfi_addons.resolve_proxy_store_slug(hass)
            if proxy_slug:
                info = await _addon_info_local(hass, proxy_slug)
                before = dict((info or {}).get("options") or {})
                options = dict(before)
                options["turn_domains"] = (
                    [turn_domain] if (normalized["enabled"] and turn_domain) else []
                )
                options["turn_domain"] = turn_domain
                # Never promote Traefik to boot=auto from the WebRTC path —
                # only backend-brokered access apply / gated Start may do that.
                # If access is not ready, claw boot back to manual.
                access_ready = await fnestfi_addons.nestfi_access_is_ready(hass)
                if access_ready:
                    boot = str((info or {}).get("boot") or "manual") or "manual"
                    watchdog = bool((info or {}).get("watchdog"))
                else:
                    boot, watchdog = "manual", False
                # A running Traefik reads turn_domains only when it starts.
                proxy_result = await fnestfi_addons.apply_addon_options(
                    hass,
                    proxy_slug,
                    options,
                    boot=boot,
                    watchdog=watchdog,
                    restart_if_running=options != before,
                )
                out["traefik"] = proxy_result
                if not proxy_result.get("ok"):
                    out["errors"].append(
                        f"traefik turn_domains: {proxy_result.get('error') or 'failed'}"
                    )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Sync turn_domains to Traefik failed: %s", err)
    else:
        out["coturn"] = {
            "ok": False,
            "error": "not_supervised",
            "message": (
                "The Coturn add-on needs a Home Assistant installation that "
                "supports add-ons. The other video call settings were still saved."
            ),
        }

    out["ok"] = not out["errors"]
    return out


async def _addon_info_local(hass: HomeAssistant, slug: str) -> dict[str, Any] | None:
    """Local twin of nestfi_addons._addon_info — avoids a top-level circular import."""
    try:
        info = await _supervisor_request(hass, "GET", f"/addons/{slug}/info")
        data = info.get("data") if isinstance(info, dict) else None
        return data if isinstance(data, dict) else None
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Addon info %s failed: %s", slug, err)
        return None
