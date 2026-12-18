"""What Finest changed in Home Assistant, and how it says so.

The product rule is "no black box": an owner can always see what Finest
created or changed in their Home Assistant, why, and how to undo it, and
hears about a change when it happens instead of finding it later.

Three parts:

- **Announcing.** :func:`log_entry` writes one logbook line (domain
  ``finest_app``) for a change Finest made on its own -- outside a confirmed
  panel or app action. :func:`async_notice` is for the big ones (a restart is
  needed, a file was written, a default changed): a persistent notification
  plus a note the panel shows until it is dismissed, optionally with a
  Restart button. Routine reconciles that change nothing announce nothing.
- **Remembering.** A small store (``.storage/finest_app.ha_changes``) keeps
  the open notes, the last value Finest set for core settings it touches
  (``changes``) and once-only flags.
- **Listing.** :func:`async_build` answers ``finest_app/get_ha_changes``: live,
  what Finest has in this Home Assistant right now -- users and people,
  groups, automations and scenes, files, add-ons, entities and core settings
  -- each with one line of why and one of how to undo it. The panel shows it
  on the Home tab ("What Finest changed in Home Assistant"); the docs page
  ``reference#what-finest-changes-in-home-assistant`` mirrors it.
"""

from __future__ import annotations

import logging
import os
import time
from importlib import import_module
from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api

from .ws_common import _require_ha_admin

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"
STORAGE_KEY = "finest_app.ha_changes"
STORAGE_VERSION = 1
_DATA_KEY = "ha_changes_state"
_STORE_KEY = "ha_changes_store"

LOGBOOK_NAME = "Finest"
DOCS_URL = "https://docs.finest.rs/reference#what-finest-changes-in-home-assistant"

#: Notes that need a restart are about this process: one written before it
#: started was answered by that restart (and is written again if still true).
_PROCESS_STARTED = time.time()

# Notice ids (also the suffix of the persistent notification id).
NOTICE_CALENDAR_DEFAULT = "calendar_default_off"
NOTICE_ALARM_RESTART = "alarm_restart"
NOTICE_HTTP_PROXY = "http_proxy_restart"
NOTICE_TTS_PIPELINES = "tts_pipelines"

# Areas a panel note belongs to.
AREA_HOME = "home"
AREA_INSTALLER = "installer"

# Keys of ``changes``.
CHANGE_CORE_URLS = "core_urls"
CHANGE_HTTP_PROXY = "http_proxy"
CHANGE_LOCATION_NAME = "location_name"
CHANGE_FINEST_REMOTE_URL = "finest_remote_url"

CALENDAR_DEFAULT_MESSAGE = (
    "Finest no longer shows the family calendar in Home Assistant unless you "
    "turn it on under Home › Family calendar in Home Assistant."
)
ALARM_RESTART_MESSAGE = (
    "Finest updated its alarm (Alarmo). Restart Home Assistant to finish."
)


def persistent_notification_id(notice_id: str) -> str:
    return f"{DOMAIN}_{notice_id}"


# --- state --------------------------------------------------------------------


def _empty() -> dict[str, Any]:
    return {"notices": {}, "changes": {}, "flags": {}}


def _state(hass) -> dict[str, Any]:
    root = hass.data.setdefault(DOMAIN, {})
    state = root.get(_DATA_KEY)
    if not isinstance(state, dict):
        state = _empty()
        root[_DATA_KEY] = state
    for key in ("notices", "changes", "flags"):
        if not isinstance(state.get(key), dict):
            state[key] = {}
    return state


def _store(hass):
    root = hass.data.setdefault(DOMAIN, {})
    store = root.get(_STORE_KEY)
    if store is None:
        from homeassistant.helpers.storage import Store  # noqa: PLC0415

        store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        root[_STORE_KEY] = store
    return store


async def async_load(hass) -> None:
    """Load the store and drop restart notes an earlier restart answered."""
    try:
        raw = await _store(hass).async_load()
    except Exception:  # noqa: BLE001 - an unreadable store starts empty
        _LOGGER.debug("Finest: could not read %s", STORAGE_KEY, exc_info=True)
        raw = None
    state = _empty()
    if isinstance(raw, dict):
        for key in state:
            if isinstance(raw.get(key), dict):
                state[key] = raw[key]
    hass.data.setdefault(DOMAIN, {})[_DATA_KEY] = state
    stale = [
        notice_id
        for notice_id, notice in state["notices"].items()
        if isinstance(notice, dict)
        and notice.get("restart")
        and float(notice.get("created_at") or 0) < _PROCESS_STARTED
    ]
    for notice_id in stale:
        state["notices"].pop(notice_id, None)
        _dismiss_persistent(hass, notice_id)
    if stale:
        await _save(hass)


