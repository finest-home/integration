"""WS handlers for per-entity display customization: photo overrides, custom
name/area categories, and per-locale label overrides.

Part of Phase 7 Stage 3e-iii. Eight of the eleven `finest_app/*` handlers this
domain was originally scoped to move here; `ws_get_translation_catalog`,
`ws_set_entity_labels_batch`, and `ws_preview_entity_labels` stay in
`__init__.py` because they all route through `_async_translation_catalog_context`,
which merges the household's live dashboard layout (`_load_config_store`,
`_load_merged_config`, `_reconcile_shared_dashboard_storage`,
`_owner_usernames_from_data`, `_resolve_storage_key_from_candidates`, ...) --
the same config-store core `ws_get_config`/`ws_save_config` depend on. Moving
those three here would require importing back from `__init__.py` at module
load time, which is circular (those config-store helpers aren't defined until
partway through `__init__.py`), so they're left alongside that domain to be
extracted together with it in Stage 3e-viii.

The six label-storage helpers below (`_normalize_entity_label_locale`,
`_normalize_entity_label_entity_id`, `_resolve_labels_home_instance_id`,
`_load_entity_labels_payload`, `_entity_labels_for_home`,
`_set_entity_label_value`) are needed by both the handlers that moved here
*and* the three deferred ones, so `__init__.py` imports them back from this
module -- the same "shared helper, thin re-import" shape `ws_backups.py` uses
for `_load_config_store`.

The eight handlers that did move only ever touch: `owner_ha_proxy` (`ohp`,
already standalone) for categories/uploads, `entity_photos_storage` (`feps`,
already standalone) for photo overrides, this module's own label-storage
helpers, and `_authorize_owner_or_error` (already standalone in `ws_auth`) --
no config-store coupling at all.
"""

from __future__ import annotations

import logging

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.helpers.instance_id import async_get as async_get_instance_id
from homeassistant.helpers.storage import Store

from . import entity_photos_storage as feps
from . import owner_ha_proxy as ohp
from .ws_auth import _authorize_owner_or_error

DOMAIN = "finest_app"
ENTITY_LABELS_STORE_VERSION = 1