async def _save(hass) -> None:
    try:
        await _store(hass).async_save(_state(hass))
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Finest: could not save %s", STORAGE_KEY, exc_info=True)


def flag(hass, name: str) -> Any:
    return _state(hass)["flags"].get(name)


async def async_set_flag(hass, name: str, value: Any) -> None:
    _state(hass)["flags"][name] = value
    await _save(hass)


def changes(hass) -> dict[str, Any]:
    return dict(_state(hass)["changes"])


async def async_record_change(hass, key: str, record: dict[str, Any]) -> None:
    _state(hass)["changes"][key] = {**record, "at": time.time()}
    await _save(hass)


async def async_forget_change(hass, key: str) -> None:
    if _state(hass)["changes"].pop(key, None) is not None:
        await _save(hass)


# --- announcing ---------------------------------------------------------------


def log_entry(hass, message: str, *, entity_id: str | None = None) -> None:
    """One logbook line, domain ``finest_app``. Never raises."""
    try:
        try:
            from homeassistant.components.logbook import (  # noqa: PLC0415
                async_log_entry,
            )
        except Exception:  # noqa: BLE001 - logbook not importable: same event
            async_log_entry = None
        if async_log_entry is not None:
            async_log_entry(hass, LOGBOOK_NAME, message, domain=DOMAIN, entity_id=entity_id)
        else:
            data = {"name": LOGBOOK_NAME, "message": message, "domain": DOMAIN}
            if entity_id:
                data["entity_id"] = entity_id
            hass.bus.async_fire("logbook_entry", data)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Finest: could not write a logbook entry", exc_info=True)
    _LOGGER.info("Finest: %s", message)


def _create_persistent(hass, notice_id: str, title: str, message: str) -> None:
    try:
        from homeassistant.components import persistent_notification  # noqa: PLC0415

        persistent_notification.async_create(
            hass, message, title=title, notification_id=persistent_notification_id(notice_id)
        )
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Finest: could not create a notification", exc_info=True)


def _dismiss_persistent(hass, notice_id: str) -> None:
    try:
        from homeassistant.components import persistent_notification  # noqa: PLC0415

        persistent_notification.async_dismiss(hass, persistent_notification_id(notice_id))
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Finest: could not dismiss a notification", exc_info=True)


async def async_notice(
    hass,
    notice_id: str,
    title: str,
    message: str,
    *,
    restart: bool = False,
    persistent: bool = True,
    area: str = AREA_HOME,
    details: list[str] | None = None,
    log: bool = True,
) -> None:
    """A note the panel shows until dismissed (with a Restart button when
    ``restart``), a persistent notification when ``persistent``, and a
    logbook line. Re-announcing the same note with the same text is a no-op,
    so a check that runs at every start does not repeat itself."""
    state = _state(hass)
    previous = state["notices"].get(notice_id)
    record = {
        "id": notice_id,
        "title": title,
        "message": message,
        "restart": bool(restart),
        "area": area,
        "details": [str(d) for d in (details or [])],
    }
    if isinstance(previous, dict) and all(previous.get(k) == v for k, v in record.items()):
        return
    state["notices"][notice_id] = {**record, "created_at": time.time()}
    await _save(hass)
    if persistent:
        body = message
        if details:
            body = message + "\n\n" + "\n".join(f"- {d}" for d in details)
        _create_persistent(hass, notice_id, title, body)
    if log:
        log_entry(hass, message)


async def async_dismiss(hass, notice_id: str) -> bool:
    state = _state(hass)
    removed = state["notices"].pop(notice_id, None) is not None
    _dismiss_persistent(hass, notice_id)
    if removed:
        await _save(hass)
    return removed


def notices(hass, area: str | None = None) -> list[dict[str, Any]]:
    out = [
        dict(n)
        for n in _state(hass)["notices"].values()
        if isinstance(n, dict) and (area is None or n.get("area") == area)
    ]
    out.sort(key=lambda n: float(n.get("created_at") or 0))
    return out


# --- listing ------------------------------------------------------------------


def _section(section_id: str, title: str, why: str, undo: str, items: list) -> dict:
    return {"id": section_id, "title": title, "why": why, "undo": undo, "items": items}


ROLE_LABELS = {
    "owner": "Owner",
    "co_owner": "Co-owner",
    "resident": "Resident",
    "guest": "Guest",
}


def login_origin(entry: dict | None, user) -> str:
    """``finest`` when Finest made the Home Assistant login, ``linked`` when
    it gave an existing one the app. Rows from before Finest recorded this
    count as Finest's unless the login is Home Assistant's owner, which
    Finest never creates."""
    stored = str((entry or {}).get("ha_login_origin") or "").strip().lower()
    if stored in ("finest", "linked"):
        return stored
    if user is not None and bool(getattr(user, "is_owner", False)):
        return "linked"
    return "finest"


async def _people_items(hass, pkg) -> list[dict[str, Any]]:
    from . import config_storage as fcfg  # noqa: PLC0415

    data = await pkg._load_config_store(hass)
    owners = {pkg._norm_username(u) for u in pkg._owner_usernames_from_data(data, hass=hass)}
    co_owners = set(pkg._co_owner_person_ids_from_data(data, hass=hass))
    items: list[dict[str, Any]] = []
    for key, entry in data.items():
        if not isinstance(key, str) or not fcfg.is_user_storage_key(key):
            continue
        if not isinstance(entry, dict):
            continue
        pid = pkg._resolved_person_entity_id_for_storage_row(hass, data, key, entry)
        slot = pkg._read_guest_settings_for_username(data, key, pid, hass=hass)
        if pkg._norm_username(key) in owners:
            role = "owner"
        elif pid in co_owners:
            role = "co_owner"
        else:
            role = str(slot.get("user_type") or "guest").strip().lower()
        try:
            user = await pkg._get_ha_user_for_guest_slot(hass, pid, key)
        except Exception:  # noqa: BLE001 - a row without a login is still listed
            user = None
        origin = login_origin(entry, user)
        name = str(slot.get("display_name") or getattr(user, "name", "") or key).strip()
        items.append(
            {
                "label": name,
                "detail": f"{ROLE_LABELS.get(role, role.title())} · login {key} · {pid}",
                "role": role,
                "username": key,
                "person_entity_id": pid,
                "created_by_finest": origin == "finest",
                "ha_user_id": str(getattr(user, "id", "") or ""),
            }
        )
    items.sort(key=lambda i: (not i["created_by_finest"], i["label"].lower()))
    return items


def _group_items(hass) -> list[dict[str, Any]]:
    from . import ha_groups  # noqa: PLC0415

    items = []
    for group in ha_groups.finest_groups(hass):
        count = len(group.get("user_ids") or [])
        items.append(
            {
                "label": group.get("name") or group.get("id"),
                "detail": f"{group.get('id')} · {count} {'person' if count == 1 else 'people'}",
                "id": group.get("id"),
            }
        )
    return items


def _runtime_group_items(hass) -> list[dict[str, Any]]:
    from .session_storage import FINEST_GUESTS_GROUP, FINEST_RESIDENTS_GROUP  # noqa: PLC0415

    items = []
    for gid in (FINEST_RESIDENTS_GROUP, FINEST_GUESTS_GROUP):
        state = hass.states.get(gid)
        if state is None:
            continue
        members = state.attributes.get("entity_id") or []
        items.append({"label": gid, "detail": ", ".join(members) or "nobody yet", "id": gid})
    return items


def _automation_items(hass) -> list[dict[str, Any]]:
    from . import system_automations as sysauto  # noqa: PLC0415

    items = []
    for row in sysauto.list_wire_rows(hass):
        eid = str(row.get("automation_entity_id") or "")
        state = hass.states.get(eid) if eid else None
        name = (state.attributes.get("friendly_name") if state else "") or eid
        items.append(
            {
                "label": name,
                "detail": f"{eid} · {'on' if row.get('enabled') else 'off'}",
                "entity_id": eid,
                "definition_id": row.get("definition_id"),
            }
        )
    return items