_LOGGER = logging.getLogger(__name__)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/ensure_category",
        vol.Required("username"): str,
        vol.Required("scope"): str,
        vol.Required("name"): str,
    }
)
@websocket_api.async_response
async def ws_ensure_category(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return

    scope = str(msg.get("scope") or "").strip()
    name = str(msg.get("name") or "").strip()
    if not scope or not name:
        connection.send_error(msg["id"], "invalid_request", "Enter a name.")
        return

    try:
        category_id = await ohp.ensure_category_id(hass, scope=scope, category_name=name)
    except Exception:
        _LOGGER.exception("Finest: could not create the %s category %s", scope, name)
        connection.send_error(
            msg["id"], "create_failed", "Could not create the category. Try again."
        )
        return

    connection.send_result(
        msg["id"],
        {"category_id": category_id, "scope": scope, "name": name},
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/update_entity_categories",
        vol.Required("username"): str,
        vol.Required("entity_id"): str,
        vol.Required("categories"): dict,
    }
)
@websocket_api.async_response
async def ws_update_entity_categories(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return

    entity_id = str(msg.get("entity_id") or "").strip()
    categories = msg.get("categories")
    if not entity_id or not isinstance(categories, dict) or not categories:
        connection.send_error(
            msg["id"], "invalid_request", "Choose an entity and a category."
        )
        return

    try:
        await ohp.update_entity_categories(
            hass,
            entity_id=entity_id,
            categories={str(k): str(v) for k, v in categories.items()},
        )
    except KeyError:
        connection.send_error(msg["id"], "not_found", "This entity no longer exists in Home Assistant.")
        return
    except Exception:
        _LOGGER.exception("Finest: could not change the categories of %s", entity_id)
        connection.send_error(
            msg["id"], "update_failed", "Could not change the categories. Try again."
        )
        return

    connection.send_result(msg["id"], {"status": "success", "entity_id": entity_id})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/upload_image",
        vol.Required("username"): str,
        vol.Required("content_type"): str,
        vol.Required("file_data"): str,
        vol.Optional("filename"): str,
    }
)
@websocket_api.async_response
async def ws_upload_image(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return

    ws_user = getattr(connection, "user", None)
    if ws_user is None:
        connection.send_error(
            msg["id"], "user_not_found", "You are not signed in."
        )
        return

    try:
        file_data = ohp.decode_base64_file_data(str(msg.get("file_data") or ""))
    except ValueError as exc:
        connection.send_error(msg["id"], "invalid_file_data", str(exc))
        return

    content_type = str(msg.get("content_type") or "").strip().lower()
    filename = str(msg.get("filename") or "").strip()
    try:
        item = await ohp.upload_image_bytes(
            hass,
            content_type=content_type,
            filename=filename,
            file_data=file_data,
        )
    except ValueError as exc:
        connection.send_error(msg["id"], "invalid_image", str(exc))
        return
    except RuntimeError as exc:
        connection.send_error(msg["id"], "upload_unavailable", str(exc))
        return
    except Exception:
        _LOGGER.exception("Finest: could not upload the image")
        connection.send_error(
            msg["id"], "upload_failed", "Could not upload the image. Try again."
        )
        return

    connection.send_result(msg["id"], item)


def _normalize_entity_label_locale(locale_tag: str) -> str:
    raw = str(locale_tag or "").strip().replace("_", "-").lower()
    if not raw:
        return "en"
    primary = raw.split("-", 1)[0].strip()
    if not primary:
        return "en"
    return primary


def _normalize_entity_label_entity_id(entity_id: str) -> str:
    return str(entity_id or "").strip().lower()


async def _resolve_labels_home_instance_id(hass) -> str:
    instance_id = await async_get_instance_id(hass)
    return str(instance_id).strip()


def _default_entity_labels_payload() -> dict:
    return {"version": ENTITY_LABELS_STORE_VERSION, "entity_labels_by_home": {}}


async def _load_entity_labels_payload(hass) -> dict:
    store: Store = hass.data[DOMAIN]["entity_labels_store"]
    raw = await store.async_load() or {}
    if not isinstance(raw, dict):
        return _default_entity_labels_payload()
    by_home = raw.get("entity_labels_by_home")
    if not isinstance(by_home, dict):
        by_home = {}
    return {
        "version": ENTITY_LABELS_STORE_VERSION,
        "entity_labels_by_home": by_home,
    }


async def _load_entity_photos_payload(hass) -> dict:
    store: Store = hass.data[DOMAIN]["entity_photos_store"]
    raw = await store.async_load() or {}
    if not isinstance(raw, dict):
        return feps.default_entity_photos_payload()
    by_home = raw.get("entity_photos_by_home")
    if not isinstance(by_home, dict):
        by_home = {}
    return {
        "version": feps.ENTITY_PHOTOS_STORE_VERSION,
        "entity_photos_by_home": by_home,
    }


def _entity_labels_for_home(payload: dict, home_instance_id: str) -> dict:
    out = {}
    by_home = payload.get("entity_labels_by_home")
    if not isinstance(by_home, dict):
        return out
    home_bucket = by_home.get(home_instance_id)
    if not isinstance(home_bucket, dict):
        return out
    for locale_tag, per_locale in home_bucket.items():
        locale = _normalize_entity_label_locale(locale_tag)
        if not isinstance(per_locale, dict):
            continue
        for entity_id_raw, label_raw in per_locale.items():
            entity_id = _normalize_entity_label_entity_id(entity_id_raw)
            if not entity_id or "." not in entity_id:
                continue
            label = str(label_raw or "").strip()
            if not label:
                continue
            row = out.get(entity_id)
            if not isinstance(row, dict):
                row = {}
            row[locale] = label
            out[entity_id] = row
    return out


def _set_entity_label_value(
    payload: dict,
    home_instance_id: str,
    entity_id: str,
    locale_tag: str,
    label: str,
):
    by_home = payload.setdefault("entity_labels_by_home", {})
    if not isinstance(by_home, dict):
        by_home = {}
        payload["entity_labels_by_home"] = by_home
    home_bucket = by_home.setdefault(home_instance_id, {})
    if not isinstance(home_bucket, dict):
        home_bucket = {}
        by_home[home_instance_id] = home_bucket
    locale_bucket = home_bucket.setdefault(locale_tag, {})
    if not isinstance(locale_bucket, dict):
        locale_bucket = {}
        home_bucket[locale_tag] = locale_bucket

    if label:
        locale_bucket[entity_id] = label
        return

    locale_bucket.pop(entity_id, None)
    if not locale_bucket:
        home_bucket.pop(locale_tag, None)
    if not home_bucket:
        by_home.pop(home_instance_id, None)


@websocket_api.websocket_command({vol.Required("type"): "finest_app/get_entity_labels"})
@websocket_api.async_response
async def ws_get_entity_labels(hass, connection, msg):
    user = getattr(connection, "user", None)
    if user is None:
        connection.send_error(msg["id"], "user_not_found", "You are not signed in.")
        return
    payload = await _load_entity_labels_payload(hass)
    home_instance_id = await _resolve_labels_home_instance_id(hass)
    connection.send_result(
        msg["id"],
        {
            "entity_labels": _entity_labels_for_home(payload, home_instance_id),
            "home_instance_id": home_instance_id,
        },
    )


@websocket_api.websocket_command({vol.Required("type"): "finest_app/get_entity_photos"})
@websocket_api.async_response
async def ws_get_entity_photos(hass, connection, msg):
    user = getattr(connection, "user", None)
    if user is None:
        connection.send_error(msg["id"], "user_not_found", "You are not signed in.")
        return
    payload = await _load_entity_photos_payload(hass)
    home_instance_id = await _resolve_labels_home_instance_id(hass)
    connection.send_result(
        msg["id"],
        {
            "entity_photos": feps.entity_photos_for_home(payload, home_instance_id),
            "home_instance_id": home_instance_id,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/set_entity_photo",
        vol.Required("username"): str,
        vol.Required("entity_id"): str,
        vol.Required("ha_path"): str,
        vol.Optional("ha_image_id"): str,
    }
)
@websocket_api.async_response
async def ws_set_entity_photo(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return

    entity_id = feps.normalize_entity_photo_entity_id(msg.get("entity_id"))
    if not entity_id:
        connection.send_error(
            msg["id"], "invalid_entity_id", "That is not a valid Home Assistant entity."
        )
        return
    ha_path = str(msg.get("ha_path") or "").strip()
    ha_image_id = str(msg.get("ha_image_id") or "").strip()
    if not ha_path and not ha_image_id:
        connection.send_error(
            msg["id"], "invalid_photo_ref", "Choose a photo."
        )
        return

    payload = await _load_entity_photos_payload(hass)
    home_instance_id = await _resolve_labels_home_instance_id(hass)
    feps.set_entity_photo_value(
        payload,
        home_instance_id=home_instance_id,
        entity_id=entity_id,
        ha_image_id=ha_image_id,
        ha_path=ha_path,
    )
    store: Store = hass.data[DOMAIN]["entity_photos_store"]
    await store.async_save(payload)
    ref = feps.entity_photos_for_home(payload, home_instance_id).get(entity_id, {})
    connection.send_result(
        msg["id"],
        {
            "status": "success",
            "entity_id": entity_id,
            "entity_photo": ref,
            "home_instance_id": home_instance_id,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/remove_entity_photo",
        vol.Required("username"): str,
        vol.Required("entity_id"): str,
    }
)
@websocket_api.async_response
async def ws_remove_entity_photo(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return

    entity_id = feps.normalize_entity_photo_entity_id(msg.get("entity_id"))
    if not entity_id:
        connection.send_error(
            msg["id"], "invalid_entity_id", "That is not a valid Home Assistant entity."
        )
        return

    payload = await _load_entity_photos_payload(hass)
    home_instance_id = await _resolve_labels_home_instance_id(hass)
    removed = feps.remove_entity_photo_value(
        payload,
        home_instance_id=home_instance_id,
        entity_id=entity_id,
    )
    if removed:
        store: Store = hass.data[DOMAIN]["entity_photos_store"]
        await store.async_save(payload)
    connection.send_result(
        msg["id"],
        {
            "status": "success",
            "entity_id": entity_id,
            "removed": removed,
            "home_instance_id": home_instance_id,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/set_entity_label",
        vol.Required("username"): str,
        vol.Required("entity_id"): str,
        vol.Required("locale_tag"): str,
        vol.Required("label"): str,
    }
)
@websocket_api.async_response
async def ws_set_entity_label(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return

    entity_id = _normalize_entity_label_entity_id(msg["entity_id"])
    if not entity_id or "." not in entity_id:
        connection.send_error(msg["id"], "invalid_entity_id", "That is not a valid Home Assistant entity.")
        return

    locale_tag = _normalize_entity_label_locale(msg["locale_tag"])
    if len(locale_tag) > 16:
        connection.send_error(msg["id"], "invalid_locale_tag", "The language code can be at most 16 characters.")
        return

    label = str(msg["label"] or "").strip()
    if len(label) > 128:
        connection.send_error(msg["id"], "invalid_label", "The name can be at most 128 characters.")
        return

    payload = await _load_entity_labels_payload(hass)
    home_instance_id = await _resolve_labels_home_instance_id(hass)
    _set_entity_label_value(
        payload,
        home_instance_id=home_instance_id,
        entity_id=entity_id,
        locale_tag=locale_tag,
        label=label,
    )
    store: Store = hass.data[DOMAIN]["entity_labels_store"]
    await store.async_save(payload)
    connection.send_result(
        msg["id"],
        {
            "status": "success",
            "entity_id": entity_id,
            "locale_tag": locale_tag,
            "label": label,
            "home_instance_id": home_instance_id,
        },
    )