async def _scene_items(hass) -> list[dict[str, Any]]:
    from . import scene_bootstrap  # noqa: PLC0415

    items = []
    for eid in scene_bootstrap.resolve_preset_scene_entity_ids(hass):
        state = hass.states.get(eid)
        name = (state.attributes.get("friendly_name") if state else "") or eid
        items.append({"label": name, "detail": f"{eid} · starting scene", "entity_id": eid})
    try:
        custom = await scene_bootstrap.list_finest_custom_scene_config_ids(hass)
    except Exception:  # noqa: BLE001
        custom = []
    for config_id in custom:
        eid = f"scene.{config_id}"
        state = hass.states.get(eid)
        name = (state.attributes.get("friendly_name") if state else "") or eid
        items.append({"label": name, "detail": f"{eid} · made in the app", "entity_id": eid})
    return items


def _file_items_sync(config_dir: str) -> list[dict[str, Any]]:
    from . import go2rtc_coturn as fwebrtc  # noqa: PLC0415

    items: list[dict[str, Any]] = []
    package = os.path.join(config_dir, fwebrtc.HA_WEBRTC_PACKAGE_PATH)
    if os.path.isfile(package):
        items.append(
            {
                "label": fwebrtc.HA_WEBRTC_PACKAGE_PATH,
                "detail": "The camera relay Home Assistant hands to the app",
                "why": "Holds the camera relay you chose under Remote › Camera relay.",
                "undo": "Choose No relay (Finest empties it), or delete the file. Removing Finest deletes it.",
            }
        )
    raw = fwebrtc._read_text_sync(os.path.join(config_dir, "configuration.yaml"))
    marked = fwebrtc.finest_marked_lines(raw)
    if marked:
        items.append(
            {
                "label": "configuration.yaml",
                "detail": " / ".join(line.strip() for line in marked),
                "why": "Lets Home Assistant read the relay file from the packages folder.",
                "undo": f"Delete the line{'s' if len(marked) > 1 else ''} ending in "
                f"“{fwebrtc.FINEST_LINE_MARKER}”. Removing Finest does it for you.",
            }
        )
    alarmo = os.path.join(config_dir, "custom_components", "alarmo")
    if os.path.isdir(alarmo):
        from . import alarm_engine  # noqa: PLC0415
        from pathlib import Path  # noqa: PLC0415

        if not alarm_engine.foreign_alarmo_present(Path(alarmo)):
            items.append(
                {
                    "label": "custom_components/alarmo",
                    "detail": "Finest's copy of Alarmo",
                    "why": "The alarm engine behind the Finest alarm.",
                    "undo": "Turn the alarm off on the Home tab, remove the Alarmo integration, "
                    "then delete the folder. Local edits to it are replaced by Finest's copy.",
                }
            )
    return items


async def _file_items(hass) -> list[dict[str, Any]]:
    return await hass.async_add_executor_job(_file_items_sync, hass.config.config_dir)


async def _addon_items(hass) -> list[dict[str, Any]]:
    from . import install_mode  # noqa: PLC0415

    if not install_mode.is_appliance(hass):
        return await _own_home_addon_items(hass)
    from . import nestfi_addons  # noqa: PLC0415

    try:
        status = await nestfi_addons.get_nestfi_addons_status(hass)
    except Exception:  # noqa: BLE001
        return []
    items = []
    labels = {
        "traefik": ("Remote access (Traefik)", "Reaches this installation from outside, with its certificate."),
        "coturn": ("Camera relay (Coturn)", "Relays camera video when a direct connection is not possible."),
    }
    for key, (label, why) in labels.items():
        row = status.get(key) or {}
        if not row.get("installed"):
            continue
        items.append(
            {
                "label": label,
                "detail": f"{row.get('slug') or key} · {'running' if row.get('running') else 'stopped'}",
                "why": why,
                "undo": "Settings › Add-ons. Remote access and the automatic relay stop working without it.",
            }
        )
    return items


async def _own_home_addon_items(hass) -> list[dict[str, Any]]:
    """On an own home Finest runs an add-on only when the owner chose
    "Relay on this Home Assistant" (camera_relay.MODE_ADDON)."""
    from . import camera_relay  # noqa: PLC0415
    from . import go2rtc_coturn  # noqa: PLC0415

    if (await camera_relay.async_get(hass))["mode"] != camera_relay.MODE_ADDON:
        return []
    try:
        row = await go2rtc_coturn.get_coturn_addon_status(hass)
    except Exception:  # noqa: BLE001
        return []
    if not row.get("installed"):
        return []
    return [
        {
            "label": "Camera relay (Coturn)",
            "detail": f"{row.get('slug') or 'coturn'} · {'running' if row.get('running') else 'stopped'}",
            "why": "You chose Relay on this Home Assistant: it relays camera video when a direct connection is not possible.",
            "undo": "Choose another camera relay under Remote › Camera relay: Finest stops the add-on. "
            "Uninstall it in Settings › Add-ons.",
        }
    ]


def _entity_items(hass) -> list[dict[str, Any]]:
    from homeassistant.helpers import entity_registry as er  # noqa: PLC0415

    items = []
    registry = er.async_get(hass)
    for entry in registry.entities.values():
        if entry.platform != DOMAIN:
            continue
        state = hass.states.get(entry.entity_id)
        name = (
            (state.attributes.get("friendly_name") if state else "")
            or entry.name
            or entry.original_name
            or entry.entity_id
        )
        items.append({"label": name, "detail": entry.entity_id, "entity_id": entry.entity_id})
    items.sort(key=lambda i: i["detail"])
    return items


async def _core_items(hass, pkg) -> list[dict[str, Any]]:
    items = []
    recorded = changes(hass)
    location = recorded.get(CHANGE_LOCATION_NAME)
    current_name = str(getattr(hass.config, "location_name", "") or "")
    if isinstance(location, dict) and location.get("to") == current_name:
        items.append(
            {
                "label": f"Home Assistant name: {current_name}",
                "detail": f"was “{location.get('from') or ''}”",
                "why": "So discovery and the Home Assistant app show the same name as Finest.",
                "undo": "Settings › System › General. Finest sets it again only when you rename the home in Finest.",
            }
        )
    urls = recorded.get(CHANGE_CORE_URLS)
    remote_off = False
    try:
        from . import remote_tunnel  # noqa: PLC0415

        remote_off = remote_tunnel.installation_remote_off(hass)
    except Exception:  # noqa: BLE001
        remote_off = False
    if isinstance(urls, dict) and remote_off:
        # The owner chose Off: Finest set only the local URL; the remote one
        # is the owner's (put back when Off was chosen, or theirs since).
        current = str(getattr(hass.config, "external_url", "") or "").strip().rstrip("/")
        items.append(
            {
                "label": "Home Assistant URLs",
                "detail": f"local {urls.get('internal_url') or '—'} · remote {current or 'not set'} "
                "(yours: Finest provides no remote access while its remote access is Off)",
                "why": "The installation's own local address, so phones and QR codes reach it at home.",
                "undo": "Settings › System › Network. Choosing Finest Direct or Finest Remote sets the "
                "remote one to the Finest address again; Off puts yours back.",
            }
        )
    elif isinstance(urls, dict):
        items.append(
            {
                "label": "Home Assistant URLs",
                "detail": f"local {urls.get('internal_url') or '—'} · remote {urls.get('external_url') or '—'}",
                "why": "The installation's own addresses, so phones and QR codes reach it.",
                "undo": "Settings › System › Network. Finest sets them again when the installation's address changes.",
            }
        )
    remote = recorded.get(CHANGE_FINEST_REMOTE_URL)
    current_external = str(getattr(hass.config, "external_url", "") or "").strip().rstrip("/")
    if isinstance(remote, dict) and remote.get("external_url") == current_external:
        items.append(
            {
                "label": "Home Assistant remote URL",
                "detail": f"{current_external} · was {remote.get('previous_external_url') or 'not set'}",
                "why": "You chose the Finest Remote address as Home Assistant's own remote address.",
                "undo": "Put the old address back on the Remote access card. "
                "Switching Finest Remote off puts it back too.",
            }
        )
    proxy = recorded.get(CHANGE_HTTP_PROXY)
    if isinstance(proxy, dict):
        items.append(
            {
                "label": "Reverse proxy trust",
                "detail": "use_x_forwarded_for on, trusted proxies "
                + ", ".join(proxy.get("trusted_proxies") or [])
                + (f", port {proxy.get('server_port')}" if proxy.get("server_port") else ""),
                "why": "Lets the remote access add-on (Traefik) reach Home Assistant.",
                "undo": "In Home Assistant's HTTP settings, turn off use X-Forwarded-For and remove the trusted proxy. Remote access through the add-on stops working without it.",
            }
        )
    return items


async def async_build(hass) -> dict[str, Any]:
    """Everything Finest has in this Home Assistant right now."""
    pkg = import_module(__package__)
    sections: list[dict[str, Any]] = []

    async def _safe(make, default):
        try:
            value = make()
            if hasattr(value, "__await__"):
                return await value
            return value
        except Exception:  # noqa: BLE001 - one broken part never hides the rest
            _LOGGER.debug("Finest: could not list part of its changes", exc_info=True)
            return default

    people = await _safe(lambda: _people_items(hass, pkg), [])
    created = [p for p in people if p["created_by_finest"]]
    linked = [p for p in people if not p["created_by_finest"]]
    sections.append(
        _section(
            "people",
            "Users and people Finest created",
            "Each person signs in to the app with a Home Assistant login of their own.",
            "People › the person › Delete, with “Delete it” and “Also delete the Home Assistant person”.",
            created,
        )
    )
    sections.append(
        _section(
            "linked_people",
            "Logins Finest uses but did not create",
            "Existing Home Assistant logins you gave the app. Finest does not rename them unless you ask.",
            "People › the person › Delete › Keep the Home Assistant login.",
            linked,
        )
    )
    sections.append(
        _section(
            "groups",
            "Home Assistant groups",
            "Holds a person limited to chosen devices to those devices in Home Assistant too.",
            "Give them Everything under Change access, or delete them. Removing Finest removes these groups.",
            await _safe(lambda: _group_items(hass), []),
        )
    )
    sections.append(
        _section(
            "runtime_groups",
            "People groups",
            "Who lives here and who is a guest, for presence and the alarm.",
            "Nothing to do: Home Assistant forgets them at restart, and Finest makes them again while it is installed.",
            await _safe(lambda: _runtime_group_items(hass), []),
        )
    )
    sections.append(
        _section(
            "automations",
            "Automations",
            "Notifications and automations set up in Finest: appliance alerts, doorbell, alarm.",
            "Remove them on the Automations tab or in the app. Removing Finest leaves them; delete them in Home Assistant.",
            await _safe(lambda: _automation_items(hass), []),
        )
    )
    sections.append(
        _section(
            "scenes",
            "Scenes",
            "The scenes the app starts with, and scenes made in the app.",
            "Delete them in Settings › Automations & scenes › Scenes; Finest does not add a starting scene back.",
            await _safe(lambda: _scene_items(hass), []),
        )
    )
    sections.append(
        _section(
            "files",
            "Files",
            "Files Finest wrote in the Home Assistant configuration folder.",
            "See each file.",
            await _safe(lambda: _file_items(hass), []),
        )
    )
    sections.append(
        _section(
            "addons",
            "Add-ons",
            "Add-ons Finest runs: on an installation, remote access and the relay; on your own home, only the camera relay you chose to run here.",
            "Settings › Add-ons.",
            await _safe(lambda: _addon_items(hass), []),
        )
    )
    sections.append(
        _section(
            "entities",
            "Entities",
            "What Finest adds so Home Assistant can use it: voice (tts.finest), the family calendar "
            "when shown, occupancy, appliance and doorbell sensors, doorbell switches.",
            "They go when the feature is turned off, and when Finest is removed.",
            await _safe(lambda: _entity_items(hass), []),
        )
    )
    sections.append(
        _section(
            "core",
            "Home Assistant settings",
            "Settings of Home Assistant itself that Finest set.",
            "See each setting.",
            await _safe(lambda: _core_items(hass, pkg), []),
        )
    )
    return {"sections": sections, "notices": notices(hass), "docs_url": DOCS_URL}


@websocket_api.websocket_command({vol.Required("type"): "finest_app/get_ha_changes"})
@websocket_api.async_response
async def ws_get_ha_changes(hass, connection, msg):
    if not _require_ha_admin(connection):
        connection.send_error(msg["id"], "forbidden", "Only an administrator can do this.")
        return
    connection.send_result(msg["id"], await async_build(hass))


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/dismiss_ha_notice",
        vol.Required("notice_id"): str,
    }
)
@websocket_api.async_response
async def ws_dismiss_ha_notice(hass, connection, msg):
    if not _require_ha_admin(connection):
        connection.send_error(msg["id"], "forbidden", "Only an administrator can do this.")
        return
    removed = await async_dismiss(hass, str(msg["notice_id"]))
    connection.send_result(msg["id"], {"dismissed": removed})
