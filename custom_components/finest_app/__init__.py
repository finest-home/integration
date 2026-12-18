from homeassistant.components.http import HomeAssistantView, StaticPathConfig
from homeassistant.components import websocket_api
from homeassistant.components.person import CONF_DEVICE_TRACKERS, async_create_person
from homeassistant.components.person.const import DATA_PERSON
from homeassistant.const import CONF_ID, CONF_NAME, CONF_LATITUDE, CONF_LONGITUDE, CONF_RADIUS, CONF_ICON
from homeassistant.const import Platform
from homeassistant.core import callback
from homeassistant.auth.providers.homeassistant import InvalidUser, InvalidUsername
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers.storage import Store
from homeassistant.helpers.service import (
    async_register_admin_service,
    async_set_service_schema,
)
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.instance_id import async_get as async_get_instance_id

import voluptuous as vol
import asyncio
import base64
import hashlib
import json
import logging
import time
import copy
import secrets
import string
import os
import re
from pathlib import Path

from . import dashboard_storage as fds
from . import sync_group_storage as fsg
from . import config_storage as fcfg
from . import install_mode as finstall
from . import entity_photos_storage as feps
from . import qr_payload as qr_payload
from . import translation_preview as tprev
from . import device_nomenclature as dn
from . import owner_ha_proxy as ohp
from . import owner_resident_storage as ors
from . import location_visibility as flocvis
from .allowlist import (
    CONF_HELPERS_VISIBLE_ALLOWLIST,
    CONF_RELATED_AUTOMATIONS_EXCLUDELIST,
    CONF_RELATED_ENABLED_DEVICE_IDS,
    CONF_RELATED_ENTITIES_ALLOWLIST,
    CONF_RELATED_MANUAL_ENTITY_IDS,
    _finest_own_dashboard_entity_ids,
    _merged_related_entities_allowlist,
    _normalize_helper_entity_ids,
    _normalize_related_automation_ids,
    _normalize_related_device_ids,
    _normalize_related_entity_ids,
)
from .ws_common import (
    _norm_username,
    _normalize_invite_username,
    _is_guest_person_entity_id,
    _is_guest_username,
    _norm_loose_id,
    _alnum_slug,
    _username_variants,
    _user_login_candidates,
    _session_identity_candidates,
    _person_id_in_co_owner_list,
    _require_ha_admin,
)
from .ws_auth import (
    _session_own_names,
    FINEST_CLIENT_IDS,
    _load_config_store,
    _preferred_storage_key_for_username_identifier,
    _str_url,
    _ha_core_urls,
    _nestfi_access_snapshot,
    _resolve_qr_urls,
    _main_owner_person_ids,
    _get_ha_user_for_username,
    _get_global_entry,
    _first_finest_config_entry,
    _first_finest_options,
    _update_options_fields,
    _normalize_usernames,
    _person_entity_id_for_username,
    _owner_usernames_from_data,
    _co_owner_usernames_from_data,
    _username_matches_configured_owner_lists,
    _storage_keys_for_person_entity_id,
    _canonical_storage_key_for_person,
    _owner_person_ids_from_data,
    _co_owner_person_ids_from_data,
    _person_id_is_main_owner,
    _person_id_is_co_owner_only,
    _session_is_main_owner,
    _authorize_owner_target_or_error,
    _target_owner_roles,
    _login_ids_match,
    _derived_slot_username,
    _find_slot_storage_key_for_session,
    _get_user_entry,
    _person_entity_id_aliases_for_storage_row,
    _person_entity_id_matches_storage_row,
    _resolved_person_entity_id_for_storage_row,
    _resolve_person_entity_for_session_user,
    _find_guest_slot_person_id_for_session,
    _mint_finest_session_tokens,
    _authorize_session_user_or_error,
    _authorize_owner_or_error,
    _resolve_scene_creator_slug_for_session,
    _authorize_scene_upsert_or_error,
    _authorize_qr_manager,
    _authorize_co_owner_access_management_or_error,
    OWNER_REQUIRED_CODE,
    OWNER_REQUIRED_MESSAGE,
    OWNER_EXISTS_CODE,
    OWNER_EXISTS_MESSAGE,
    ONE_OWNER_CODE,
    ONE_OWNER_MESSAGE,
    one_owner_split,
    _home_has_owner,
    _owner_seed_key_for_session,
)
from .owner_setup import async_owner_candidates
from .session_storage import (
    _ASSETLINKS_CHECKED,
    ANDROID_ASSETLINKS_CHECK_TIMEOUT_SEC,
    _EXPIRY_PURGE_DELAY_SECONDS,
    _GUEST_STORAGE_FIELDS,
    _ANDROID_ORIGIN_WARNED,
    _username_is_configured_owner_or_co_owner,
    _resolve_user_storage_key_and_entry,
    _is_provisioned_invite_row,
    _user_may_forge_token,
    _persist_config_store,
    _slot_bool_key,
    _eligible_people_shown_on_map,
    _sanitize_people_shown_on_map,
    _webauthn_rp_context,
    _webauthn_registration_salt,
    _warn_once_on_empty_android_origins,
    _passkey_home_label_for_enroll,
    _group_person_ids,
    _set_group_person_ids,
    FINEST_GUESTS_GROUP,
    FINEST_RESIDENTS_GROUP,
    _invite_slot_people_groups_from_storage,
    _group_state_exists,
    _sync_invite_slot_people_groups,
    _privileged_owner_person_ids,
    _passkey_policy_error,
    _log_passkey_environment_error,
    _passkey_rate_limit_block,
    _qr_has_pending_uses,
    _consume_qr_use_if_needed,
    _new_finest_user_storage_row,
    _read_guest_settings_for_username,
    _write_guest_settings_for_username,
    _guest_slot_defaults,
    _normalize_guest_slot,
    _slot_qr_security_active,
    _guest_slot_is_expired,
    _invalidation_ack_matches_user,
    _clear_user_session_mailbox,
)
from .ws_zones import (
    ws_create_zone,
    ws_delete_zone,
)
from .ws_setup import (
    ws_get_setup_devices,
    ws_set_devices_shown,
)
from . import alarm_runtime as falarmrt
from . import doorbell as fdoorbell
from . import doorbell_runtime as fdoorbellrt
from . import permissions as fperm
from . import push_payload as fpushpayload
from . import push_session as fpushsession
from . import presence_engine as fpresence
from . import snapshot_access as fsnapshotaccess
from . import system_automations as fsysauto
from . import member_access as fmember
from . import automation_scope as fautoscope
from . import ws_alarm as fws_alarm
from . import ws_family_calendar as fws_calendar
from . import ws_permissions as fws_perms
from . import ws_system_automations as fws_sysauto
from .ws_scheduled_toggles import (
    ws_list_scheduled_toggles,
    ws_set_scheduled_toggle,
    ws_cancel_scheduled_toggle,
    ws_subscribe_scheduled_toggles,
)
from .ws_backups import (
    ws_list_dashboard_backups,
    ws_get_config_backup_cloud_policy,
    ws_list_config_backups,
    ws_get_config_backup_diff,
    ws_restore_config_backup,
    ws_save_config_backup_settings,
    ws_create_config_backup,
    ws_delete_config_backup,
)
from .ws_push import (
    ws_list_household_push_targets,
)
from .ws_voice import (
    ws_get_voice_settings,
    ws_get_voice_status,
    ws_save_voice_settings,
    ws_subscribe_voice_settings,
)
from .ws_nestfi import (
    ws_get_webrtc_turn_settings,
    ws_save_webrtc_turn_settings,
    ws_get_nestfi_access,
    ws_ensure_nestfi_addons,
    ws_refetch_nestfi_access,
    ws_start_nestfi_addon,
    ws_save_nestfi_android_certs,
)
from .ws_entity_labels_photos import (
    ws_ensure_category,
    ws_update_entity_categories,
    ws_upload_image,
    ws_get_entity_labels,
    ws_get_entity_photos,
    ws_set_entity_photo,
    ws_remove_entity_photo,
    ws_set_entity_label,
    # Re-imported for the three translation-catalog handlers still defined
    # below, which share this label-storage layer -- see ws_entity_labels_photos.py's
    # module docstring for why they couldn't move here too.
    _entity_labels_for_home,
    _load_entity_labels_payload,
    _normalize_entity_label_entity_id,
    _normalize_entity_label_locale,
    _resolve_labels_home_instance_id,
    _set_entity_label_value,
)
from .ws_automations_scenes import (
    ws_get_automation_config,
    ws_upsert_automation_notification_config,
    ws_get_automation_notification_config,
    ws_list_automation_notification_configs,
    ws_list_notification_sounds_in_use,
    ws_subscribe_notification_sounds,
    ws_list_wizard_automation_entity_ids,
    ws_delete_automation_notification_config,
    ws_get_scene_config,
    ws_list_scene_configs,
    ws_delete_scene_config,
    ws_delete_automation_config,
    ws_validate_automation_config,
)
from .http_views import (
    FinestInfoView,
    FinestPasskeyEnrollBeginView,
    FinestPasskeyEnrollFinishView,
    FinestPasskeyLoginBeginView,
    FinestPasskeyLoginFinishView,
    FinestAckInvalidationView,
)
from . import auth_boundaries as authz
from . import passkey_auth as pkauth
from . import nestfi_access as nestfi
from . import well_known as fwellknown
from . import dashboard_template_storage as dts
from . import backup_storage as fbackup
from . import scene_bootstrap
from . import ws_auth as fws_auth
from . import scheduled_toggle_storage as sched
from . import automation_notification_storage as anotif
from . import push_quota_storage as pushquota
from . import local_push_delivery as localpush
from . import stats_cloud as fstatscloud
from . import cloud_services as fcloud
from . import remote_tunnel as fremote
from . import camera_relay as fcamrelay
from . import camera_clip_stream as fclipstream
from . import camera_recordings as fcamrec
from . import ha_changes as fhachanges
from . import capabilities as fcapabilities
from . import relay_client as frelay
from . import push_route as fpushroute
from . import push_e2e as fpushe2e
from . import home_identity as fhomeid
from . import build_fingerprint as fbuild
from . import related_device_config as rdc

DOMAIN = "finest_app"

#: Entity platforms this integration owns. TTS came first; BINARY_SENSOR
#: carries system-automation state (appliance cycles) that a household needs to
#: *see* and that the recorder needs to keep; CALENDAR is the family calendar
#: as ``calendar.finest_family`` (present only when the owner lets Home
#: Assistant show it, see calendar.py) -- everything else the integration
#: exposes goes over the websocket surface rather than as entities.
PLATFORMS = [Platform.TTS, Platform.BINARY_SENSOR, Platform.SWITCH, Platform.CALENDAR]
_LOGGER = logging.getLogger(__name__)

#: Plain-language reasons a sign-in QR code cannot be created for an account.
_PASSKEY_POLICY_TEXT = {
    "no_invite": "This account has no Finest invitation.",
    OWNER_REQUIRED_CODE: OWNER_REQUIRED_MESSAGE,
    "account_revoked": "This account's access was removed.",
    "invitation_expired": "This invitation has expired.",
    "account_paused": "This account is paused.",
}


def _send_owner_required_if_ownerless(hass, connection, msg, data: dict) -> bool:
    """Refuse a command that brings someone in while the home has no owner.

    Inviting, linking a phone and minting sign-in QRs all wait for an owner
    (chosen when the integration is added, or on the panel's Home tab).
    Returns True when the error was sent and the caller must stop.
    """
    if _home_has_owner(data, hass):
        return False
    connection.send_error(msg["id"], OWNER_REQUIRED_CODE, OWNER_REQUIRED_MESSAGE)
    return True


def _no_invite_error(hass, data: dict) -> tuple[str, str]:
    """The error for a Home Assistant account Finest does not know."""
    if not _home_has_owner(data, hass):
        return OWNER_REQUIRED_CODE, OWNER_REQUIRED_MESSAGE
    return "no_invite", "This Home Assistant account has no Finest invitation."


ENTITY_LABELS_STORE_VERSION = 1
# `tabEntities` is keyed by tab id; see `dashboard_storage` for the shape and
# for why the old numeric slots are still carried alongside.
# Persist under `.storage/finest/` (Store `key` may contain "/" — HA creates the subdir).
STORAGE_SUBDIR_FINEST = "finest"
STORAGE_KEY_CONFIG = fcfg.STORAGE_KEY_CONFIG
STORAGE_KEY_PUSH_TOKENS = f"{STORAGE_SUBDIR_FINEST}/push"
STORAGE_KEY_ENTITY_LABELS = f"{STORAGE_SUBDIR_FINEST}/entity_labels"
STORAGE_KEY_ENTITY_PHOTOS = feps.STORAGE_KEY_ENTITY_PHOTOS

CONF_LAN_SSIDS = "lan_ssids"
CONF_HOME_LABEL = "home_label"
CONF_OWNER_USERNAMES = "owner_usernames"
CONF_CO_OWNER_USERNAMES = "co_owner_usernames"
CONF_RESIDENT_LOCATION_SHARING_ENABLED = "resident_location_sharing_enabled"
# Per-home opt-in for the bundled alarm engine (see alarm_engine.py). Default
# off: flipping it in the admin panel plants Alarmo and restarts the appliance.
CONF_ALARM_ENGINE_ENABLED = "alarm_engine_enabled"
# One-shot "hold off the next presence auto-arm" — set by a member through
# finest_app/alarm_skip_next, consumed and cleared by the auto-away runtime.
CONF_ALARM_SKIP_NEXT = "alarm_skip_next_arm"
# Owner-configured trip responses: rules mapping a trip cause (device class
# or specific sensor) to allowlisted targets, executed with domain-safe
# actions only (leak → close the valve). See alarm_engine/alarm_runtime.
CONF_ALARM_RESPONSES = "alarm_responses"
CONF_RELATED_PRIMARY_ENTITY_BY_DEVICE_ID = (
    rdc.CONF_RELATED_PRIMARY_ENTITY_BY_DEVICE_ID
)
CONF_DASHBOARD_TEMPLATE = dts.CONF_DASHBOARD_TEMPLATE
CONF_DASHBOARD_TEMPLATE_UPDATED_AT = dts.CONF_DASHBOARD_TEMPLATE_UPDATED_AT
CONF_CONFIG_STORAGE_VERSION = fcfg.CONF_CONFIG_STORAGE_VERSION
CONFIG_STORAGE_VERSION = fcfg.CONFIG_STORAGE_VERSION

_VIEW_OTHERS_KEY = "view_others_location_history"
_SHARE_SELF_KEY = "share_self_location_history"
_SHARE_SELF_LIVE_KEY = "share_self_live_location"
_PEOPLE_SHOWN_KEY = "people_shown_on_map"


def _ensure_privileged_storage_row(data: dict, storage_key: str, *, hass) -> bool:
    """Ensure owner/co-owner rows carry persisted resident slot fields."""
    sk = _norm_username(storage_key)
    if not sk or not _username_is_configured_owner_or_co_owner(data, hass, sk):
        return False
    entry = data.get(sk)
    if not isinstance(entry, dict):
        data[sk] = _new_finest_user_storage_row(privileged=True)
        return True
    changed = ors.persist_resident_slot_fields(entry)
    if sk in {_norm_username(u) for u in _owner_usernames_from_data(data, hass)}:
        # The owner cannot be paused, and no command gives them access back:
        # a pause or an end date from before they were the owner goes.
        for key, value in (
            ("revoked", False),
            ("account_on_hold", False),
            ("hold_reason", ""),
            ("expires_at", None),
        ):
            if entry.get(key):
                entry[key] = value
                changed = True
    if changed:
        data[sk] = entry
    return changed


def _apply_view_others_from_msg(
    slot: dict, msg: dict, *, default_if_missing: bool | None = None
) -> None:
    if _VIEW_OTHERS_KEY in msg:
        slot[_VIEW_OTHERS_KEY] = bool(msg[_VIEW_OTHERS_KEY])
    elif default_if_missing is not None:
        slot[_VIEW_OTHERS_KEY] = default_if_missing


def _apply_people_shown_from_msg(slot: dict, msg: dict) -> None:
    if _PEOPLE_SHOWN_KEY in msg:
        slot[_PEOPLE_SHOWN_KEY] = msg[_PEOPLE_SHOWN_KEY]


def _normalize_tab_entities_map(te) -> dict:
    """Tab grids keyed by tab id, legacy numeric slots included."""
    return fds.normalize_tab_entities_map(te)


_TAB_ENTITY_EXTRA_KEYS = (
    "alarmArmStates",
    "alarmArmStateOrder",
    "alwaysPlayStream",
    "alwaysPlayAudio",
)


def _merge_tab_entities_extras(existing_te, incoming_te):
    """Keep per-entity alarm/camera prefs when incoming layout entries omit them."""
    if not isinstance(existing_te, dict) or not isinstance(incoming_te, dict):
        return incoming_te
    out = copy.deepcopy(incoming_te)
    for tab_key, incoming_list in out.items():
        if not isinstance(incoming_list, list):
            continue
        existing_list = existing_te.get(tab_key)
        if not isinstance(existing_list, list):
            continue
        existing_by_id: dict[str, dict] = {}
        for ent in existing_list:
            if not isinstance(ent, dict):
                continue
            eid = str(ent.get("entityId") or "").strip()
            if eid:
                existing_by_id[eid] = ent
        merged_list = []
        for ent in incoming_list:
            if not isinstance(ent, dict):
                merged_list.append(ent)
                continue
            eid = str(ent.get("entityId") or "").strip()
            ex = existing_by_id.get(eid)
            if not ex:
                merged_list.append(ent)
                continue
            merged = copy.deepcopy(ent)
            for key in _TAB_ENTITY_EXTRA_KEYS:
                if key not in merged and key in ex:
                    merged[key] = copy.deepcopy(ex[key])
            merged_list.append(merged)
        out[tab_key] = merged_list
    return out


def _normalize_config_tab_entities(cfg: dict) -> None:
    if not isinstance(cfg, dict):
        return
    cfg["tabEntities"] = _normalize_tab_entities_map(cfg.get("tabEntities"))
    pd = cfg.get("perDevice")
    if isinstance(pd, dict):
        for slot in pd.values():
            if isinstance(slot, dict) and "tabEntities" in slot:
                slot["tabEntities"] = _normalize_tab_entities_map(
                    slot.get("tabEntities")
                )


# Stored under config["perDevice"][device_id], merged onto the flat `config` in get_config.
# One list, in `dashboard_storage`. It was duplicated here, which is how the
# two ended up needing to be changed together to add a key.
_DASHBOARD_LAYOUT_ROOT_KEYS = fds._DASHBOARD_LAYOUT_ROOT_KEYS
_RESTORE_PROMPT_KEYS = frozenset({"restorePromptDone", "restoreEnabled"})
# Merged onto root config for the active device (client sees membership in a layout sync group).
_DASHBOARD_LAYOUT_SYNC_KEYS = frozenset({"dashboardSyncGroupId"})

# True per-device-only dashboard keys (none today). Kept for symmetry in merge/reconcile.
_PER_DEVICE_DASHBOARD_PREFERENCE_KEYS = frozenset()

# Dashboard grid keys shared with a sync group; theme and tab arrangement stay
# on each device's own slot (see `dashboard_storage.PER_DEVICE_LAYOUT_KEYS`).
_SHARED_LAYOUT_KEYS = frozenset(
    k
    for k in _DASHBOARD_LAYOUT_ROOT_KEYS
    if k not in fds.PER_DEVICE_LAYOUT_KEYS
) | frozenset({"dashboardLayoutUpdatedAt"})


def _layout_updated_at_from_slot(slot: dict) -> float:
    """Return layout revision time for conflict checks (0 when unset / legacy)."""
    if not isinstance(slot, dict):
        return 0.0
    raw = slot.get("dashboardLayoutUpdatedAt")
    if isinstance(raw, (int, float)) and float(raw) > 0:
        return float(raw)
    return 0.0


def _dashboard_revision(entry: dict, device_id: str) -> str:
    """Names the dashboard layout this device has now, "" when it has none.

    Of the layout, not of a time: the app stamped every save with the present, so
    the check on the stamp below could not see that a tablet was saving a layout
    from before another device's change (APPG-2).
    """
    # Hydrated: a device in a sync group stores only which group it is in.
    return _layout_revision(_load_merged_config(entry)["perDevice"], device_id)


def _layout_revision(per_device: dict, device_id: str) -> str:
    bundle = _layout_bundle_from_device(per_device, device_id)
    # Not part of the arrangement: the map saves its own switch without the
    # layout, and the next change to a tile was then refused as out of date.
    for key in ("dashboardLayoutUpdatedAt", "mapCombineNearbyPins"):
        bundle.pop(key, None)
    if not _bundle_has_layout(bundle):
        return ""
    raw = json.dumps(bundle, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _keep_stored_layout(entry: dict, merged_cfg: dict, device_id: str) -> None:
    """Put this device's stored layout back into a save made on an older one."""
    stored = _load_merged_config(entry)["perDevice"].get(device_id)
    slot = merged_cfg["perDevice"].get(device_id)
    if not isinstance(stored, dict) or not isinstance(slot, dict):
        return
    for key in _SHARED_LAYOUT_KEYS:
        if key in stored:
            slot[key] = copy.deepcopy(stored[key])
        else:
            slot.pop(key, None)


def _max_layout_updated_at_in_sync_group(entry: dict, gid: str) -> float:
    root = _dashboard_layout_root(entry)
    sg = root.get("syncGroups") if isinstance(root.get("syncGroups"), dict) else {}
    return fsg.max_layout_updated_at_for_group(sg, gid)


def _resolve_stale_sync_group_layout_save(
    entry: dict, merged_cfg: dict, device_id: str
) -> bool:
    """Reject a stale layout write when older than the shared sync-group blob."""
    dev = str(device_id or "").strip()
    if not dev:
        return False
    pd = merged_cfg.get("perDevice")
    if not isinstance(pd, dict):
        return False
    slot = pd.get(dev)
    if not isinstance(slot, dict):
        return False
    gid = str(slot.get("dashboardSyncGroupId") or "").strip()
    if not gid:
        return False
    if not _bundle_has_layout(_layout_bundle_from_device(pd, dev)):
        return False
    max_ts = _max_layout_updated_at_in_sync_group(entry, gid)
    if max_ts <= 0:
        return False
    incoming_ts = _layout_updated_at_from_slot(slot)
    if incoming_ts >= max_ts - 0.001:
        return False
    root = _dashboard_layout_root(entry)
    sg = root.get("syncGroups") if isinstance(root.get("syncGroups"), dict) else {}
    install_pd = root.get("perDevice") if isinstance(root.get("perDevice"), dict) else {}
    bundle = fsg.shared_layout_for_device(install_pd, sg, dev)
    if not _bundle_has_layout(bundle):
        return False
    _apply_shared_layout_bundle_to_slot(slot, bundle, gid=gid)
    pd[dev] = slot
    merged_cfg["perDevice"] = pd
    return True


def _apply_shared_layout_bundle_to_slot(
    slot: dict, bundle: dict, *, gid: str | None = None
) -> None:
    if not isinstance(slot, dict) or not isinstance(bundle, dict):
        return
    preserved = {
        k: copy.deepcopy(slot[k])
        for k in _DASHBOARD_SYNC_PRESERVE_KEYS
        if k in slot
    }
    if "themeIndex" in slot:
        preserved["themeIndex"] = copy.deepcopy(slot["themeIndex"])
    old_te = (
        copy.deepcopy(slot.get("tabEntities"))
        if isinstance(slot.get("tabEntities"), dict)
        else None
    )
    for k in _SHARED_LAYOUT_KEYS:
        slot.pop(k, None)
    for k, v in bundle.items():
        slot[k] = copy.deepcopy(v)
    slot.update(preserved)
    if gid:
        slot["dashboardSyncGroupId"] = gid
    if "tabEntities" in slot:
        slot["tabEntities"] = _normalize_tab_entities_map(slot.get("tabEntities"))
        if isinstance(old_te, dict):
            slot["tabEntities"] = _merge_tab_entities_extras(old_te, slot["tabEntities"])


# Keys that trigger sync-group propagation / stale checks (prefs like mapCombine excluded).
_LAYOUT_PROPAGATION_KEYS = _SHARED_LAYOUT_KEYS - frozenset(
    {"mapCombineNearbyPins", "dashboardLayoutUpdatedAt"}
)


def _incoming_payload_touched_layout(
    incoming_slot: dict | None, layout_from_top: dict
) -> bool:
    if isinstance(incoming_slot, dict):
        for k in _LAYOUT_PROPAGATION_KEYS:
            if k in incoming_slot:
                return True
        raw_ts = incoming_slot.get("dashboardLayoutUpdatedAt")
        if isinstance(raw_ts, (int, float)) and float(raw_ts) > 0:
            return True
    if isinstance(layout_from_top, dict):
        for k in _LAYOUT_PROPAGATION_KEYS:
            if k in layout_from_top:
                return True
    return False


def _peer_dashboard_has_layout(slot: dict) -> bool:
    return _slot_has_own_layout_data(slot)


def _layout_bundle_from_device(pd: dict, dev_id: str) -> dict:
    """Layout keys for a device — always from its perDevice slot."""
    if not isinstance(pd, dict):
        return {}
    slot = pd.get(dev_id)
    if not isinstance(slot, dict):
        slot = {}
    out: dict = {}
    for k in _SHARED_LAYOUT_KEYS:
        if k in slot:
            out[k] = copy.deepcopy(slot[k])
    return out


def _bundle_has_layout(bundle: dict) -> bool:
    if not bundle:
        return False
    te = bundle.get("tabEntities")
    if isinstance(te, dict):
        for lst in te.values():
            if isinstance(lst, list) and len(lst) > 0:
                return True
    ho = bundle.get("homeAreaOrder")
    return isinstance(ho, list) and len(ho) > 0


def _slot_has_own_layout_data(slot: dict) -> bool:
    if not isinstance(slot, dict):
        return False
    te = slot.get("tabEntities")
    if isinstance(te, dict):
        for lst in te.values():
            if isinstance(lst, list) and len(lst) > 0:
                return True
    ho = slot.get("homeAreaOrder")
    return isinstance(ho, list) and len(ho) > 0


# After push unregister, keep layout + sync group until this elapses (then row is removed).
LAYOUT_SYNC_PUSH_DISCONNECT_GRACE_SEC = 30 * 24 * 3600


def _remove_dashboard_per_device_install(entry: dict, device_id: str) -> bool:
    """Drop ``perDevice[device_id]`` from prefs + layout stores and reconcile sync groups."""
    dev = str(device_id or "").strip()
    if not dev:
        return False
    merged_cfg = _load_merged_config(entry)
    pd = merged_cfg.get("perDevice")
    if not isinstance(pd, dict) or dev not in pd:
        return False
    dissolved_gid = ""
    _sl = pd.get(dev)
    if isinstance(_sl, dict):
        dissolved_gid = str(_sl.get("dashboardSyncGroupId") or "").strip()
    pd.pop(dev, None)
    merged_cfg["perDevice"] = pd
    _reconcile_shared_dashboard_storage(merged_cfg)
    _normalize_config_tab_entities(merged_cfg)
    _store_merged_config(entry, merged_cfg)
    if dissolved_gid:
        _maybe_dissolve_empty_dashboard_sync_group(entry, dissolved_gid)
    return True


def _drop_all_dashboard_installs_keep_grids(entry: dict) -> bool:
    """Remove every ``perDevice`` row; keep shared blobs (emptiedAt / 30-day prune)."""
    merged = _load_merged_config(entry)
    merged["perDevice"] = {}
    _store_merged_config(entry, merged)
    return True


def _mark_layout_sync_push_disconnected(entry: dict, device_id: str) -> bool:
    dev = str(device_id or "").strip()
    if not dev:
        return False
    merged = _load_merged_config(entry)
    pd = merged.setdefault("perDevice", {})
    slot = pd.get(dev)
    if not isinstance(slot, dict):
        slot = {}
    slot["layoutSyncPushDisconnectedAt"] = time.time()
    pd[dev] = slot
    merged["perDevice"] = pd
    _store_merged_config(entry, merged)
    return True


def _strip_dashboard_layout_from_root(cfg: dict) -> bool:
    """Remove household-root dashboard keys and sync metadata; return True if anything removed."""
    if not isinstance(cfg, dict):
        return False
    changed = False
    for k in _DASHBOARD_LAYOUT_ROOT_KEYS | _RESTORE_PROMPT_KEYS:
        if cfg.pop(k, None) is not None:
            changed = True
    for k in _PER_DEVICE_DASHBOARD_PREFERENCE_KEYS:
        if cfg.pop(k, None) is not None:
            changed = True
    for k in _DASHBOARD_LAYOUT_SYNC_KEYS:
        if cfg.pop(k, None) is not None:
            changed = True
    if cfg.pop("dashboardSyncGroupId", None) is not None:
        changed = True
    return changed


def _reconcile_shared_dashboard_storage(merged_cfg: dict) -> bool:
    """Strip dashboard layout keys accidentally stored on the household config root."""
    return _strip_dashboard_layout_from_root(merged_cfg)


def _ensure_dashboard_sync_group_on_device_slot(merged: dict, dev_id: str) -> bool:
    """Assign a solo ``dashboardSyncGroupId`` when this install's slot has none.

    The mobile app normally sets this during onboarding, but it can be skipped when
    ``restorePromptDone`` is true at the merged config root while the current device
    row is still empty — then the user lands in the app without a sync group.
    """
    dev = str(dev_id or "").strip()
    if not dev or not isinstance(merged, dict):
        return False
    pd = merged.setdefault("perDevice", {})
    if not isinstance(pd, dict):
        return False
    slot = pd.get(dev)
    if not isinstance(slot, dict):
        slot = {}
        pd[dev] = slot
    if str(slot.get("dashboardSyncGroupId") or "").strip():
        return False
    slot["dashboardSyncGroupId"] = secrets.token_hex(8)
    pd[dev] = slot
    merged["perDevice"] = pd
    return True


def _effective_layout_snapshot_for_device(
    cfg: dict, pd: dict, dev_id: str
) -> dict:
    if not isinstance(cfg, dict) or not isinstance(pd, dict):
        return {}
    bundle = _layout_bundle_from_device(pd, dev_id)
    out: dict = {k: copy.deepcopy(v) for k, v in bundle.items()}
    slot = pd.get(dev_id)
    if isinstance(slot, dict) and "themeIndex" in slot:
        out["themeIndex"] = copy.deepcopy(slot["themeIndex"])
    elif isinstance(cfg.get("themeIndex"), int):
        out["themeIndex"] = copy.deepcopy(cfg["themeIndex"])
    if isinstance(slot, dict):
        for k in _PER_DEVICE_DASHBOARD_PREFERENCE_KEYS:
            if k in slot:
                out[k] = copy.deepcopy(slot[k])
    if "tabEntities" in out:
        out["tabEntities"] = _normalize_tab_entities_map(out.get("tabEntities"))
    return out


def _apply_debug_layout_snapshot_to_device(
    cfg: dict, pd: dict, device_id: str, snapshot: dict
) -> bool:
    if not isinstance(cfg, dict) or not isinstance(pd, dict):
        return False
    if not isinstance(snapshot, dict) or not _bundle_has_layout(snapshot):
        return False
    slot = pd.get(device_id)
    if not isinstance(slot, dict):
        slot = {}
        pd[device_id] = slot
    preserve_keys = (
        "hapticsEnabled",
        "notificationsEnabled",
        "haMobileRegistrationDeviceId",
        "restorePromptDone",
        "restoreEnabled",
        "dashboardSyncGroupId",
    )
    preserved = {k: copy.deepcopy(slot[k]) for k in preserve_keys if k in slot}
    for k in _SHARED_LAYOUT_KEYS:
        slot.pop(k, None)
    slot.pop("themeIndex", None)
    for k, v in snapshot.items():
        if k in _SHARED_LAYOUT_KEYS or k == "themeIndex":
            slot[k] = copy.deepcopy(v)
    slot.pop("layoutDebugSavedAt", None)
    slot.pop("layoutDebugLabel", None)
    slot.update(preserved)
    slot["tabEntities"] = _normalize_tab_entities_map(slot.get("tabEntities"))
    return True


_HEX_DEVICE_LABEL = re.compile(r"^[0-9a-fA-F]+$")


def _label_looks_like_device_id_fallback(label: str, device_id: str) -> bool:
    """True when [label] is empty or was generated from [device_id] (legacy meta)."""
    lab = str(label or "").strip()
    did = str(device_id or "").strip()
    if not did:
        return not bool(lab)
    if not lab:
        return True
    if lab == did:
        return True
    if lab.endswith("…") or lab.endswith("..."):
        prefix = lab.rstrip("….")
        if (
            prefix
            and _HEX_DEVICE_LABEL.fullmatch(prefix)
            and did.lower().startswith(prefix.lower())
        ):
            return True
    if (
        len(lab) <= 8
        and _HEX_DEVICE_LABEL.fullmatch(lab)
        and did.lower().startswith(lab.lower())
    ):
        return True
    return False


def _push_devices_for_login(
    hass, ws_user, preferred_username: str = ""
) -> list[dict]:
    """All push enrollments for the signed-in account (every login username variant)."""
    tokens = hass.data.get(DOMAIN, {}).get("push_tokens", {}) or {}
    targets: set[str] = set()
    for cand in _user_login_candidates(ws_user, preferred_username):
        norm = _norm_username(cand)
        if norm:
            targets.add(norm)
    if not targets:
        return []
    seen: set[str] = set()
    out: list[dict] = []
    for info in tokens.values():
        if not isinstance(info, dict):
            continue
        if _norm_username(str(info.get("username") or "")) not in targets:
            continue
        did = str(info.get("device_id") or "").strip()
        if not did or did in seen:
            continue
        seen.add(did)
        out.append(
            {
                "device_id": did,
                "device_name": str(info.get("device_name") or ""),
                "platform": str(info.get("platform") or ""),
                "push_display_name": str(info.get("push_display_name") or ""),
                "ha_registration_device_id": str(
                    info.get("ha_registration_device_id") or ""
                ),
                "last_seen_at": info.get("last_seen_at"),
                "has_push_token": _has_push_target(info),
                **_push_quota_fields(hass, did),
            }
        )
    out.sort(key=lambda d: float(d.get("last_seen_at") or 0), reverse=True)
    return out


def _push_device_display_info_for_username(hass, username: str) -> dict[str, dict]:
    """Map lowercase ``device_id`` → push enrollment display fields."""
    out: dict[str, dict] = {}
    for row in _push_devices_for_username(hass, username):
        if not isinstance(row, dict):
            continue
        did = str(row.get("device_id") or "").strip()
        if not did:
            continue
        name = str(row.get("device_name") or "").strip()
        if not name:
            name = str(row.get("push_display_name") or "").strip()
        platform = str(row.get("platform") or "").strip().lower()
        out[did.lower()] = {
            "device_name": name,
            "platform": platform,
            "ha_registration_device_id": str(
                row.get("ha_registration_device_id") or ""
            ),
        }
    return out


def _push_device_display_info_for_login(
    hass, ws_user, preferred_username: str = ""
) -> dict[str, dict]:
    """Push display fields for every username variant on the signed-in account."""
    out: dict[str, dict] = {}
    for row in _push_devices_for_login(hass, ws_user, preferred_username):
        did = str(row.get("device_id") or "").strip()
        if not did:
            continue
        name = str(row.get("device_name") or "").strip()
        if not name:
            name = str(row.get("push_display_name") or "").strip()
        platform = str(row.get("platform") or "").strip().lower()
        out[did.lower()] = {
            "device_name": name,
            "platform": platform,
            "ha_registration_device_id": str(
                row.get("ha_registration_device_id") or ""
            ),
        }
    return out


def _infer_ha_registration_id_for_push_name(
    push_name: str, registration_labels: dict[str, str]
) -> str:
    """When push row lacks stored HA reg id, match a unique mobile_app tracker label."""
    name = str(push_name or "").strip()
    if not name or not isinstance(registration_labels, dict):
        return ""
    lower_name = name.lower()
    exact = [
        rid
        for rid, lab in registration_labels.items()
        if str(lab or "").strip().lower() == lower_name
    ]
    if len(exact) == 1:
        return str(exact[0] or "").strip()
    suffix = f" {name}"
    ends = [
        rid
        for rid, lab in registration_labels.items()
        if str(lab or "").strip().endswith(suffix)
        or str(lab or "").strip().lower() == lower_name
    ]
    if len(ends) == 1:
        return str(ends[0] or "").strip()
    return ""


def _ha_registration_id_for_install_slot(
    install_id: str,
    slot: dict,
    push_info: dict[str, dict] | None,
    *,
    registration_labels: dict[str, str] | None = None,
) -> str:
    did = str(install_id or "").strip()
    if not isinstance(slot, dict):
        slot = {}
    ha = str(slot.get("haMobileRegistrationDeviceId") or "").strip()
    if ha:
        return ha
    info = (push_info or {}).get(did.lower()) if isinstance(push_info, dict) else None
    if isinstance(info, dict):
        stored = str(info.get("ha_registration_device_id") or "").strip()
        if stored:
            return stored
        if isinstance(registration_labels, dict):
            inferred = _infer_ha_registration_id_for_push_name(
                str(info.get("device_name") or ""),
                registration_labels,
            )
            if inferred:
                return inferred
    return ""


def _push_device_labels_for_username(hass, username: str) -> dict[str, str]:
    """Map Finest ``device_id`` (any case) → human-readable name from push enrollment."""
    labels: dict[str, str] = {}
    for did, info in _push_device_display_info_for_username(hass, username).items():
        name = str((info or {}).get("device_name") or "").strip()
        if name:
            labels[did] = name
    return labels


def _push_device_labels_for_login(
    hass, ws_user, preferred_username: str = ""
) -> dict[str, str]:
    labels: dict[str, str] = {}
    for did, info in _push_device_display_info_for_login(
        hass, ws_user, preferred_username
    ).items():
        name = str((info or {}).get("device_name") or "").strip()
        if name:
            labels[did] = name
    return labels


def _platform_display_label(platform: str) -> str:
    plat = str(platform or "").strip().lower()
    if plat == "ios":
        return "iOS device"
    if plat == "android":
        return "Android device"
    if plat == "web":
        return "Web device"
    return ""


def _mobile_app_tracker_labels_by_registration(hass) -> dict[str, str]:
    """HA entity registry ``unique_id`` (mobile_app JSON device_id) → tracker name."""
    reg = er.async_get(hass)
    out: dict[str, str] = {}
    for entry in reg.entities.values():
        if entry.domain != "device_tracker" or entry.platform != "mobile_app":
            continue
        uid = str(entry.unique_id or "").strip()
        if not uid:
            continue
        name = str(entry.name or entry.original_name or "").strip()
        if name:
            out[uid.lower()] = name
    return out


def _resolve_per_device_display_label(
    device_id: str,
    slot: dict,
    *,
    push_info: dict[str, dict] | None = None,
    push_labels: dict[str, str] | None = None,
    registration_labels: dict[str, str] | None = None,
) -> str:
    did = str(device_id or "").strip()
    if not did:
        return ""
    info = (push_info or {}).get(did.lower()) if isinstance(push_info, dict) else None
    if not isinstance(info, dict):
        info = {}
    push_name = str(info.get("device_name") or "").strip()
    if not push_name and isinstance(push_labels, dict):
        push_name = str(
            push_labels.get(did) or push_labels.get(did.lower()) or ""
        ).strip()

    ha_reg = _ha_registration_id_for_install_slot(
        did,
        slot,
        push_info,
        registration_labels=registration_labels,
    )
    ha_tracker_name = ""
    if ha_reg and isinstance(registration_labels, dict):
        ha_tracker_name = str(
            registration_labels.get(ha_reg.lower())
            or registration_labels.get(ha_reg)
            or ""
        ).strip()

    candidates = (
        ha_tracker_name,
        str(slot.get("layoutDebugLabel") or "").strip(),
        push_name,
        _platform_display_label(str(info.get("platform") or "")),
    )
    for cand in candidates:
        if cand and not _label_looks_like_device_id_fallback(cand, did):
            return cand
    return ""


def _backfill_per_device_ha_metadata(
    entry: dict,
    merged: dict,
    push_info: dict[str, dict] | None,
    registration_labels: dict[str, str] | None,
) -> bool:
    """Persist only ``haMobileRegistrationDeviceId`` links (not duplicate names)."""
    if not isinstance(registration_labels, dict) or not registration_labels:
        return False
    pd = merged.get("perDevice")
    if not isinstance(pd, dict):
        return False
    changed = False
    for kid, slot in pd.items():
        k = str(kid or "").strip()
        if not k or not isinstance(slot, dict):
            continue
        ha_reg = _ha_registration_id_for_install_slot(
            k,
            slot,
            push_info,
            registration_labels=registration_labels,
        )
        if not ha_reg:
            continue
        prev_reg = str(slot.get("haMobileRegistrationDeviceId") or "").strip()
        if prev_reg != ha_reg:
            slot["haMobileRegistrationDeviceId"] = ha_reg
            changed = True
    if changed:
        _store_merged_config(entry, merged)
    return changed


def _per_device_dashboard_slots_meta(
    cfg: dict,
    current_dev: str,
    *,
    push_labels: dict[str, str] | None = None,
    push_info: dict[str, dict] | None = None,
    registration_labels: dict[str, str] | None = None,
    sync_groups: dict | None = None,
) -> list[dict]:
    """One row per `config.perDevice` install — used for debug layout UI (not the legacy 5 global slots)."""
    pd = cfg.get("perDevice")
    if not isinstance(pd, dict):
        pd = {}
    cur = (current_dev or "").strip()
    gid_counts: dict[str, int] = {}
    for _kid, _slot in pd.items():
        if not isinstance(_kid, str) or not isinstance(_slot, dict):
            continue
        _g = str(_slot.get("dashboardSyncGroupId") or "").strip()
        if _g:
            gid_counts[_g] = gid_counts.get(_g, 0) + 1
    rows: list[dict] = []
    for kid, slot in pd.items():
        if not isinstance(kid, str) or not kid.strip():
            continue
        if not isinstance(slot, dict):
            slot = {}
        did = kid.strip()
        pinfo = (push_info or {}).get(did.lower()) if isinstance(push_info, dict) else {}
        if not isinstance(pinfo, dict):
            pinfo = {}
        label = _resolve_per_device_display_label(
            did,
            slot,
            push_info=push_info,
            push_labels=push_labels,
            registration_labels=registration_labels,
        )
        ha_reg = _ha_registration_id_for_install_slot(
            did,
            slot,
            push_info,
            registration_labels=registration_labels,
        )
        has_layout = _slot_has_own_layout_data(slot)
        raw_saved = slot.get("layoutDebugSavedAt")
        saved_ts: float | None
        if isinstance(raw_saved, (int, float)):
            saved_ts = float(raw_saved)
        else:
            saved_ts = None
        dbg_lab = str(slot.get("layoutDebugLabel") or "").strip()
        gid = str(slot.get("dashboardSyncGroupId") or "").strip()
        member_count = int(gid_counts.get(gid, 0)) if gid else 0
        platform = str(pinfo.get("platform") or "").strip().lower()
        rows.append(
            {
                "deviceId": did,
                "haMobileRegistrationDeviceId": ha_reg,
                "deviceLabel": label,
                "displayName": label,
                "platform": platform,
                "hasLayout": bool(has_layout),
                "isCurrentDevice": did == cur,
                "savedAt": saved_ts,
                "debugLabel": dbg_lab,
                "occupied": bool(has_layout),
                "dashboardSyncGroupId": gid,
                "syncGroupMemberCount": member_count,
            }
        )
    for vacant in fsg.vacant_sync_group_peer_rows(sync_groups or {}, set(gid_counts.keys())):
        rows.append(
            {
                **vacant,
                "haMobileRegistrationDeviceId": "",
                "platform": "",
                "savedAt": None,
                "debugLabel": "",
                "occupied": True,
            }
        )

    def _sort_key(r: dict) -> tuple:
        cur_first = 0 if r.get("isCurrentDevice") else 1
        name = (r.get("deviceLabel") or r.get("deviceId") or "").lower()
        return (cur_first, name)

    rows.sort(key=_sort_key)
    return rows


def _extract_dashboard_layout_from_top_level(payload: dict) -> dict:
    """Pop layout + restore-prompt keys from the top of an incoming save payload."""
    out: dict = {}
    if not isinstance(payload, dict):
        return out
    for k in (
        _DASHBOARD_LAYOUT_ROOT_KEYS
        | _RESTORE_PROMPT_KEYS
        | _DASHBOARD_LAYOUT_SYNC_KEYS
    ):
        if k in payload:
            out[k] = copy.deepcopy(payload[k])
            del payload[k]
    return out


def _hydrate_peer_devices_view(
    cfg: dict,
    pd: dict,
    current_dev: str,
    *,
    push_labels: dict[str, str] | None = None,
    push_info: dict[str, dict] | None = None,
    registration_labels: dict[str, str] | None = None,
    sync_groups: dict | None = None,
) -> list[dict]:
    """Other installs for onboarding restore — include sync-group id so the app
    can show one choice per layout sync group, not one per device."""
    _ = cfg
    out: list[dict] = []
    if not isinstance(pd, dict):
        pd = {}
    cur = (current_dev or "").strip()
    gid_counts: dict[str, int] = {}
    for _kid, _slot in pd.items():
        if not isinstance(_kid, str) or not isinstance(_slot, dict):
            continue
        _g = str(_slot.get("dashboardSyncGroupId") or "").strip()
        if _g:
            gid_counts[_g] = gid_counts.get(_g, 0) + 1
    for kid, slot in pd.items():
        if not isinstance(kid, str) or not kid.strip():
            continue
        if kid.strip() == cur:
            continue
        if not isinstance(slot, dict):
            continue
        label = _resolve_per_device_display_label(
            kid.strip(),
            slot,
            push_info=push_info,
            push_labels=push_labels,
            registration_labels=registration_labels,
        )
        has_layout = _peer_dashboard_has_layout(slot)
        gid = str(slot.get("dashboardSyncGroupId") or "").strip()
        member_count = int(gid_counts.get(gid, 0)) if gid else 0
        out.append(
            {
                "deviceId": kid,
                "deviceLabel": label,
                "displayName": label,
                "hasLayout": bool(has_layout),
                "dashboardSyncGroupId": gid,
                "syncGroupMemberCount": member_count,
                "isCurrentDevice": False,
            }
        )
    referenced = set(gid_counts.keys())
    out.extend(fsg.vacant_sync_group_peer_rows(sync_groups or {}, referenced))
    out.sort(key=lambda x: str(x.get("deviceLabel") or x.get("deviceId") or ""))
    return out


_DASHBOARD_SYNC_PRESERVE_KEYS = (
    "hapticsEnabled",
    "notificationsEnabled",
    "haMobileRegistrationDeviceId",
    "restorePromptDone",
    "restoreEnabled",
    "themeIndex",
    "paletteId",
    "layoutDebugSavedAt",
    "layoutDebugLabel",
)


def _join_dashboard_sync_group_from_peer(
    entry: dict, merged_cfg: dict, source_id: str, target_id: str
) -> bool:
    """Point target device at source device's shared sync-group blob."""
    root = _dashboard_layout_root(entry)
    pd = root.setdefault("perDevice", {})
    if not isinstance(pd, dict):
        pd = {}
        root["perDevice"] = pd
    sg = root.setdefault("syncGroups", {})
    if not isinstance(sg, dict):
        sg = {}
        root["syncGroups"] = sg
    if not fsg.join_device_to_group(pd, sg, source_id, target_id):
        return False
    merged_pd = merged_cfg.setdefault("perDevice", {})
    if not isinstance(merged_pd, dict):
        merged_pd = {}
        merged_cfg["perDevice"] = merged_pd
    gid = str(
        (pd.get(str(source_id or "").strip()) or {}).get("dashboardSyncGroupId") or ""
    ).strip()
    for kid, inst in pd.items():
        if not isinstance(kid, str) or not isinstance(inst, dict):
            continue
        if str(inst.get("dashboardSyncGroupId") or "").strip() != gid:
            continue
        merged_pd[kid.strip()] = fsg.hydrate_device_view(inst, sg, kid.strip())
    return True


def _join_dashboard_sync_group_by_id(
    entry: dict, merged_cfg: dict, gid: str, target_id: str
) -> bool:
    """Point target device at a shared blob by group id (empty groups included)."""
    root = _dashboard_layout_root(entry)
    pd = root.setdefault("perDevice", {})
    if not isinstance(pd, dict):
        pd = {}
        root["perDevice"] = pd
    sg = root.setdefault("syncGroups", {})
    if not isinstance(sg, dict):
        sg = {}
        root["syncGroups"] = sg
    if not fsg.join_device_to_sync_group_id(pd, sg, gid, target_id):
        return False
    merged_pd = merged_cfg.setdefault("perDevice", {})
    if not isinstance(merged_pd, dict):
        merged_pd = {}
        merged_cfg["perDevice"] = merged_pd
    g = str(gid or "").strip()
    for kid, inst in pd.items():
        if not isinstance(kid, str) or not isinstance(inst, dict):
            continue
        if str(inst.get("dashboardSyncGroupId") or "").strip() != g:
            continue
        merged_pd[kid.strip()] = fsg.hydrate_device_view(inst, sg, kid.strip())
    return True


def _maybe_dissolve_empty_dashboard_sync_group(entry: dict, gid: str) -> bool:
    """Retain empty groups with layout for 30 days; prune expired / empty-no-layout.

    ``gid`` is unused for selection — retention prune runs on the whole layout
    root so dehydrate and leave-group stay consistent.
    """
    _ = gid
    root = _dashboard_layout_root(entry)
    if fsg.remove_orphan_sync_groups(root):
        entry["updated_at"] = time.time()
        return True
    return False


def _active_push_device_ids_for_username(hass, username: str) -> set[str]:
    """Device IDs that still have a Finest push enrollment row for this account."""
    un = _norm_username(username)
    if not un:
        return set()
    tokens = hass.data.get(DOMAIN, {}).get("push_tokens")
    if not isinstance(tokens, dict):
        return set()
    out: set[str] = set()
    for di in tokens.values():
        if not isinstance(di, dict):
            continue
        if _norm_username(di.get("username")) != un:
            continue
        did = str(di.get("device_id", "") or "").strip()
        if did:
            out.add(did)
    return out


def _prune_stale_per_device_slots(entry: dict, active_device_ids: set[str]) -> bool:
    """Prune stale ``perDevice`` rows (empty shells, push-inactive installs past grace).

    Active push devices have ``layoutSyncPushDisconnectedAt`` cleared. Inactive installs
    with a saved grid keep their layout sync group for
    ``LAYOUT_SYNC_PUSH_DISCONNECT_GRACE_SEC`` after push unregister, then the row is
    removed entirely.
    """
    if not isinstance(active_device_ids, set):
        active_device_ids = set(active_device_ids)
    merged = _load_merged_config(entry)
    pd = merged.get("perDevice")
    if not isinstance(pd, dict):
        return False
    now = time.time()
    any_changed = False
    pruned_gids: list[str] = []
    for kid in list(pd.keys()):
        k = str(kid or "").strip()
        if not k:
            continue
        slot = pd.get(kid)
        if not isinstance(slot, dict):
            pd.pop(kid, None)
            any_changed = True
            continue

        if k in active_device_ids:
            if slot.pop("layoutSyncPushDisconnectedAt", None) is not None:
                pd[k] = slot
                any_changed = True
            continue

        disc = slot.get("layoutSyncPushDisconnectedAt")
        graced_out = isinstance(disc, (int, float)) and (
            now - float(disc) >= LAYOUT_SYNC_PUSH_DISCONNECT_GRACE_SEC
        )

        # Install rows are dehydrated (tabs live on syncGroups). Hydrated
        # ``merged`` slots normally include tabEntities; also treat a sync-group
        # ref with real layout as non-empty so soft-logout cannot wipe a solo grid.
        root = _dashboard_layout_root(entry)
        sg = root.get("syncGroups") if isinstance(root.get("syncGroups"), dict) else {}
        install_pd = (
            root.get("perDevice") if isinstance(root.get("perDevice"), dict) else {}
        )
        has_layout = _slot_has_own_layout_data(slot) or fsg.device_has_layout(
            install_pd, sg, k
        )
        if not has_layout:
            g = str(slot.get("dashboardSyncGroupId") or "").strip()
            if g:
                pruned_gids.append(g)
            pd.pop(k, None)
            any_changed = True
            continue

        if graced_out:
            g = str(slot.get("dashboardSyncGroupId") or "").strip()
            if g:
                pruned_gids.append(g)
            pd.pop(k, None)
            any_changed = True
            continue

    if not any_changed:
        return False
    merged["perDevice"] = pd
    _reconcile_shared_dashboard_storage(merged)
    _normalize_config_tab_entities(merged)
    _store_merged_config(entry, merged)
    for g in pruned_gids:
        if g:
            _maybe_dissolve_empty_dashboard_sync_group(entry, g)
    return True


def _apply_dashboard_layout_sync_user_leave_group(
    entry: dict, device_id: str
) -> str | None:
    """Leave a multi-device layout sync group: fork a solo group with the same grid.

    Returns None on success, or an error code: ``not_found``, ``solo_sync_group``.
    """
    dev = str(device_id or "").strip()
    if not dev:
        return "not_found"
    merged_cfg = _load_merged_config(entry)
    pd = merged_cfg.setdefault("perDevice", {})
    if not isinstance(pd, dict):
        pd = {}
        merged_cfg["perDevice"] = pd
    slot = pd.get(dev)
    if not isinstance(slot, dict):
        slot = {}
        pd[dev] = slot
    old_gid = str(slot.get("dashboardSyncGroupId") or "").strip()
    if not old_gid:
        return None
    n = fsg.sync_group_ref_count(pd, old_gid)
    if n < 2:
        return "solo_sync_group"
    root = _dashboard_layout_root(entry)
    install_pd = root.setdefault("perDevice", {})
    if not isinstance(install_pd, dict):
        install_pd = {}
        root["perDevice"] = install_pd
    raw_install = install_pd.get(dev)
    install, _ = fsg.split_device_slot(raw_install if isinstance(raw_install, dict) else {})
    hydrated_pre = fsg.hydrate_device_view(
        install, root.get("syncGroups") or {}, dev
    )
    layout_snapshot = fsg.extract_shared_bundle(hydrated_pre)
    if not fsg.bundle_has_layout(layout_snapshot):
        layout_snapshot = fsg.extract_shared_bundle(slot)
    if not fsg.bundle_has_layout(layout_snapshot):
        layout_snapshot = fsg.shared_layout_for_device(
            install_pd, root.get("syncGroups") or {}, dev
        )
    if not fsg.bundle_has_layout(layout_snapshot):
        eff = _effective_layout_snapshot_for_device(merged_cfg, pd, dev)
        layout_snapshot = {
            k: copy.deepcopy(eff[k])
            for k in fsg.SHARED_SYNC_GROUP_KEYS
            if k in eff
        }
    new_gid = fsg.fork_sync_group(
        root, old_gid, fallback_bundle=layout_snapshot
    ) or secrets.token_hex(8)
    if fsg.bundle_has_layout(layout_snapshot):
        sg = root.setdefault("syncGroups", {})
        if not isinstance(sg, dict):
            sg = {}
            root["syncGroups"] = sg
        fsg.write_shared_layout(sg, new_gid, layout_snapshot)
    install["dashboardSyncGroupId"] = new_gid
    install_pd[dev] = install
    fsg.remove_orphan_sync_groups(root)
    merged_cfg["perDevice"][dev] = fsg.hydrate_device_view(
        install, root.get("syncGroups") or {}, dev
    )
    _reconcile_shared_dashboard_storage(merged_cfg)
    _normalize_config_tab_entities(merged_cfg)
    _store_merged_config(entry, merged_cfg)
    return None


async def _persist_dashboard_layout_session_end_cleanup(
    hass,
    cands: list,
    username: str,
    device_id: str,
) -> None:
    """On push unregister: mark disconnect time (keep sync group ~30d), prune expired rows."""
    data = await _load_config_store(hass)
    storage_key = _resolve_storage_key_from_candidates(
        data, cands, preferred=username
    )
    if not storage_key:
        return
    entry = data.get(storage_key)
    if not isinstance(entry, dict):
        return
    dev = str(device_id or "").strip()
    changed = False
    if dev and _mark_layout_sync_push_disconnected(entry, dev):
        changed = True
    active = _active_push_device_ids_for_username(hass, username)
    if _prune_stale_per_device_slots(entry, active):
        changed = True
    if not changed:
        return
    data[storage_key] = entry
    await _persist_config_store(hass, data)
    hass.bus.async_fire(
        "finest_app_dashboard_config_updated",
        {"storage_key": storage_key},
    )


async def _async_clear_layout_sync_push_disconnect(
    hass, username: str, device_id: str
) -> None:
    """Clear grace marker when this device re-registers push."""
    dev = str(device_id or "").strip()
    if not dev or not _norm_username(username):
        return
    try:
        data = await _load_config_store(hass)
        storage_key = _resolve_storage_key_from_candidates(
            data, [username], preferred=username
        )
        if not storage_key:
            return
        entry = data.get(storage_key)
        if not isinstance(entry, dict):
            return
        merged = _load_merged_config(entry)
        pd = merged.get("perDevice")
        if not isinstance(pd, dict):
            return
        slot = pd.get(dev)
        if not isinstance(slot, dict):
            return
        if slot.pop("layoutSyncPushDisconnectedAt", None) is None:
            return
        pd[dev] = slot
        merged["perDevice"] = pd
        _store_merged_config(entry, merged)
        data[storage_key] = entry
        await _persist_config_store(hass, data)
        hass.bus.async_fire(
            "finest_app_dashboard_config_updated",
            {"storage_key": storage_key},
        )
    except Exception:
        _LOGGER.exception(
            "Finest: could not clear the layout sync state of device %s",
            dev[:12] if dev else "?",
        )


def _log_android_fingerprint_divergence(
    diff: dict[str, list[str]], *, rp_id: str, url: str
) -> None:
    """Report a divergence between the OS gate and the server gate.

    Each direction gets its own message because the remedies are in different
    repositories: ``only_on_home`` is fixed in the apex ``nestfi-wellknown``
    service, ``only_on_apex`` in this home's options. A single "mismatch"
    warning would send the reader to the wrong one half the time.
    """
    if diff.get("only_on_home"):
        _LOGGER.warning(
            "Finest: Android passkeys will not work for %d version(s) of the "
            "Finest app on %r. This home allows the app's certificate %s, but %s "
            "does not, and the phone stops before asking this home, so nothing "
            "more is logged. Contact Finest support",
            len(diff["only_on_home"]),
            rp_id,
            ", ".join(diff["only_on_home"]),
            url,
        )
        _LOGGER.debug(
            "Apex assetlinks.json lacks 'delegate_permission/common.get_login_creds' "
            "for %s; add the fingerprint via nestfi-wellknown.",
            ", ".join(diff["only_on_home"]),
        )
    if diff.get("only_on_apex"):
        _LOGGER.warning(
            "Finest: Android passkeys will not work for %d version(s) of the "
            "Finest app on %r. %s allows the app's certificate %s, but this home "
            "does not, so sign-in fails right after the person confirms with "
            "their fingerprint or face. Add the certificate to this home's "
            "allowed Android apps",
            len(diff["only_on_apex"]),
            rp_id,
            url,
            ", ".join(diff["only_on_apex"]),
        )
        _LOGGER.debug(
            "WebAuthn rejects these with 'origin_not_allowed'; add %s to the "
            "'android_sha256_certs' option.",
            ", ".join(diff["only_on_apex"]),
        )
    if not diff.get("only_on_home") and not diff.get("only_on_apex"):
        _LOGGER.debug(
            "Android assetlinks for RP ID %r agree with this home (%d cert(s)).",
            rp_id,
            len(diff.get("shared") or []),
        )


async def _async_check_android_assetlinks_consistency(hass) -> None:
    """Compare the apex assetlinks against this home's WebAuthn origin list.

    The two gates a passkey must pass are configured in different repositories
    with nothing keeping them in sync, and divergence has no symptom other than
    users reporting that login fails. This turns that into a startup warning.

    Deliberately advisory: any failure to fetch or parse is logged at debug and
    dropped. The apex being briefly unreachable while a hub boots is normal and
    must never affect setup.
    """
    try:
        rp_id, merged, _extras, _salt = _webauthn_rp_context(hass)
    except Exception:
        _LOGGER.debug("finest_app: could not resolve RP context", exc_info=True)
        return
    if not rp_id or rp_id in _ASSETLINKS_CHECKED:
        return
    if not merged:
        # Already reported by _warn_once_on_empty_android_origins, and with an
        # empty list every apex fingerprint would be flagged as missing here.
        return
    _ASSETLINKS_CHECKED.add(rp_id)
    url = f"https://{rp_id}/.well-known/assetlinks.json"
    try:
        import json

        import aiohttp
        from homeassistant.helpers.aiohttp_client import async_get_clientsession

        session = async_get_clientsession(hass)
        timeout = aiohttp.ClientTimeout(total=ANDROID_ASSETLINKS_CHECK_TIMEOUT_SEC)
        async with session.get(url, timeout=timeout) as resp:
            if resp.status != 200:
                _LOGGER.debug(
                    "finest_app: assetlinks check got HTTP %s from %s",
                    resp.status,
                    url,
                )
                return
            # The apex serves this as application/json, but a misconfigured
            # proxy may not; parse regardless rather than reporting a false
            # "no fingerprints".
            payload = json.loads(await resp.text())
    except Exception:
        _LOGGER.debug("finest_app: assetlinks check failed for %s", url, exc_info=True)
        return

    apex_fps = fwellknown.parse_assetlinks_fingerprints(payload)
    if not apex_fps:
        _LOGGER.warning(
            "Finest: %s does not allow any Android version of %s to use "
            "passkeys, so no Android phone can use passkeys on %r, whatever "
            "this home's settings are. Contact Finest support",
            url,
            fwellknown.DEFAULT_ANDROID_PACKAGE,
            rp_id,
        )
        return
    diff = fwellknown.compare_android_fingerprints(apex_fps, merged)
    # The apex also lists the debug key, for Finest's test homes. A home that
    # does not accept test builds is right not to have it: no fault to report.
    debug = {
        fwellknown.normalize_fingerprint(fp)
        for fp in fwellknown.DEBUG_ANDROID_SHA256_CERTS
    }
    diff["only_on_apex"] = [fp for fp in diff["only_on_apex"] if fp not in debug]
    _log_android_fingerprint_divergence(diff, rp_id=rp_id, url=url)


def _schedule_android_assetlinks_check(hass) -> None:
    """Run the consistency check once, after Home Assistant is up.

    Waits for EVENT_HOMEASSISTANT_STARTED because the check makes an outbound
    HTTPS request and the network is not necessarily usable during setup. It is
    fire-and-forget by design: setup must not wait on, or fail because of, a
    diagnostic.
    """
    from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
    from homeassistant.core import CoreState, callback

    async def _run() -> None:
        try:
            await _async_check_android_assetlinks_consistency(hass)
        except Exception:
            _LOGGER.debug("finest_app: assetlinks check crashed", exc_info=True)

    if getattr(hass, "state", None) == CoreState.running:
        hass.async_create_task(_run())
        return

    @callback
    def _on_started(_event) -> None:
        hass.async_create_task(_run())

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _on_started)


async def async_setup(hass, config):
    _LOGGER.debug("Setting up Finest App API endpoint and WebSocket commands")

    hass.data.setdefault(DOMAIN, {})
    integration_dir = Path(__file__).resolve().parent
    hass.data[DOMAIN]["build_tree_sha256"] = await hass.async_add_executor_job(
        fbuild.compute_tree_sha256, integration_dir
    )
    hass.data[DOMAIN]["config_store"] = fcfg.get_store(hass, DOMAIN, STORAGE_KEY_CONFIG)
    hass.data[DOMAIN]["entity_labels_store"] = Store(
        hass, ENTITY_LABELS_STORE_VERSION, STORAGE_KEY_ENTITY_LABELS
    )
    hass.data[DOMAIN]["entity_photos_store"] = Store(
        hass, feps.ENTITY_PHOTOS_STORE_VERSION, STORAGE_KEY_ENTITY_PHOTOS
    )

    # VARIANTS-1/2: members' Mobile App webhooks keep only the app's commands.
    from . import mobile_app_guard

    mobile_app_guard.install()
    mobile_app_guard.install_registration_guard()
    if not hass.data[DOMAIN].get("notify_guard_unsub"):
        try:
            hass.data[DOMAIN]["notify_guard_unsub"] = (
                mobile_app_guard.install_notify_guard(hass)
            )
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Finest: could not guard Home Assistant's notify services")
    if not hass.data[DOMAIN].get("registry_guard_unsub"):
        try:
            # Members do not read Mobile App webhook ids out of the entity
            # registry (FIX-REVIEW-2-INTEGRATION-1).
            hass.data[DOMAIN]["registry_guard_unsub"] = (
                mobile_app_guard.install_registry_guard(hass)
            )
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Finest: could not guard the entity registry reads")

    hass.http.register_view(FinestInfoView())
    hass.http.register_view(FinestPasskeyEnrollBeginView())
    hass.http.register_view(FinestPasskeyEnrollFinishView())
    hass.http.register_view(FinestPasskeyLoginBeginView())
    hass.http.register_view(FinestPasskeyLoginFinishView())
    hass.http.register_view(FinestAckInvalidationView())
    await fclipstream.async_register(hass)

    websocket_api.async_register_command(hass, ws_list_passkeys)
    websocket_api.async_register_command(hass, ws_revoke_passkey)
    websocket_api.async_register_command(hass, ws_reset_passkey_access)
    websocket_api.async_register_command(hass, ws_get_voice_status)
    websocket_api.async_register_command(hass, ws_get_voice_settings)
    websocket_api.async_register_command(hass, ws_save_voice_settings)
    websocket_api.async_register_command(hass, ws_subscribe_voice_settings)
    websocket_api.async_register_command(hass, ws_get_config)
    websocket_api.async_register_command(hass, ws_save_config)
    websocket_api.async_register_command(hass, ws_sync_dashboard_layout_from_peer)
    websocket_api.async_register_command(hass, ws_delete_dashboard_device_layout)
    websocket_api.async_register_command(hass, ws_unlink_dashboard_layout_sync)
    websocket_api.async_register_command(hass, ws_save_debug_dashboard_slot)
    websocket_api.async_register_command(hass, ws_apply_debug_dashboard_slot)
    websocket_api.async_register_command(hass, ws_get_home_label)
    websocket_api.async_register_command(hass, ws_set_home_label)
    websocket_api.async_register_command(hass, ws_get_dashboard_template)
    websocket_api.async_register_command(hass, ws_save_dashboard_template)
    websocket_api.async_register_command(hass, ws_clear_dashboard_template)
    websocket_api.async_register_command(hass, ws_list_dashboard_template_sources)
    websocket_api.async_register_command(hass, ws_apply_household_dashboard_template)
    websocket_api.async_register_command(hass, ws_get_entity_labels)
    websocket_api.async_register_command(hass, ws_set_entity_label)
    websocket_api.async_register_command(hass, ws_get_translation_catalog)
    websocket_api.async_register_command(hass, ws_preview_entity_labels)
    websocket_api.async_register_command(hass, ws_set_entity_labels_batch)
    websocket_api.async_register_command(hass, ws_get_entity_photos)
    websocket_api.async_register_command(hass, ws_set_entity_photo)
    websocket_api.async_register_command(hass, ws_remove_entity_photo)
    websocket_api.async_register_command(hass, ws_list_people_access)
    websocket_api.async_register_command(hass, ws_list_people_admin_dashboard)
    websocket_api.async_register_command(hass, ws_save_integration_admin_settings)
    websocket_api.async_register_command(hass, ws_get_webrtc_turn_settings)
    websocket_api.async_register_command(hass, ws_save_webrtc_turn_settings)
    websocket_api.async_register_command(hass, ws_get_nestfi_access)
    websocket_api.async_register_command(hass, ws_ensure_nestfi_addons)
    websocket_api.async_register_command(hass, ws_refetch_nestfi_access)
    websocket_api.async_register_command(hass, ws_start_nestfi_addon)
    websocket_api.async_register_command(hass, ws_save_nestfi_android_certs)
    websocket_api.async_register_command(hass, ws_list_configured_person_entity_ids)
    websocket_api.async_register_command(hass, ws_create_or_prepare_invite)
    websocket_api.async_register_command(hass, ws_upsert_person_access)
    websocket_api.async_register_command(hass, ws_set_person_picture)
    websocket_api.async_register_command(hass, ws_generate_invite_qr)
    websocket_api.async_register_command(hass, ws_generate_owner_qr)
    websocket_api.async_register_command(hass, ws_device_statement)
    websocket_api.async_register_command(hass, ws_link_statement)
    websocket_api.async_register_command(hass, ws_get_home_identity)
    websocket_api.async_register_command(hass, ws_generate_self_device_qr)
    websocket_api.async_register_command(hass, ws_revoke_enrollment_ticket)
    websocket_api.async_register_command(hass, ws_get_home_endpoints)
    websocket_api.async_register_command(hass, ws_set_lan_ssids)
    websocket_api.async_register_command(hass, ws_get_setup_devices)
    websocket_api.async_register_command(hass, ws_set_devices_shown)
    websocket_api.async_register_command(hass, ws_set_invite_slot_hold_state)
    websocket_api.async_register_command(hass, ws_revoke_invite_access)
    websocket_api.async_register_command(hass, ws_renew_invite_access)
    websocket_api.async_register_command(hass, ws_clear_invite_qr)
    websocket_api.async_register_command(hass, ws_delete_person_access)
    websocket_api.async_register_command(hass, ws_ack_access_invalidation)
    websocket_api.async_register_command(hass, ws_get_owner_roles)
    websocket_api.async_register_command(hass, ws_set_person_owner_state)
    websocket_api.async_register_command(hass, ws_delete_resident_user)
    websocket_api.async_register_command(hass, ws_purge_finest_user_slot)
    websocket_api.async_register_command(hass, ws_pull_user_session_signals)
    websocket_api.async_register_command(hass, ws_get_person_access_profile)
    websocket_api.async_register_command(hass, ws_get_resident_location_sharing_for_residents)
    websocket_api.async_register_command(hass, ws_set_resident_location_sharing_for_residents)
    websocket_api.async_register_command(hass, ws_get_resident_live_location_sharing_for_residents)
    websocket_api.async_register_command(hass, ws_set_resident_live_location_sharing_for_residents)
    websocket_api.async_register_command(hass, ws_set_resident_location_sharing_home)
    websocket_api.async_register_command(hass, ws_get_primary_location_device)
    websocket_api.async_register_command(hass, ws_set_primary_location_device)
    websocket_api.async_register_command(hass, ws_subscribe_invite_permissions)
    websocket_api.async_register_command(hass, ws_subscribe_dashboard_config)
    websocket_api.async_register_command(hass, ws_register_push_token)
    websocket_api.async_register_command(hass, ws_unregister_push_token)
    websocket_api.async_register_command(hass, ws_mark_device_logged_out)
    websocket_api.async_register_command(hass, ws_remove_person_device)
    websocket_api.async_register_command(hass, ws_unregister_mobile_app_device)
    websocket_api.async_register_command(hass, ws_cleanup_orphan_mobile_app_devices)
    websocket_api.async_register_command(hass, ws_unlink_mobile_tracker_from_user)
    websocket_api.async_register_command(hass, ws_list_dashboard_backups)
    websocket_api.async_register_command(hass, ws_restore_dashboard_backup)
    websocket_api.async_register_command(hass, ws_list_config_backups)
    websocket_api.async_register_command(hass, ws_get_config_backup_cloud_policy)
    websocket_api.async_register_command(hass, ws_get_config_backup_diff)
    websocket_api.async_register_command(hass, ws_restore_config_backup)
    websocket_api.async_register_command(hass, ws_save_config_backup_settings)
    websocket_api.async_register_command(hass, ws_create_config_backup)
    websocket_api.async_register_command(hass, ws_delete_config_backup)
    websocket_api.async_register_command(hass, ws_create_zone)
    websocket_api.async_register_command(hass, ws_delete_zone)
    websocket_api.async_register_command(hass, ws_get_automation_config)
    websocket_api.async_register_command(hass, ws_upsert_automation_config)
    websocket_api.async_register_command(hass, ws_delete_automation_config)
    websocket_api.async_register_command(hass, ws_validate_automation_config)
    websocket_api.async_register_command(hass, ws_get_scene_config)
    websocket_api.async_register_command(hass, ws_list_scene_configs)
    websocket_api.async_register_command(hass, ws_upsert_scene_config)
    websocket_api.async_register_command(hass, ws_delete_scene_config)
    websocket_api.async_register_command(hass, ws_ensure_category)
    websocket_api.async_register_command(hass, ws_update_entity_categories)
    websocket_api.async_register_command(hass, ws_upload_image)
    websocket_api.async_register_command(hass, ws_list_scheduled_toggles)
    websocket_api.async_register_command(hass, ws_set_scheduled_toggle)
    websocket_api.async_register_command(hass, ws_cancel_scheduled_toggle)
    websocket_api.async_register_command(hass, ws_subscribe_scheduled_toggles)
    websocket_api.async_register_command(hass, ws_upsert_automation_notification_config)
    websocket_api.async_register_command(hass, ws_get_automation_notification_config)
    websocket_api.async_register_command(hass, ws_list_automation_notification_configs)
    websocket_api.async_register_command(hass, ws_list_notification_sounds_in_use)
    websocket_api.async_register_command(hass, ws_subscribe_notification_sounds)
    websocket_api.async_register_command(hass, ws_list_wizard_automation_entity_ids)
    websocket_api.async_register_command(hass, ws_list_wizard_automation_summaries)
    websocket_api.async_register_command(hass, ws_set_automation_notification_mutes)
    websocket_api.async_register_command(hass, ws_list_household_push_targets)
    websocket_api.async_register_command(hass, ws_delete_automation_notification_config)

    fstatscloud.register_websocket_commands(hass)
    websocket_api.async_register_command(hass, fcloud.ws_refresh_cloud_services)
    for command in fremote.COMMANDS:
        websocket_api.async_register_command(hass, command)
    websocket_api.async_register_command(hass, fcamrelay.ws_get_camera_relay)
    websocket_api.async_register_command(hass, fcamrelay.ws_save_camera_relay)
    for command in fcamrec.COMMANDS:
        websocket_api.async_register_command(hass, command)
    websocket_api.async_register_command(hass, fhachanges.ws_get_ha_changes)
    websocket_api.async_register_command(hass, fhachanges.ws_dismiss_ha_notice)
    fcapabilities.register_websocket_commands(hass)
    frelay.register_websocket_commands(hass)
    fws_sysauto.register_websocket_commands(hass)
    fws_alarm.register_websocket_commands(hass)
    fws_perms.register_websocket_commands(hass)
    fws_calendar.register_websocket_commands(hass)

    # What Finest changed in Home Assistant (notes, recorded settings, flags).
    await fhachanges.async_load(hass)

    # --- Push notification support ---
    hass.data[DOMAIN]["push_token_store"] = Store(hass, 1, STORAGE_KEY_PUSH_TOKENS)
    push_tokens = await hass.data[DOMAIN]["push_token_store"].async_load() or {}
    hass.data[DOMAIN]["push_tokens"] = push_tokens if isinstance(push_tokens, dict) else {}
    # A phone whose sign-in ended while the home was down gets nothing more.
    await _sweep_push_rows_without_session(hass)

    # The home's signing key and its registration with the account service.
    # Push now leaves through the relay; nothing here holds APNs or FCM keys.
    # No label: the account service names every own home "Home" and the owner
    # renames it from their account; Home Assistant's location name stays home.
    await fhomeid.async_setup(hass)

    async def _push_notifier(payload: dict):
        data = payload if isinstance(payload, dict) else {}
        username = _norm_username(data.get("username"))
        if not username:
            return
        tokens = hass.data[DOMAIN].get("push_tokens", {}) or {}
        if not isinstance(tokens, dict):
            return
        if not frelay.available(hass):
            return

        push_data = {
            "type": "invite_permissions_update",
            "silent": True,
            "push": {"content-available": 1},
            "person_entity_id": str(data.get("person_entity_id") or ""),
            "username": username,
            "force_logout": bool(data.get("force_logout")),
            "access_invalidated": bool(data.get("access_invalidated")),
            "invite_consumed": bool(data.get("invite_consumed")),
            "invitation_recreated": bool(data.get("invitation_recreated")),
            "access_restored": bool(data.get("access_restored")),
            "owner_roles_changed": bool(data.get("owner_roles_changed")),
        }
        if data.get("account_on_hold") is not None:
            push_data["account_on_hold"] = bool(data.get("account_on_hold"))
        if data.get("invalidation_id"):
            push_data["invalidation_id"] = str(data.get("invalidation_id"))
        if data.get("ack_required"):
            push_data["ack_required"] = True
        if data.get("hold_reason"):
            push_data["hold_reason"] = str(data["hold_reason"])

        urgent = bool(push_data.get("force_logout") or push_data.get("access_invalidated"))
        only = {
            str(d or "").strip() for d in (data.get("target_device_ids") or [])
        } - {""}
        # Picked before the first await: a removal purges these rows while the
        # sends are still out.
        devices = [
            device
            for device in list(tokens.values())
            if isinstance(device, dict)
            and _norm_username(device.get("username")) == username
            and not device.get("logged_out")
            and (not only or str(device.get("device_id") or "").strip() in only)
            and frelay.device_ready(device)
        ]
        # All phones at once: each relay call can take up to its 10 s timeout,
        # and one after another they made removing a person with a few phones
        # take half a minute.
        await asyncio.gather(
            *(
                frelay.async_send(
                    hass, device, "", "", push_data,
                    kind="background", urgency="high" if urgent else "normal",
                )
                for device in devices
            ),
            return_exceptions=True,
        )

    hass.data[DOMAIN]["push_notifier"] = _push_notifier

    # Per-device notify.* only when a push token exists (see _sync_notify_service_for_device).
    for device_key, device_info in hass.data[DOMAIN]["push_tokens"].items():
        _sync_notify_service_for_device(hass, device_info)

    await anotif.async_load(hass)
    await pushquota.async_load(hass)
    _register_finest_notify_service(hass)
    await fdoorbellrt.async_load(hass)
    _register_finest_doorbell_service(hass)
    _register_finest_alarm_triggered_service(hass)
    _register_finest_alarm_presence_service(hass)

    # Re-schedule pending 7-day purges. Once: these tasks outlive a reload.
    asyncio.create_task(_recover_expiry_purge_tasks(hass))

    settings = await fbackup.async_get_backup_settings(hass)
    _backups, _ = await fbackup.async_list_config_backups(hass)
    automated = [b for b in _backups if b.get("kind") == fbackup.BACKUP_KIND_AUTOMATED]
    if settings["enabled"] and not automated:
        hass.async_create_task(fbackup.async_create_daily_snapshot(hass))

    return True


def _panel_js_version(panel_js_path: Path) -> str:
    version = fbuild.integration_version() or "1"
    try:
        digest = hashlib.sha256(panel_js_path.read_bytes()).hexdigest()[:12]
    except Exception:
        digest = "0"
    return f"{version}-{digest}"


async def _ensure_default_scenes_bootstrapped(hass) -> None:
    """Create default Finest scenes in scenes.yaml (HA UI editable)."""

    async def _bootstrap() -> None:
        await scene_bootstrap.async_bootstrap_default_scenes(hass)

    from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
    from homeassistant.core import CoreState, callback

    if hass.state == CoreState.running:
        await _bootstrap()
        return

    @callback
    def _on_homeassistant_started(_event) -> None:
        hass.async_create_task(_bootstrap())

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _on_homeassistant_started)


class FinestDoorbellSnapshotView(HomeAssistantView):
    """Serve the still captured when the doorbell rang.

    Authenticated, unlike the panel view: this is a picture of whoever is at
    someone's door, and the token in the URL is a lookup key rather than a
    capability. Snapshots live in memory and expire on their own, so a link
    shared by accident stops working shortly regardless.

    A push carries this path *signed*, for the notification service extension,
    which has no session of its own. A signature is a bearer capability, so a
    request that got in on one must also present an enrolled phone's device key
    -- see snapshot_access. A household member's own Bearer token needs no key.
    """

    url = "/api/finest_app/doorbell/snapshot/{token}"
    name = "api:finest_app:doorbell:snapshot"
    requires_auth = True

    def __init__(self, hass) -> None:
        self._hass = hass

    async def get(self, request, token):
        from aiohttp import web  # noqa: PLC0415

        if fsnapshotaccess.requires_device_key(self._hass, request):
            presented = request.headers.get(fsnapshotaccess.DEVICE_KEY_HEADER)
            if not await fsnapshotaccess.async_verify(self._hass, presented, request):
                fsnapshotaccess.note_refused(
                    self._hass,
                    token,
                    fsnapshotaccess.REFUSED_UNKNOWN_KEY
                    if str(presented or "").strip()
                    else fsnapshotaccess.REFUSED_NO_KEY,
                )
                return web.Response(status=403)
        snapshot = fdoorbellrt.get_snapshot(self._hass, token)
        if snapshot is None:
            fsnapshotaccess.note_refused(
                self._hass, token, fsnapshotaccess.REFUSED_EXPIRED
            )
            return web.Response(status=404)
        return web.Response(
            body=snapshot.content,
            content_type=snapshot.content_type,
            headers={"Cache-Control": "no-store"},
        )


class FinestDoorbellRingSnapshotView(HomeAssistantView):
    """A ring's kept still, for the doorbell sheet's History page.

    Gated like the history itself: a household member allowed to open the door,
    by their own token. Not reachable by a signed URL — nothing outside the app
    needs it. See ring_snapshots.
    """

    url = "/api/finest_app/doorbell/ring_snapshot/{slug}/{ring_id}"
    name = "api:finest_app:doorbell:ring_snapshot"
    requires_auth = True

    def __init__(self, hass) -> None:
        self._hass = hass

    async def get(self, request, slug, ring_id):
        from aiohttp import web  # noqa: PLC0415

        from . import ring_snapshots as fringsnap  # noqa: PLC0415

        user = request.get("hass_user")
        if user is None or getattr(user, "system_generated", False):
            return web.Response(status=403)
        if not (fringsnap.is_safe_part(slug) and fringsnap.is_safe_part(ring_id)):
            return web.Response(status=404)
        # Whoever may open this door, as for its history.
        from . import ws_system_automations as fwsauto  # noqa: PLC0415

        if not await fwsauto._doorbell_unlock_allowed(
            self._hass, user, fsysauto.doorbell_instance(self._hass, slug)
        ):
            return web.Response(status=403)
        content = await fringsnap.async_read(self._hass, slug, ring_id)
        if content is None:
            return web.Response(status=404)
        return web.Response(
            body=content,
            content_type="image/jpeg",
            headers={"Cache-Control": "private, max-age=86400"},
        )


class FinestPanelJsView(HomeAssistantView):
    """Serve panel.js with Cache-Control: no-cache.

    The static-path route (cache_headers=False) sends no Cache-Control at
    all, and with only Last-Modified/ETag browsers apply *heuristic*
    freshness and skip revalidation entirely — a plain reload kept showing
    stale panel code until a hard refresh. no-cache forces revalidation on
    every load; the conditional-request 304 keeps that cheap. Unauthenticated
    like every custom-panel js_url: the frontend loads it via a bare
    <script src> with no auth header.
    """

    url = f"/api/{DOMAIN}/panel.js"
    name = f"api:{DOMAIN}:panel-js"
    requires_auth = False

    def __init__(self, panel_js_path: Path) -> None:
        self._panel_js_path = panel_js_path

    async def get(self, request):
        from aiohttp import web

        response = web.FileResponse(self._panel_js_path)
        response.headers["Cache-Control"] = "no-cache"
        return response


async def _async_migrate_wizard_group_ids(hass) -> None:
    """Automations the app made name Finest's people groups by their old ids
    (group.residents / group.guests); point them at Finest's own, once, and
    say so in the logbook."""
    try:
        changed = await ohp.async_migrate_wizard_group_ids(hass)
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Finest: could not update the people groups in app automations")
        return
    if changed:
        fhachanges.log_entry(
            hass,
            f"Finest pointed {len(changed)} automation(s) made in the app at its own people "
            "groups (group.finest_residents / group.finest_guests instead of "
            "group.residents / group.guests)",
        )


async def _async_setup_system_automations(hass) -> None:
    """Load stored system automations and refresh any built by an older version.

    The load has to finish before ``async_forward_entry_setups`` so the
    binary_sensor platform finds the configured appliances on the first pass.
    Re-provisioning is deferred to startup instead: it writes ``automations.yaml``
    and reloads the automation component, neither of which is ready this early.
    """
    from homeassistant.const import EVENT_HOMEASSISTANT_STARTED  # noqa: PLC0415
    from homeassistant.core import CoreState, callback  # noqa: PLC0415

    try:
        await fsysauto.async_load(hass)
    except Exception:  # noqa: BLE001 - a bad store must not block setup
        _LOGGER.exception("Finest: could not load the Finest automations")
        return
    domain_data = hass.data.setdefault(DOMAIN, {})
    if not domain_data.get("system_automation_watch_unsub"):
        try:
            domain_data["system_automation_watch_unsub"] = (
                fsysauto.async_watch_enabled_state(hass)
            )
        except Exception:  # noqa: BLE001 - the automations still work without it
            _LOGGER.exception("Finest: could not watch the Finest automations")

    async def _reprovision() -> None:
        try:
            rewritten = await fsysauto.async_repair_provisioning(hass)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Finest: could not update the Finest automations")
            return
        if rewritten:
            fhachanges.log_entry(
                hass,
                f"Finest updated {len(rewritten)} of its automation(s) to this "
                f"version: {', '.join(rewritten)}",
            )
        await _async_migrate_wizard_group_ids(hass)

    # @callback is load-bearing, not decoration. An undecorated listener is
    # classified as a blocking function and run in an executor thread, and
    # hass.async_create_task from off the loop is exactly the unsafe call
    # helpers/frame.py warns about.
    @callback
    def _on_started_reprovision(_event) -> None:
        hass.async_create_task(_reprovision())

    if hass.state == CoreState.running:
        hass.async_create_task(_reprovision())
    else:
        hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STARTED, _on_started_reprovision
        )


async def _start_background_checks(hass) -> None:
    """Start what ``async_unload_entry`` stops, at start and after every reload.

    These were started from ``async_setup``, which a reload does not run: guests
    stopped expiring and the daily backup stopped, until Home Assistant restarted
    (SEC-75). Each call leaves one that is already running alone.
    """
    _start_expiry_sweep(hass)
    # The own-home add-on relay follows a dynamic DNS name (camera_relay.py).
    fcamrelay.async_start_address_watch(hass)
    await fbackup.async_configure_backup_scheduler(hass, async_track_time_change, callback)
    if not hass.data[DOMAIN].get("push_session_unsubs"):
        await _sweep_push_rows_without_session(hass)


async def async_setup_entry(hass, entry):
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN]["config_entry_id"] = entry.entry_id
    if "config_store" not in hass.data[DOMAIN]:
        await async_setup(hass, {})

    await _start_background_checks(hass)
    data = await _load_config_store(hass)
    # Before anything can make an invite: members who exist now keep voice,
    # and a stored list of several owners becomes one owner and co-owners.
    await _migrate_voice_permission(hass, "startup")
    await _migrate_single_owner(hass, "startup")
    await _sync_invite_slot_people_groups(hass, data)
    await _ensure_default_scenes_bootstrapped(hass)
    _schedule_android_assetlinks_check(hass)
    # Timers re-check who set them before they switch anything.
    from .ws_scheduled_toggles import install_fire_guard

    install_fire_guard(hass)
    await sched.async_arm_all(hass)
    await _async_setup_system_automations(hass)

    if not hass.data[DOMAIN].get("qr_panel_registered"):
        from homeassistant.components import panel_custom

        # Classic js_url (not module_url): panel.js is a side-effect script that
        # defines <finest-panel>. A fetch+blob boot module broke reload (blank
        # page until navigating away and back). Served by FinestPanelJsView
        # (Cache-Control: no-cache) — the static path stays registered for
        # anything still holding the old URL, but its missing Cache-Control
        # let browsers heuristically cache stale panel code. The ?v content
        # hash changes the cache key across releases on top of that.
        www_path = Path(__file__).parent / "www"
        static_url = f"/api/{DOMAIN}/static"
        panel_js_path = www_path / "panel.js"
        panel_js_ver = await hass.async_add_executor_job(
            _panel_js_version, panel_js_path
        )
        await hass.http.async_register_static_paths(
            [StaticPathConfig(static_url, str(www_path), cache_headers=False)]
        )
        hass.http.register_view(FinestPanelJsView(panel_js_path))
        hass.http.register_view(FinestDoorbellSnapshotView(hass))
        hass.http.register_view(FinestDoorbellRingSnapshotView(hass))
        await panel_custom.async_register_panel(
            hass,
            frontend_url_path="finest",
            webcomponent_name="finest-panel",
            js_url=f"/api/{DOMAIN}/panel.js?v={panel_js_ver}",
            sidebar_title="Finest",
            sidebar_icon="mdi:qrcode-scan",
            require_admin=True,
        )
        hass.data[DOMAIN]["qr_panel_registered"] = True

    # Before the calendar platform reads the option: the old own-home
    # default (calendar shown in Home Assistant) is turned off once, out loud.
    try:
        from . import family_calendar as fcal  # noqa: PLC0415

        await fcal.async_migrate_default_off(hass, entry)
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Finest: could not update the family calendar default")
    entry.async_on_unload(entry.add_update_listener(_async_entry_options_updated))
    await fstatscloud.async_configure_stats_scheduler(hass)
    # Before the platforms: tts.py decides from it whether the engine exists.
    await fcloud.async_setup(hass)
    # Finest Remote (own homes, once the owner switched it on); it dials out
    # only after Home Assistant has started.
    await fremote.async_setup(hass)

    # Install Traefik if missing; demote boot=auto when access is not ready.
    async def _bg_ensure_nestfi_addons(_now=None):
        try:
            from . import nestfi_addons as fnestfi_addons
            from . import go2rtc_coturn as fwebrtc

            if not fwebrtc.is_supervised_host(hass):
                return
            if not finstall.is_appliance(hass):
                # A home the owner set up brings its own remote access; never
                # install add-ons into it (requirements.md §1.4).
                return
            result = await fnestfi_addons.ensure_nestfi_addons_present(hass)
            if not result.get("ok"):
                _LOGGER.warning(
                    "Finest: the remote access add-ons are not fully set up "
                    "yet: %s",
                    result.get("error") or result,
                )
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Finest: could not check the remote access add-ons")

    hass.async_create_task(_bg_ensure_nestfi_addons())

    # HA >= 2026.8 keeps use_x_forwarded_for/trusted_proxies in the http
    # storage store, not YAML. Ensure the Traefik add-on subnet is trusted so
    # HA sees real client IPs instead of the proxy's. Runs at (or after) the
    # started event: staging restarts HA, and promoting the applied trial must
    # beat the store's 5-minute auto-revert, so neither may wait on a poll.
    async def _bg_ensure_http_proxy_trust(_event=None):
        try:
            from . import go2rtc_coturn as fwebrtc
            from . import http_proxy_config as fhttpproxy

            if not fwebrtc.is_supervised_host(hass):
                return
            if not finstall.is_appliance(hass):
                # Never change an own home's http settings: the trusted
                # proxy is the installation's Traefik (requirements.md §1.4).
                return
            result = await fhttpproxy.async_ensure_reverse_proxy_trusted(hass)
            if not result.get("ok"):
                _LOGGER.warning(
                    "Finest: could not finish applying the remote access "
                    "settings: %s",
                    result.get("error") or "unknown reason",
                )
                _LOGGER.debug(
                    "Reverse-proxy HTTP config ensure incomplete: %s", result
                )
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Finest: could not apply the remote access settings")

    from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
    from homeassistant.core import CoreState, callback

    if hass.state == CoreState.running:
        hass.async_create_task(_bg_ensure_http_proxy_trust())
    else:

        @callback
        def _on_started_ensure_proxy_trust(_event) -> None:
            hass.async_create_task(_bg_ensure_http_proxy_trust())

        hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STARTED, _on_started_ensure_proxy_trust
        )

    # Per-person device limits are enforced by Home Assistant groups
    # (member_access, ha_groups): check every member once Home Assistant is up,
    # and again after a Finest config backup is restored over the member rows.
    if hass.state == CoreState.running:
        hass.async_create_task(_reconcile_member_ha_groups(hass, "startup"))
    else:

        @callback
        def _on_started_reconcile_member_groups(_event) -> None:
            hass.async_create_task(_reconcile_member_ha_groups(hass, "startup"))

        hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STARTED, _on_started_reconcile_member_groups
        )

    @callback
    def _on_config_backup_restored(_event) -> None:
        hass.async_create_task(_reconcile_member_ha_groups(hass, "backup restored"))
        # A backup from before the voice key restores rows without it (and,
        # usually, a global block without the flag): those members keep voice.
        hass.async_create_task(_migrate_voice_permission(hass, "backup restored"))
        # A backup from before one owner may name several.
        hass.async_create_task(_migrate_single_owner(hass, "backup restored"))

    entry.async_on_unload(
        hass.bus.async_listen("finest_app_config_backup_restored", _on_config_backup_restored)
    )

    # Wrong alarm PINs: a lockout per panel and a push to the owners. The
    # vendored Alarmo reads the guard from hass.data (alarm_code_guard.py).
    from . import alarm_code_guard as falarm_guard

    entry.async_on_unload(falarm_guard.async_setup(hass))

    # Plant/provision the vendored Alarmo alarm engine. At started, not setup:
    # a fresh plant restarts HA, and provisioning needs the panel entity to
    # exist. Converges over restarts; see alarm_engine's module docstring.
    async def _bg_ensure_alarm_engine(_event=None):
        try:
            from . import alarm_engine as falarm

            await falarm.async_setup_alarm_engine(hass)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Finest alarm: could not set up the alarm")

    if hass.state == CoreState.running:
        hass.async_create_task(_bg_ensure_alarm_engine())
    else:

        @callback
        def _on_started_ensure_alarm_engine(_event) -> None:
            hass.async_create_task(_bg_ensure_alarm_engine())

        hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STARTED, _on_started_ensure_alarm_engine
        )

    # First entity platform in this integration. Forwarding has to be paired
    # with async_unload_platforms below, or a config-entry reload leaves the
    # old entity behind.
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def _async_entry_options_updated(hass, entry):
    await fstatscloud.async_configure_stats_scheduler(hass)
    # The family calendar entity appears, disappears or changes its editing
    # features without a reload (calendar.py).
    from homeassistant.helpers.dispatcher import async_dispatcher_send  # noqa: PLC0415

    from .calendar import SIGNAL_FAMILY_CALENDAR_OPTIONS  # noqa: PLC0415

    async_dispatcher_send(hass, SIGNAL_FAMILY_CALENDAR_OPTIONS)


async def async_unload_entry(hass, entry):
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    unsub = hass.data.get(DOMAIN, {}).pop("backup_daily_unsub", None)
    if callable(unsub):
        unsub()
    watch_unsub = hass.data.get(DOMAIN, {}).pop("system_automation_watch_unsub", None)
    if callable(watch_unsub):
        watch_unsub()
    expiry_unsub = hass.data.get(DOMAIN, {}).pop("expiry_sweep_unsub", None)
    if callable(expiry_unsub):
        expiry_unsub()
    fcamrelay.async_stop_address_watch(hass)
    for session_unsub in (hass.data.get(DOMAIN, {}).pop("push_session_unsubs", None) or {}).values():
        try:
            session_unsub()
        except (KeyError, ValueError):
            pass
    stats_unsub = hass.data.get(DOMAIN, {}).pop("stats_report_unsub", None)
    if callable(stats_unsub):
        stats_unsub()
    sched.async_cancel_all(hass)
    fcloud.async_unload(hass)
    await fremote.async_unload(hass)
    from . import family_calendar_push as fcalpush  # noqa: PLC0415

    fcalpush.async_cancel(hass)
    return unload_ok


async def async_remove_entry(hass, entry):
    """Finest is being removed: undo what is Finest's alone, and say what stays.

    Removed: its Home Assistant groups (limited members go back to Home
    Assistant's Users group, see member_access.async_release_all), its runtime
    people groups (group.finest_residents / group.finest_guests),
    packages/finest_webrtc.yaml and the configuration.yaml lines marked
    ``# added by Finest``. Kept, because they belong to the household now or
    removing them could break something: the Home Assistant users and people
    Finest created, its automations and scenes, custom_components/alarmo and
    Alarmo's setup, and a packages line Finest did not mark. A persistent
    notification lists both, with how to remove the rest
    (docs: get-started/install#when-you-remove-finest).

    Home Assistant calls this after unloading, but only while Finest's files
    are still installed; deleting them first (for example uninstalling in HACS
    before removing the integration) skips it, and limited members stay in
    their ``Finest:`` groups until moved by hand (docs/roles-and-authorization).
    """
    removed: list[str] = []
    kept: list[str] = []
    try:
        data = await _load_config_store(hass)
    except Exception:  # noqa: BLE001 - the groups still go
        data = None
    try:
        released = await fmember.async_release_all(hass, data)
        if isinstance(data, dict):
            await _persist_config_store(hass, data)
        count = len((released or {}).get("removed") or []) if isinstance(released, dict) else 0
        removed.append(
            f"Finest's Home Assistant groups{f' ({count})' if count else ''}; "
            "people in them are back in Home Assistant's own groups"
        )
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Finest: could not undo its Home Assistant groups on removal")
    for group_entity_id in (FINEST_RESIDENTS_GROUP, FINEST_GUESTS_GROUP):
        if hass.states.get(group_entity_id) is None:
            continue
        try:
            await hass.services.async_call(
                "group", "remove", {"object_id": group_entity_id.split(".", 1)[1]}, blocking=True
            )
            removed.append(group_entity_id)
        except Exception:  # noqa: BLE001 - runtime only: gone at the next restart anyway
            _LOGGER.debug("Finest: could not remove %s", group_entity_id, exc_info=True)
    try:
        from . import go2rtc_coturn as fwebrtc  # noqa: PLC0415

        files = await fwebrtc.async_remove_finest_files(hass)
        if files.get("package_removed"):
            removed.append(fwebrtc.HA_WEBRTC_PACKAGE_PATH)
        for line in files.get("removed_lines") or []:
            removed.append(f"configuration.yaml: {line.strip()}")
        if files.get("kept_include") and not files.get("removed_lines"):
            kept.append(
                "configuration.yaml: the packages line (Finest did not mark it as its own)"
            )
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Finest: could not remove its camera relay files")
    try:
        people = [
            p
            for section in (await fhachanges.async_build(hass))["sections"]
            if section["id"] == "people"
            for p in section["items"]
        ]
    except Exception:  # noqa: BLE001
        people = []
    if people:
        kept.append(
            "Home Assistant users and people Finest created: "
            + ", ".join(p["label"] for p in people)
            + " (Settings › People)"
        )
    kept.append("Automations and scenes Finest made (Settings › Automations & scenes)")
    if await hass.async_add_executor_job(
        os.path.isdir, hass.config.path("custom_components", "alarmo")
    ):
        kept.append("The alarm: custom_components/alarmo and the Alarmo integration")
    message = (
        "Finest removed: "
        + ("; ".join(removed) if removed else "nothing else")
        + ".\n\nStill here, remove by hand if you do not want them: "
        + "; ".join(kept)
        + ".\n\nhttps://docs.finest.rs/get-started/install#when-you-remove-finest"
    )
    _LOGGER.warning("Finest: %s", message.replace("\n\n", " "))
    try:
        from homeassistant.components import persistent_notification  # noqa: PLC0415

        persistent_notification.async_create(
            hass, message, title="Finest was removed", notification_id="finest_app_removed"
        )
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Finest: could not create the removal notification", exc_info=True)


def _sanitize_service_name(name: str) -> str:
    """Turn 'Stefan's iPhone' into 'stefans_iphone'."""
    import unicodedata
    name = str(name or "").strip().lower()
    name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    name = re.sub(r"[^a-z0-9]+", "_", name)
    name = name.strip("_")
    return name or "device"


def _split_device_name_base_and_suffix(name: str) -> tuple[str, int | None]:
    raw = str(name or "").strip()
    if not raw:
        return ("", None)
    m = re.match(r"^(.*?)(?:\s*-\s*(\d+))?$", raw)
    if not m:
        return (raw, None)
    base = str(m.group(1) or "").strip()
    suffix_raw = m.group(2)
    if not suffix_raw:
        return (base or raw, None)
    try:
        suffix = int(suffix_raw)
    except Exception:
        return (base or raw, None)
    return (base or raw, suffix if suffix >= 2 else None)


def _existing_device_names_for_username(
    hass, username: str, *, exclude_device_id: str = ""
) -> set[str]:
    tokens = hass.data.get(DOMAIN, {}).get("push_tokens", {}) or {}
    if not isinstance(tokens, dict):
        return set()
    wanted = _norm_username(username)
    exclude = str(exclude_device_id or "").strip()
    out: set[str] = set()
    for row in tokens.values():
        if not isinstance(row, dict):
            continue
        if _norm_username(row.get("username", "")) != wanted:
            continue
        did = str(row.get("device_id", "") or "").strip()
        if exclude and did == exclude:
            continue
        nm = str(row.get("device_name", "") or "").strip()
        if nm:
            out.add(nm.lower())
    return out


def _unique_device_name_for_username(
    hass,
    username: str,
    requested_name: str,
    *,
    exclude_device_id: str = "",
) -> str:
    wanted = str(requested_name or "").strip() or "iPhone"
    existing = _existing_device_names_for_username(
        hass, username, exclude_device_id=exclude_device_id
    )
    if not existing:
        return wanted

    wanted_lower = wanted.lower()
    if wanted_lower not in existing:
        return wanted

    base, _ = _split_device_name_base_and_suffix(wanted)
    base = base.strip() or wanted
    base_lower = base.lower()
    n = 2
    while True:
        candidate = f"{base} - {n}"
        if candidate.lower() not in existing:
            return candidate
        n += 1


def _effective_push_label(device_info: dict) -> str:
    pd = str(device_info.get("push_display_name", "") or "").strip()
    if pd:
        return pd
    return str(device_info.get("username", "") or "").strip()


def _device_id_slug_suffix(device_id: str) -> str:
    did = re.sub(r"[^a-z0-9]", "", str(device_id or "").lower())
    return did[-6:] if len(did) >= 6 else (did or "nodevice")


def _notify_service_slug_from_row(device_info: dict) -> str:
    """notify.<slug>: display label (or username) + device_name + short device_id suffix."""
    label = _effective_push_label(device_info)
    device_name = str(device_info.get("device_name", "") or "").strip()
    device_id = str(device_info.get("device_id", "") or "").strip()
    u_s = _sanitize_service_name(label) or "user"
    d_s = _sanitize_service_name(device_name) if device_name else "device"
    suf = _device_id_slug_suffix(device_id)
    slug = f"{u_s}_{d_s}_{suf}"
    return slug[:64].rstrip("_") or "device"


def _iter_all_candidate_notify_slugs(device_info: dict) -> list[str]:
    return [_notify_service_slug_from_row(device_info)]


def _notify_service_ui_schema(display_label: str, device_name: str) -> dict:
    """Service description for Developer Tools → Actions (message/title fields)."""
    uname = str(display_label or "").strip() or "User"
    return {
        "name": f"Finest: {uname}, {device_name or 'device'}",
        "description": f"Push notification to {device_name or 'this device'}.",
        "fields": {
            "message": {
                "name": "Message",
                "description": "Body text shown in the notification.",
                "required": True,
                "example": "The garage door has been open for 10 minutes.",
                "selector": {"text": {"multiline": True}},
            },
            "title": {
                "name": "Title",
                "description": "Notification title.",
                "required": False,
                "example": "Finest",
                "selector": {"text": {}},
            },
            "data": {
                "name": "Data",
                "description": "Optional payload (e.g. url, tag, group, subtitle, push).",
                "required": False,
                "example": {
                    "url": "/lovelace/cameras",
                    "tag": "backyard-motion",
                    "push": {"badge": 5},
                },
                "selector": {"object": {}},
            },
        },
    }


def _notify_slug_owners(hass) -> dict:
    """notify.<slug> services Finest registered -> the account each serves."""
    return hass.data.setdefault(DOMAIN, {}).setdefault("notify_slug_owners", {})


def _notify_slug_taken_by_someone_else(hass, slug: str, username: str) -> bool:
    """The slug is a service of another account, or not Finest's at all.

    A slug is built from strings the registering member chooses (display
    name, device name, install id suffix), so a member could reproduce
    another member's and replace or remove their notify service, or Home
    Assistant's own notify.mobile_app_<phone> (VARIANTS-5).
    """
    if not hass.services.has_service("notify", slug):
        return False
    owner = _notify_slug_owners(hass).get(slug)
    return owner is None or _norm_username(owner) != _norm_username(username)


def _remove_notify_services_for_device(hass, device_info: dict) -> None:
    """Drop notify.<slug> services for this device (no deliverable token)."""
    username = str(device_info.get("username") or "")
    for slug in _iter_all_candidate_notify_slugs(device_info):
        if _notify_slug_taken_by_someone_else(hass, slug, username):
            continue
        if hass.services.has_service("notify", slug):
            hass.services.async_remove("notify", slug)
            _notify_slug_owners(hass).pop(slug, None)


def _has_push_target(info: dict | None) -> bool:
    """The row can be pushed to: it reported a push key for the relay, or
    (an app build from before the relay) a raw APNs or FCM token, which only
    the local mobile_app channel can still use."""
    if not isinstance(info, dict):
        return False
    return bool(
        str(info.get("push_public_key") or "").strip()
        or str(info.get("apns_token") or "").strip()
        or str(info.get("fcm_token") or "").strip()
    )


def _push_row_rank(info: dict) -> tuple:
    """Signed in, then sealable by the relay, then the latest to check in."""

    def _ts(raw) -> float:
        try:
            return float(raw or 0)
        except (TypeError, ValueError):
            return 0.0

    return (
        not info.get("logged_out"),
        frelay.device_ready(info),
        _ts(info.get("last_seen_at")) or _ts(info.get("registered_at")),
    )


def _same_physical_install(row: dict, current: dict) -> bool:
    """Whether two push rows are the same phone: a device token or push key
    in common, which only that phone has."""
    for field in ("apns_token", "fcm_token", "push_public_key"):
        a = str(row.get(field) or "").strip()
        b = str(current.get(field) or "").strip()
        if a and b and a == b:
            return True
    return False


def _foreign_push_row(row, username: str) -> bool:
    """A row under this key that belongs to another account (LEADS-INTEGRATION-8).

    The key is ``f"{username}_{device_id}"``, so ``ana`` with install id
    ``maria_X`` addresses ``ana_maria``'s row ``ana_maria_X``.
    """
    return isinstance(row, dict) and bool(row.get("username")) and _norm_username(
        row.get("username")
    ) != _norm_username(username)


def _retire_other_rows_for_install(
    hass, tokens: dict, current_key: str, current: dict
) -> list[str]:
    """The install now belongs to ``current``; its rows under any other
    account stop receiving pushes, and say so.

    A soft logout, like ``_mark_stored_push_device_logged_out``, minus the two
    things that belong to the install rather than the row: the snapshot key,
    and a notify service whose name the current row shares.
    """
    did = str(current.get("device_id") or "").strip()
    if not did:
        return []
    live_slug = _notify_service_slug_from_row(current)
    retired: list[str] = []
    for key, row in list(tokens.items()):
        if key == current_key or not isinstance(row, dict):
            continue
        if str(row.get("device_id") or "").strip() != did or row.get("logged_out"):
            continue
        if not _same_physical_install(row, current):
            # An install id alone is no proof: a member who learned another
            # phone's id switched its pushes off (WS-INIT-A-4).
            continue
        old = dict(row)
        old["logged_out"] = True
        old["logged_out_at"] = time.time()
        old["superseded_by"] = current_key
        for field in ("apns_token", "fcm_token", "push_public_key", "push_key_id"):
            old[field] = ""
        for slug in _iter_all_candidate_notify_slugs(row):
            if (
                slug != live_slug
                and hass.services.has_service("notify", slug)
                and not _notify_slug_taken_by_someone_else(
                    hass, slug, str(row.get("username") or "")
                )
            ):
                hass.services.async_remove("notify", slug)
        tokens[key] = old
        retired.append(key)
    if retired:
        _LOGGER.info(
            "Finest: phone %s… is now signed in as %s; its notifications for "
            "%d other account(s) on it were turned off",
            did[:12],
            current.get("username") or "?",
            len(retired),
        )
    return retired


def _current_push_rows(tokens: dict) -> list[dict]:
    """One row per install: the phone as it is now.

    A phone that signed in under another account keeps a row per account
    (``<username>_<install>``). Taking the first row found picked the oldest,
    which predates the relay on a phone set up before it, so every household
    alert to that phone went over its own connection and was never shown.
    """
    by_install: dict[str, list[dict]] = {}
    for info in tokens.values():
        if not isinstance(info, dict):
            continue
        did = str(info.get("device_id") or "").strip()
        if not did:
            continue
        rows = by_install.setdefault(did, [])
        for index, current in enumerate(rows):
            if _push_rows_are_one_install(info, current):
                if _push_row_rank(info) > _push_row_rank(current):
                    rows[index] = info
                break
        else:
            rows.append(info)
    return [row for rows in by_install.values() for row in rows]


def _push_rows_are_one_install(row: dict, current: dict) -> bool:
    """Two rows with one install id that really are one phone (SEC-53).

    The install id is whatever the caller sends, and owners can read every
    phone's. A second account that registered the owner's install id with a key
    of its own won the "one row per install" pick, and the owner's phone
    dropped out of every household alert. Rows collapse only on proof (a
    device token or push key in common, ``_same_physical_install``) or when
    one of them is signed out, which has no token left to compare and never
    outranks a signed-in row.
    """
    if _same_physical_install(row, current):
        return True
    return bool(row.get("logged_out")) or bool(current.get("logged_out"))


def _sync_notify_service_for_device(hass, device_info: dict) -> None:
    """Register notify.* when the device can be pushed to; otherwise remove notify.*."""
    if _has_push_target(device_info):
        _register_notify_service_for_device(hass, device_info)
    else:
        _remove_notify_services_for_device(hass, device_info)


async def _purge_push_tokens_for_username(hass, auth_username: str) -> None:
    """Remove stored push rows and notify services for a revoked HA login username."""
    wanted = _norm_username(auth_username)
    if not wanted:
        return
    tokens = hass.data[DOMAIN].get("push_tokens")
    if not isinstance(tokens, dict):
        return
    to_del = [
        k
        for k, di in list(tokens.items())
        if isinstance(di, dict)
        and _norm_username(str(di.get("username", "") or "")) == wanted
    ]
    for k in to_del:
        di = tokens.pop(k, None)
        if isinstance(di, dict):
            _remove_notify_services_for_device(hass, di)
    hass.data[DOMAIN]["push_tokens"] = tokens
    store = hass.data[DOMAIN].get("push_token_store")
    if store is not None:
        await store.async_save(tokens)


def _mobile_app_tracker_matches_registration(
    unique_id: str, registration_device_id: str
) -> bool:
    """Match HA entity_registry unique_id to Finest/mobile_app `device_id` (incl. suffixed forms)."""
    u = str(unique_id or "").strip().lower()
    d = str(registration_device_id or "").strip().lower()
    if not d:
        return False
    if u == d:
        return True
    if u.endswith("_" + d) or u.endswith("-" + d):
        return True
    return False


def _mobile_app_config_entry_for_registration(hass, registration_device_id: str):
    """The mobile_app config entry whose device tracker carries this registration id."""
    reg = er.async_get(hass)
    did = str(registration_device_id or "").strip()
    if not did:
        return None
    for entry in reg.entities.values():
        if entry.domain != "device_tracker":
            continue
        if entry.platform != "mobile_app":
            continue
        uid = str(entry.unique_id or "")
        if not _mobile_app_tracker_matches_registration(uid, did):
            continue
        ceid = entry.config_entry_id
        if ceid:
            return hass.config_entries.async_get_entry(ceid)
    return None


def _mobile_app_entry_user_id(entry) -> str:
    """The Home Assistant user who registered this mobile_app entry."""
    data = getattr(entry, "data", None)
    if not isinstance(data, dict):
        return ""
    return str(data.get("user_id") or "").strip()


async def _caller_may_manage_mobile_app_entry(
    hass, connection, msg, username: str, entry
) -> bool:
    """A phone's own registration, or an owner acting for the household (SEC-12).

    The three mobile_app commands used to check only that ``username`` was the
    session's, so any member who learned another member's registration id could
    remove that phone's Mobile App entry or unlink its tracker from its person.
    The entry records who registered it; that user, or an owner, may touch it.
    An entry with no recorded user is nobody's to remove but the owner's.
    """
    ws_user = getattr(connection, "user", None)
    registered_by = _norm_loose_id(_mobile_app_entry_user_id(entry))
    session_id = _norm_loose_id(str(getattr(ws_user, "id", "") or ""))
    if registered_by and session_id and registered_by == session_id:
        return True
    _, code, _err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code:
        return False
    # A co-owner acts for the household, not on the owner or another co-owner:
    # removing the owner's registration cuts their location and notifications
    # (SEC-51).
    raw_user_id = _mobile_app_entry_user_id(entry)
    if not raw_user_id:
        return True
    try:
        registered_user = await hass.auth.async_get_user(raw_user_id)
    except Exception:  # noqa: BLE001
        registered_user = None
    if registered_user is None:
        return True
    data = await _load_config_store(hass)
    if _username_matches_configured_owner_lists(
        {_norm_username(c) for c in _session_identity_candidates(registered_user)},
        _owner_usernames_from_data(data, hass=hass),
        _co_owner_usernames_from_data(data, hass=hass),
    ):
        return await _session_is_main_owner(hass, data, ws_user)
    return True


async def _remove_user_mobile_app_entries(hass, user) -> int:
    """Remove every Mobile App registration this user made (VARIANTS-2).

    A registration's webhook needs no token, so it outlives every session and
    the login itself. Not only the ones Finest knows about: a member may have
    registered another client with its own device id. Never raises.
    """
    uid = _norm_loose_id(str(getattr(user, "id", "") or ""))
    if not uid:
        return 0
    removed = 0
    try:
        entries = list(hass.config_entries.async_entries("mobile_app"))
    except Exception:  # noqa: BLE001
        _LOGGER.warning("Finest: could not list Mobile App registrations", exc_info=True)
        return 0
    for entry in entries:
        if _norm_loose_id(_mobile_app_entry_user_id(entry)) != uid:
            continue
        try:
            await hass.config_entries.async_remove(entry.entry_id)
            removed += 1
        except Exception:  # noqa: BLE001
            _LOGGER.warning(
                "Finest: could not remove a Mobile App registration of %s",
                getattr(user, "name", "") or uid,
                exc_info=True,
            )
    return removed


async def _async_remove_mobile_app_config_entry_for_registration(
    hass, registration_device_id: str
) -> bool:
    """Remove the mobile_app config entry for this registration device_id. Integration context only."""
    entry = _mobile_app_config_entry_for_registration(hass, registration_device_id)
    if entry is None:
        return False
    await hass.config_entries.async_remove(entry.entry_id)
    return True


def _finest_mobile_app_entry_device_id(entry) -> str:
    data = getattr(entry, "data", None)
    if not isinstance(data, dict):
        return ""
    return str(data.get("device_id") or "").strip().lower()


def _finest_mobile_app_entry_device_name(entry) -> str:
    data = getattr(entry, "data", None)
    if not isinstance(data, dict):
        return ""
    return str(data.get("device_name") or "").strip()


def _finest_mobile_app_entry_is_finest(entry) -> bool:
    data = getattr(entry, "data", None)
    if not isinstance(data, dict):
        return False
    app_name = str(data.get("app_name") or "").strip().casefold()
    app_id = str(data.get("app_id") or "").strip().casefold()
    if app_name == "finest":
        return True
    # Bundle ids / legacy slug app_ids used by Finest.
    if "finest" in app_id:
        return True
    return False


def _known_ha_registration_device_ids(hass) -> set[str]:
    """All ``ha_registration_device_id`` / push ``device_id`` values still enrolled."""
    out: set[str] = set()
    tokens = hass.data.get(DOMAIN, {}).get("push_tokens", {}) or {}
    if not isinstance(tokens, dict):
        return out
    for info in tokens.values():
        if not isinstance(info, dict):
            continue
        for key in ("ha_registration_device_id", "device_id"):
            did = str(info.get(key) or "").strip().lower()
            if did:
                out.add(did)
    return out


async def _async_cleanup_orphan_finest_mobile_app_entries(
    hass,
    *,
    keep_registration_device_id: str,
    device_name: str = "",
    only_user_id: str | None = None,
) -> int:
    """Remove orphan Finest mobile_app integrations left by reminted device ids.

    Keeps the entry for [keep_registration_device_id]. Removes other Finest entries
    that share the same device_name when that registration id is not referenced by
    any current push enrollment (so a second active phone is not removed).
    With ``only_user_id``, only entries that user registered are candidates
    (SEC-12): a member cleaning up their own phone cannot reach another member's.
    """
    keep = str(keep_registration_device_id or "").strip().lower()
    if not keep:
        return 0
    wanted_name = str(device_name or "").strip().casefold()
    only_uid = _norm_loose_id(only_user_id) if only_user_id else ""
    known = _known_ha_registration_device_ids(hass)
    known.add(keep)
    removed = 0
    for entry in list(hass.config_entries.async_entries("mobile_app")):
        if not _finest_mobile_app_entry_is_finest(entry):
            continue
        did = _finest_mobile_app_entry_device_id(entry)
        if not did or did == keep:
            continue
        if did in known:
            continue
        if only_uid and _norm_loose_id(_mobile_app_entry_user_id(entry)) != only_uid:
            continue
        if wanted_name:
            entry_name = _finest_mobile_app_entry_device_name(entry).casefold()
            if entry_name and entry_name != wanted_name:
                # Keep a second phone with a different full name; still drop bare
                # OS leftovers ("iPhone") when the kept install is "Alex iPhone".
                if not (
                    wanted_name.endswith(entry_name)
                    and len(wanted_name) > len(entry_name)
                    and wanted_name[-len(entry_name) - 1] in " -_'"
                ):
                    continue
        try:
            await hass.config_entries.async_remove(entry.entry_id)
            removed += 1
            _LOGGER.info(
                "Finest: removed a leftover Mobile App device (%s, %s)",
                did,
                _finest_mobile_app_entry_device_name(entry),
            )
        except Exception:
            _LOGGER.exception(
                "Finest: could not remove the leftover Mobile App device %s",
                getattr(entry, "entry_id", "?"),
            )
    return removed


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/cleanup_orphan_mobile_app_devices",
        vol.Required("username"): str,
        vol.Required("registration_device_id"): str,
        vol.Optional("device_name", default=""): str,
    }
)
@websocket_api.async_response
async def ws_cleanup_orphan_mobile_app_devices(hass, connection, msg):
    """Drop orphan Finest mobile_app integrations for this install (same phone, old ids)."""
    username = msg["username"]
    registration_device_id = str(msg.get("registration_device_id", "") or "").strip()
    device_name = str(msg.get("device_name", "") or "").strip()
    ws_user = getattr(connection, "user", None)
    if ws_user is None:
        connection.send_error(
            msg["id"], "user_not_found", "You are not signed in."
        )
        return
    preferred_norm = _norm_username(username)
    if not preferred_norm or not registration_device_id:
        connection.send_error(
            msg["id"],
            "invalid_request",
            "The account or device is missing.",
        )
        return
    cands = await _session_own_names(hass, ws_user)
    if not any(_norm_username(c) == preferred_norm for c in cands):
        connection.send_error(
            msg["id"],
            "forbidden",
            "This request is for a different account than the one signed in.",
        )
        return
    # Owners may tidy the whole household; everyone else only what they
    # registered themselves (SEC-12).
    _, owner_code, _err = await _authorize_owner_or_error(
        hass, connection, msg, username
    )
    # The whole household for the owner only: a co-owner's sweep would take the
    # owner's old registrations with it (SEC-51).
    whole_household = not owner_code and await _session_is_main_owner(
        hass, await _load_config_store(hass), ws_user
    )
    only_user_id = None if whole_household else str(getattr(ws_user, "id", "") or "")
    if only_user_id == "":
        connection.send_result(msg["id"], {"removed": 0})
        return
    try:
        removed = await _async_cleanup_orphan_finest_mobile_app_entries(
            hass,
            keep_registration_device_id=registration_device_id,
            device_name=device_name,
            only_user_id=only_user_id,
        )
    except Exception as err:
        _LOGGER.exception("Finest: could not clean up leftover Mobile App devices")
        connection.send_error(
            msg["id"],
            "cleanup_failed",
            f"Could not clean up old devices. Try again later. (details: {err})",
        )
        return
    connection.send_result(msg["id"], {"removed": int(removed)})


async def _async_remove_device_tracker_from_storage_persons(
    hass, device_tracker_entity_id: str
) -> None:
    """Strip a tracker from person storage (HA also adds it via async_add_user_device_tracker)."""
    dt = str(device_tracker_entity_id or "").strip().lower()
    if not dt.startswith("device_tracker."):
        return
    storage_coll = _person_storage_collection(hass)
    if storage_coll is None:
        return
    for person in storage_coll.async_items():
        trackers = list(person.get(CONF_DEVICE_TRACKERS) or [])
        if not any(str(t).strip().lower() == dt for t in trackers):
            continue
        next_trackers = [t for t in trackers if str(t).strip().lower() != dt]
        pid = person.get(CONF_ID)
        if not pid:
            continue
        try:
            await storage_coll.async_update_item(
                pid, {CONF_DEVICE_TRACKERS: next_trackers}
            )
        except Exception:
            _LOGGER.exception(
                "Finest: could not remove the tracker %s from person %s",
                dt,
                pid,
            )


async def _async_unlink_mobile_tracker_from_user_by_registration(
    hass, registration_device_id: str
) -> tuple[bool, str]:
    reg = er.async_get(hass)
    did = str(registration_device_id or "").strip()
    if not did:
        return False, ""
    target_entity_id = ""
    target_user_id = None
    for entry in reg.entities.values():
        if entry.domain != "device_tracker":
            continue
        if entry.platform != "mobile_app":
            continue
        uid = str(entry.unique_id or "")
        if not _mobile_app_tracker_matches_registration(uid, did):
            continue
        target_entity_id = str(entry.entity_id or "").strip().lower()
        target_user_id = getattr(entry, "user_id", None)
        break
    if not target_entity_id:
        return False, ""
    await _async_remove_device_tracker_from_storage_persons(hass, target_entity_id)
    if not target_user_id:
        return True, target_entity_id
    try:
        reg.async_update_entity(target_entity_id, user_id=None)
        return True, target_entity_id
    except Exception:
        _LOGGER.exception(
            "Finest: could not unlink the phone tracker %s", target_entity_id
        )
        return False, target_entity_id


async def _remove_stored_push_device(hass, username: str, device_id: str) -> bool:
    """Drop one push token row (and notify.*) if present. Persists the store."""
    key = f"{_norm_username(username)}_{device_id}"
    tokens = hass.data[DOMAIN].get("push_tokens")
    if not isinstance(tokens, dict):
        return False
    if _foreign_push_row(tokens.get(key), username):
        return False
    di = tokens.pop(key, None)
    if di is None:
        return False
    if isinstance(di, dict):
        _remove_notify_services_for_device(hass, di)
    hass.data[DOMAIN]["push_tokens"] = tokens
    store = hass.data[DOMAIN].get("push_token_store")
    if store is not None:
        await store.async_save(tokens)
    await _forget_snapshot_device_key(hass, device_id, username)
    return True


async def _forget_snapshot_device_key(hass, device_id: str, username: str = "") -> None:
    """A phone that stops receiving pushes stops opening their pictures.

    Belt and braces: the key is also tied to the session that enrolled it
    (snapshot_access), which a sign-out usually removes. Never fails the
    sign-out it rides on.

    Only the key of the account whose row this is: an install id is the
    caller's to choose, and signing out a row of one's own with another
    phone's id used to retire that phone's key too (SEC-53).
    """
    user_id = ""
    if username:
        try:
            user = await _get_ha_user_for_username(hass, username)
            user_id = str(getattr(user, "id", "") or "")
        except Exception:  # noqa: BLE001 - no such login: nothing of theirs to keep
            user_id = ""
    try:
        await fsnapshotaccess.async_forget_device(hass, device_id, user_id=user_id)
    except Exception:
        _LOGGER.debug(
            "Finest App: forgetting snapshot key for %s failed",
            device_id,
            exc_info=True,
        )


async def _mark_stored_push_device_logged_out(hass, username: str, device_id: str) -> bool:
    """Keep the panel row; stop push. Soft logout — do not drop perDevice."""
    un = _norm_username(username)
    did = str(device_id or "").strip()
    if not un or not did:
        return False
    key = f"{un}_{did}"
    tokens = hass.data[DOMAIN].get("push_tokens")
    if not isinstance(tokens, dict):
        return False
    di = tokens.get(key)
    if not isinstance(di, dict) or _foreign_push_row(di, un):
        return False
    di = dict(di)
    di["logged_out"] = True
    di["logged_out_at"] = time.time()
    di["apns_token"] = ""
    di["fcm_token"] = ""
    di["push_public_key"] = ""
    di["push_key_id"] = ""
    _remove_notify_services_for_device(hass, di)
    await _forget_snapshot_device_key(hass, did, un)
    tokens[key] = di
    hass.data[DOMAIN]["push_tokens"] = tokens
    store = hass.data[DOMAIN].get("push_token_store")
    if store is not None:
        await store.async_save(tokens)
    _watch_push_row_session(hass, key, di)
    return True


def _watch_push_row_session(hass, key: str, row: dict) -> None:
    """Mark ``row`` logged out when Home Assistant revokes its session.

    One watch per row key; a new registration replaces the old watch, and a
    row that is logged out or names no session has none.
    """
    unsubs = hass.data[DOMAIN].setdefault("push_session_unsubs", {})
    old = unsubs.pop(key, None)
    if old is not None:
        try:
            old()
        except (KeyError, ValueError):
            pass
    rid = fpushsession.row_session_id(row)
    if not rid or row.get("logged_out"):
        return

    @callback
    def _revoked() -> None:
        # Home Assistant drops its own set of callbacks for this token as it
        # calls them, so this watch is spent: forget it, do not unregister it.
        unsubs.pop(key, None)
        hass.async_create_task(_mark_push_row_logged_out_for_session(hass, key, rid))

    unsubs[key] = hass.auth.async_register_revoke_token_callback(rid, _revoked)
    if fpushsession.session_gone(hass, row):
        # Revoked while the registration was still being saved: the callback
        # above will never run.
        unsubs.pop(key)()
        hass.async_create_task(_mark_push_row_logged_out_for_session(hass, key, rid))


async def _mark_push_row_logged_out_for_session(hass, key: str, rid: str) -> bool:
    """The soft logout, for the row at ``key`` while it still belongs to ``rid``.

    A phone that signed in again carries a new session; the old one ending
    later must not sign the new one out.
    """
    tokens = hass.data[DOMAIN].get("push_tokens")
    row = tokens.get(key) if isinstance(tokens, dict) else None
    if not isinstance(row, dict) or row.get("logged_out"):
        return False
    if fpushsession.row_session_id(row) != rid:
        return False
    marked = await _mark_stored_push_device_logged_out(
        hass, str(row.get("username") or ""), str(row.get("device_id") or "")
    )
    if marked:
        _LOGGER.info(
            "Finest: phone %s… of %s signed out of this home, so it gets no more "
            "notifications from it",
            str(row.get("device_id") or "")[:12],
            row.get("username"),
        )
    return marked


async def _sweep_push_rows_without_session(hass) -> None:
    """At start: log out every push row whose sign-in has already ended, and
    watch the rest.

    A row naming its session is judged by that session alone. A row from
    before ``refresh_token_id`` is logged out only when its user (matched by
    login name, and only on a single match) holds no Finest session at all.
    """
    tokens = hass.data[DOMAIN].get("push_tokens")
    if not isinstance(tokens, dict):
        return
    users = None
    for key, row in list(tokens.items()):
        if not isinstance(row, dict) or row.get("logged_out"):
            continue
        rid = fpushsession.row_session_id(row)
        if rid:
            if fpushsession.session_gone(hass, row):
                await _mark_push_row_logged_out_for_session(hass, key, rid)
            else:
                _watch_push_row_session(hass, key, row)
            continue
        wanted = _norm_username(row.get("username"))
        if not wanted:
            continue
        if users is None:
            try:
                users = [
                    u for u in await hass.auth.async_get_users() if not u.system_generated
                ]
            except Exception:
                _LOGGER.debug("Finest: could not list users for the push sweep", exc_info=True)
                return
        matches = [
            u
            for u in users
            if any(_norm_username(c) == wanted for c in _user_login_candidates(u, ""))
        ]
        if len(matches) != 1:
            continue
        if fpushsession.user_has_finest_session(matches[0], FINEST_CLIENT_IDS):
            continue
        if await _mark_stored_push_device_logged_out(
            hass, str(row.get("username") or ""), str(row.get("device_id") or "")
        ):
            _LOGGER.info(
                "Finest: phone %s… of %s has no sign-in on this home, so it gets "
                "no more notifications from it",
                str(row.get("device_id") or "")[:12],
                row.get("username"),
            )


async def _async_remove_finest_mobile_apps_for_ids(
    hass, registration_ids, *, users=()
) -> None:
    """Remove Finest's Mobile App registrations with these ids that belong to ``users``.

    The ids come from the person's own rows, which a member can write, and Home
    Assistant shows everyone's: somebody else's phone named there was removed
    along with them (SEC-75). A registration whose user is gone may go.
    """
    own = {str(getattr(u, "id", "") or "") for u in users if u is not None} - {""}
    for rid in registration_ids or []:
        rid_s = str(rid or "").strip()
        if not rid_s:
            continue
        found = _mobile_app_config_entry_for_registration(hass, rid_s)
        if found is not None and not _finest_mobile_app_entry_is_finest(found):
            # Only Finest's registrations: a row could name another app's,
            # such as the owner's Home Assistant app (WS-INIT-A-5).
            continue
        if found is not None:
            holder = str((getattr(found, "data", None) or {}).get("user_id") or "")
            if holder and holder not in own:
                try:
                    alive = await hass.auth.async_get_user(holder) is not None
                except Exception:  # noqa: BLE001 - cannot tell: leave it
                    alive = True
                if alive:
                    continue
        try:
            await _async_remove_mobile_app_config_entry_for_registration(hass, rid_s)
        except Exception:
            _LOGGER.debug(
                "Finest App: mobile_app remove failed for %s",
                rid_s[:16],
                exc_info=True,
            )


def _registration_ids_for_user_installs(
    hass, entry: dict, username: str, device_id: str | None = None
) -> tuple[set[str], str]:
    """HA mobile_app registration ids (+ a display label) for one or all installs."""
    un = _norm_username(username)
    ids: set[str] = set()
    label = ""
    wanted = str(device_id or "").strip()
    tokens = hass.data.get(DOMAIN, {}).get("push_tokens") or {}
    if isinstance(tokens, dict):
        for info in tokens.values():
            if not isinstance(info, dict):
                continue
            if _norm_username(info.get("username")) != un:
                continue
            did = str(info.get("device_id") or "").strip()
            if wanted and did != wanted:
                continue
            rid = str(info.get("ha_registration_device_id") or "").strip()
            if rid:
                ids.add(rid)
            if wanted or not label:
                label = str(
                    info.get("push_display_name") or info.get("device_name") or ""
                ).strip()
    if isinstance(entry, dict):
        merged = _load_merged_config(entry)
        pd = merged.get("perDevice") if isinstance(merged.get("perDevice"), dict) else {}
        for kid, slot in pd.items():
            if wanted and str(kid).strip() != wanted:
                continue
            if not isinstance(slot, dict):
                continue
            rid = str(slot.get("haMobileRegistrationDeviceId") or "").strip()
            if rid:
                ids.add(rid)
    return ids, label


def _registration_ids_referenced_by_other_installs(
    hass, entry: dict, *, device_id: str
) -> set[str]:
    """Registration ids some install *other* than [device_id] is still using.

    The two ids have different lifetimes. ``ha_registration_device_id`` is the
    HA ``mobile_app`` registration, which the app keeps stable per configured
    home and reuses across launches so a phone does not spawn a second
    integration. The Finest ``device_id`` is per install, and the app remints it
    whenever it cannot read the stored one -- a locked Keychain, or an item
    written under a different accessibility than the lookup asks for.

    One phone therefore ends up owning several installs, identically named,
    that all point at a single ``mobile_app`` config entry. Removing one of
    those installs must not take the entry the live one is registered through,
    which is the same reason
    [_async_cleanup_orphan_finest_mobile_app_entries] refuses to touch ids that
    are still enrolled.

    Push rows are read across every username on purpose: a second login on the
    same phone is another live reference, not this caller's to remove.
    """
    skip = str(device_id or "").strip().lower()
    ids: set[str] = set()
    tokens = hass.data.get(DOMAIN, {}).get("push_tokens") or {}
    if isinstance(tokens, dict):
        for info in tokens.values():
            if not isinstance(info, dict):
                continue
            did = str(info.get("device_id") or "").strip().lower()
            if not did or did == skip:
                continue
            rid = str(info.get("ha_registration_device_id") or "").strip()
            if rid:
                ids.add(rid.lower())
    if isinstance(entry, dict):
        merged = _load_merged_config(entry)
        pd = merged.get("perDevice") if isinstance(merged.get("perDevice"), dict) else {}
        if isinstance(pd, dict):
            for kid, slot in pd.items():
                if str(kid).strip().lower() == skip:
                    continue
                if not isinstance(slot, dict):
                    continue
                rid = str(slot.get("haMobileRegistrationDeviceId") or "").strip()
                if rid:
                    ids.add(rid.lower())
    return ids


async def _end_install_sessions(
    hass, user, *, session_id: str, username: str, device_id: str, keep_session_id: str = ""
) -> int:
    """End the Home Assistant session one phone signed in with. Returns how many ended.

    The phone's push row names its session (push_session.py). A phone that never
    registered for push, or did so before rows named theirs, leaves nothing to
    tell its session by: then every Finest session of the person goes that no
    other phone of theirs accounts for, the caller's own excepted. The other
    phones stay signed in, and the removed one never does (SEC-75).
    """
    if user is None:
        return 0
    raw = getattr(user, "refresh_tokens", None) or {}
    sessions = {
        str(getattr(rt, "id", "") or ""): rt
        for rt in list(raw.values() if hasattr(raw, "values") else raw)
        if str(getattr(rt, "client_id", "") or "") in FINEST_CLIENT_IDS
    }
    if session_id:
        ending = [session_id] if session_id in sessions else []
    else:
        others = {
            fpushsession.row_session_id(row)
            for row in (hass.data.get(DOMAIN, {}).get("push_tokens") or {}).values()
            if isinstance(row, dict)
            and _norm_username(row.get("username")) == _norm_username(username)
            and str(row.get("device_id") or "").strip() != device_id
        }
        ending = [
            rid for rid in sessions if rid not in others and rid != keep_session_id
        ]
    ended = 0
    for rid in ending:
        try:
            # A callback in Home Assistant: nothing to await.
            hass.auth.async_remove_refresh_token(sessions[rid])
            ended += 1
        except Exception:  # noqa: BLE001 - one that fails must not keep the rest
            _LOGGER.exception("Finest: could not end a session of %s", username)
    return ended


async def _async_remove_person_install(
    hass,
    data: dict,
    storage_key: str,
    *,
    device_id: str,
    person_id: str,
    revoke_passkeys: bool = True,
    keep_session_id: str = "",
) -> bool:
    """Take one phone away from a person: passkey, session, pushes, registration.

    Saves ``data``. The order matters (SEC-75). The row is saved before the phone
    is told, because telling it writes the same store and a later save of the
    older copy erased the sign-out message. The phone is told before its session
    ends and its push row goes, because the relay sends nothing to a phone
    without them. Its session ends whether or not it heard.
    """
    did = str(device_id or "").strip()
    un = _norm_username(storage_key)
    entry = _get_user_entry(data, un)
    if not did or not un or not isinstance(entry, dict):
        return False
    reg_ids, device_label = _registration_ids_for_user_installs(
        hass, entry, un, device_id=did
    )
    # Computed before the target's own rows go, so "other" means other install
    # rather than whatever survived the removals below.
    shared_ids = _registration_ids_referenced_by_other_installs(
        hass, entry, device_id=did
    )
    push_row = (hass.data.get(DOMAIN, {}).get("push_tokens") or {}).get(f"{un}_{did}")
    session_id = fpushsession.row_session_id(push_row)
    if revoke_passkeys:
        pkauth.revoke_passkeys_for_device(
            entry, device_id=did, device_label=device_label
        )
    _remove_dashboard_per_device_install(entry, did)
    data[un] = entry
    await _persist_config_store(hass, data)

    try:
        await _notify_invite_permissions_state_change(
            hass,
            person_id,
            un,
            force_logout=True,
            target_device_ids=[did],
        )
    except Exception:
        _LOGGER.debug(
            "Finest App: targeted device kick failed for %s",
            did[:12],
            exc_info=True,
        )
    try:
        user = await _get_ha_user_for_guest_slot(hass, person_id, un)
    except Exception:  # noqa: BLE001 - no login, no session
        user = None
    await _end_install_sessions(
        hass,
        user,
        session_id=session_id,
        username=un,
        device_id=did,
        keep_session_id=keep_session_id,
    )
    await _remove_stored_push_device(hass, un, did)
    removable_ids = {
        rid for rid in reg_ids if str(rid).strip().lower() not in shared_ids
    }
    for rid in reg_ids - removable_ids:
        _LOGGER.debug(
            "Finest App: keeping mobile_app registration %s -- still used by "
            "another install of this device",
            str(rid)[:16],
        )
    await _async_remove_finest_mobile_apps_for_ids(hass, removable_ids, users=[user])
    return True


def _person_members_of_group(hass, group_id: str) -> list[str]:
    gid = str(group_id or "").strip().lower()
    if not gid.startswith("group."):
        return []
    state = hass.states.get(gid)
    if state is None:
        return []
    attrs = state.attributes or {}
    raw = attrs.get("entity_id") or []
    if not isinstance(raw, list):
        return []
    return [
        str(item).strip().lower()
        for item in raw
        if str(item or "").strip().lower().startswith("person.")
    ]


def _resolve_triggering_person_entity_id(
    hass,
    trigger_entity_id: str,
    trigger_from: str,
    trigger_to: str,
) -> str:
    eid = str(trigger_entity_id or "").strip().lower()
    if eid.startswith("person."):
        return eid
    if not eid.startswith("group."):
        return ""
    members = _person_members_of_group(hass, eid)
    if not members:
        return ""
    from_state = str(trigger_from or "").strip().lower()
    to_state = str(trigger_to or "").strip().lower()
    arrived = from_state == "not_home" and to_state == "home"
    left = from_state == "home" and to_state == "not_home"
    candidates: list[tuple] = []
    for pid in members:
        state = hass.states.get(pid)
        if state is None:
            continue
        current = str(state.state or "").strip().lower()
        if arrived and current == "home":
            candidates.append((state.last_changed, pid))
        elif left and current == "not_home":
            candidates.append((state.last_changed, pid))
    if not candidates:
        return ""
    candidates.sort(key=lambda row: row[0], reverse=True)
    return str(candidates[0][1])


def _presence_notification_title(
    sidecar_title: str, person_entity_id: str, hass
) -> str:
    base = str(sidecar_title or "").strip()
    name = _person_friendly_name(hass, person_entity_id)
    if not name:
        return base or "Finest"
    if name.lower() in base.lower():
        return base or name
    lowered = base.lower()
    if lowered.startswith("see you"):
        return f"See You, {name}"
    if lowered.startswith("welcome home"):
        return f"Welcome Home, {name}"
    return base or name


async def _username_for_person_entity_id(hass, person_entity_id: str) -> str:
    pid = str(person_entity_id or "").strip().lower()
    if not pid.startswith("person."):
        return ""
    data = await _load_config_store(hass)
    keys = _storage_keys_for_person_entity_id(data, pid, hass=hass)
    if keys:
        return _norm_username(keys[0])
    slug = _norm_username(pid.split(".", 1)[1])
    return slug or ""


async def _async_expand_target_usernames(hass, raw_targets: list) -> set[str]:
    """Map sidecar target usernames to every login/storage key that owns that person."""
    data = await _load_config_store(hass)
    expanded: set[str] = set()
    for raw in raw_targets or []:
        text = str(raw or "").strip()
        if not text:
            continue
        norm = _norm_username(text)
        if norm:
            expanded.add(norm)
        person_id = text.strip().lower()
        if not person_id.startswith("person."):
            slug = _normalize_invite_username(text) or person_id.replace(" ", "_")
            person_id = f"person.{slug}"
        for key in _storage_keys_for_person_entity_id(data, person_id, hass=hass):
            norm_key = _norm_username(key)
            if norm_key:
                expanded.add(norm_key)
    return {u for u in expanded if u}


def _push_username_matches_targets(token_username: str, target_users: set[str]) -> bool:
    """Whether a phone's login is one of the people picked.

    Exactly: ``_async_expand_target_usernames`` has already turned each pick into
    the person's own logins. Matching names that only look alike (``ana-b`` and
    ``anab``, ``ana`` and ``ana@b.com``) sent one person's messages to another.
    """
    token_norm = _norm_username(token_username)
    return bool(token_norm) and token_norm in target_users


async def _expand_push_targets_for_notification_config(
    hass, config: dict
) -> list[dict]:
    """Push token rows eligible for an automation notification fan-out."""
    tokens = hass.data.get(DOMAIN, {}).get("push_tokens", {}) or {}
    if not isinstance(tokens, dict):
        return []
    scope = str(config.get("scope") or "all_household").strip()
    target_users: set[str] = set()
    if scope == "selected_accounts":
        target_users = await _async_expand_target_usernames(
            hass, config.get("target_usernames") or []
        )
    target_devices = {
        str(d).strip().lower()
        for d in (config.get("target_device_ids") or [])
        if str(d or "").strip()
    }
    try:
        data = await _load_config_store(hass)
    except Exception:  # noqa: BLE001 - an alert is worth more than this filter
        _LOGGER.exception("Finest: could not check whose access is paused before a notification")
        data = {}
    out: list[dict] = []
    for info in _current_push_rows(tokens):
        did = str(info.get("device_id") or "").strip()
        if not _has_push_target(info):
            continue
        uname = str(info.get("username") or "")
        if fperm.entry_is_inactive(_get_user_entry(data, uname)):
            # Paused, ended or expired: no household news (SEC-75).
            continue
        if scope == "selected_accounts":
            if not target_users or not _push_username_matches_targets(uname, target_users):
                continue
        elif scope == "selected_devices":
            if did.lower() not in target_devices:
                continue
        out.append(info)
    return out


def _automation_key_from_notify_payload(top: dict, nested: dict | None) -> str:
    for source in (top, nested or {}):
        if not isinstance(source, dict):
            continue
        raw = str(
            source.get("automation_entity_id") or source.get("notification_key") or ""
        ).strip()
        if raw:
            return anotif.normalize_automation_key(raw)
    return ""


async def _is_automation_muted_for_username(
    hass, username: str, automation_key: str
) -> bool:
    if not automation_key:
        return False
    data = await _load_config_store(hass)
    entry = _get_user_entry(data, username)
    if not isinstance(entry, dict):
        return False
    cfg = entry.get("config")
    if not isinstance(cfg, dict):
        return False
    mutes = cfg.get("automationNotificationMutes")
    if not isinstance(mutes, dict):
        return False
    aid = automation_key.removeprefix("automation.")
    return bool(mutes.get(automation_key) or mutes.get(aid))


def _push_quota_fields(hass, device_id: str) -> dict:
    """Companion-style quota snapshot for API/panel responses."""
    view = pushquota.device_view(hass, device_id)
    return {
        "push_daily_limit": view["daily_limit"],
        "push_today_date": view["today_date"],
        "push_today_count": view["today_count"],
        "push_remaining_today": view["remaining_today"],
        "push_quota_exceeded": view["quota_exceeded"],
        "push_history_30d": view["history"],
    }


async def _send_remote_push_result(
    hass,
    device_info: dict,
    title: str,
    message: str,
    extra: dict | None,
    *,
    quota_exempt: bool = False,
) -> frelay.RelayResult | None:
    """The relay's answer, or None when the relay was not tried."""
    device_id = str(device_info.get("device_id") or "").strip()
    if not quota_exempt and device_id:
        if not await pushquota.can_deliver(hass, device_id):
            _LOGGER.warning(
                "Finest: notification to device %s… not sent, because the "
                "daily limit of %d notifications per device was reached",
                device_id[:12],
                pushquota.DAILY_LIMIT,
            )
            return None
    # Everything remote goes through the relay, sealed to the install's key.
    # A row without a key belongs to an app build that predates the relay;
    # it still gets local delivery over the mobile_app channel, nothing else.
    if not frelay.device_ready(device_info):
        _LOGGER.info(
            "Finest: notification for phone %s… could not go through the "
            "notification service, because the phone has not finished setting "
            "up notifications. This is fixed the next time an up-to-date Finest "
            "app connects",
            device_id[:12] if device_id else "?",
        )
        return None
    result = await frelay.async_send(hass, device_info, title, message, extra or None)
    if result.delivered and not quota_exempt and device_id:
        await pushquota.record_delivery(hass, device_id)
    return result


async def _send_push_to_device_info(
    hass,
    device_info: dict,
    title: str,
    message: str,
    extra: dict | None,
    *,
    quota_exempt: bool = False,
) -> bool:
    # The relay first, the app's own connection as the fallback (push_route).
    async def send_remote(row: dict, t: str, m: str, x: dict | None):
        return await _send_remote_push_result(
            hass, row, t, m, x, quota_exempt=quota_exempt
        )

    return await fpushroute.deliver_alert(
        hass, device_info, title, message, extra, send_remote=send_remote
    )


def _register_finest_notify_service(hass) -> None:
    """Household fan-out notify service used by automations."""

    async def async_finest_notify(call):
        title = str(call.data.get("title", "Finest") or "Finest").strip()
        message = str(call.data.get("message", "") or "").strip()
        nested = call.data.get("data")
        extra: dict = {}
        if isinstance(nested, dict):
            extra = nested
        trigger_entity_id = str(call.data.get("trigger_entity_id") or "").strip()
        trigger_from = str(call.data.get("trigger_from") or "").strip()
        trigger_to = str(call.data.get("trigger_to") or "").strip()
        if isinstance(nested, dict):
            trigger_entity_id = trigger_entity_id or str(
                nested.get("trigger_entity_id") or ""
            ).strip()
            trigger_from = trigger_from or str(nested.get("trigger_from") or "").strip()
            trigger_to = trigger_to or str(nested.get("trigger_to") or "").strip()
        automation_key = _automation_key_from_notify_payload(call.data, extra)
        if not automation_key:
            automation_key = _automation_key_from_notify_payload(
                call.data, call.data
            )

        sidecar = await anotif.get_config(hass, automation_key)
        config = anotif.normalize_config(sidecar)
        # The stored sound (and, for household automations, the level) wins
        # over the call's own push: the app's enable sheet edits only this
        # config, so reading the call alone dropped those edits.
        extra = anotif.apply_to_push(extra, sidecar, automation_key)
        if not config.get("enabled", True):
            _LOGGER.debug(
                "Finest App: finest_app.notify skipped — disabled for %s",
                automation_key,
            )
            return
        if not message:
            message = str(config.get("message") or "").strip()
        if not title or title == "Finest":
            sidecar_title = str(config.get("title") or "").strip()
            if sidecar_title:
                title = sidecar_title

        # Last resort, for a caller that deliberately sends no text so the
        # household's own wording wins: a generated automation whose config has
        # since been deleted would otherwise push a blank notification. Only
        # consulted when nothing else resolved, so it can never override what a
        # household typed.
        if not message:
            message = str(call.data.get("fallback_message") or "").strip()
        if not title or title == "Finest":
            fallback_title = str(call.data.get("fallback_title") or "").strip()
            if fallback_title:
                title = fallback_title

        if not message:
            _LOGGER.debug(
                "Finest App: finest_app.notify skipped — no message for %s",
                automation_key,
            )
            return
        if config.get("scope") == "triggering_person":
            person_id = _resolve_triggering_person_entity_id(
                hass, trigger_entity_id, trigger_from, trigger_to
            )
            if not person_id:
                _LOGGER.debug(
                    "Finest App: finest_app.notify manual/no trigger context — "
                    "falling back to all_household (automation_key=%s)",
                    automation_key,
                )
                config = {**config, "scope": "all_household", "target_usernames": []}
            else:
                uname = await _username_for_person_entity_id(hass, person_id)
                if not uname:
                    _LOGGER.warning(
                        "Finest: notification not sent, because no Finest "
                        "account was found for %s",
                        person_id,
                    )
                    return
                config = {
                    **config,
                    "scope": "selected_accounts",
                    "target_usernames": [uname],
                }
                title = _presence_notification_title(
                    str(config.get("title") or title), person_id, hass
                )
        if not message:
            _LOGGER.warning(
                "Finest: notification for automation %s not sent, because "
                "the message is empty",
                automation_key,
            )
            return

        targets = await _expand_push_targets_for_notification_config(hass, config)
        doorbell_slug = str(call.data.get("doorbell_slug") or "").strip()
        if targets and doorbell_slug and config.get("scope") == "all_household":
            # A ring sent to the whole household reaches the people who may
            # open that door; anyone else gets it only by being named under
            # Selected people. Narrows, never widens.
            from . import ws_system_automations as fwsauto  # noqa: PLC0415

            targets = await fwsauto.async_doorbell_openers_only(
                hass, doorbell_slug, targets
            )
            if not targets:
                _LOGGER.info(
                    "Finest: doorbell %s rang, and nobody it goes to may open "
                    "the door, so no notification was sent",
                    doorbell_slug,
                )
                return
        if not targets:
            _LOGGER.warning(
                "Finest: notification for automation %s not sent, because "
                "nobody is set to receive it",
                automation_key,
            )
            _LOGGER.debug(
                "finest_app.notify has no push targets "
                "(automation_key=%s scope=%s targets=%s enrolled=%d)",
                automation_key,
                config.get("scope"),
                config.get("target_usernames"),
                len(hass.data.get(DOMAIN, {}).get("push_tokens", {}) or {}),
            )
            return

        quota_exempt = bool(call.data.get("quota_exempt"))

        async def _deliver(device_info: dict) -> str:
            uname = _norm_username(str(device_info.get("username") or ""))
            if automation_key and await _is_automation_muted_for_username(
                hass, uname, automation_key
            ):
                return "muted"
            ok = await _send_push_to_device_info(
                hass,
                device_info,
                title,
                message,
                extra or None,
                quota_exempt=quota_exempt,
            )
            return "delivered" if ok else "missed"

        # All phones at once: a phone reached only over its socket is counted
        # after the app confirms, which can take Home Assistant's whole window.
        outcomes = await asyncio.gather(*(_deliver(d) for d in targets))
        delivered = outcomes.count("delivered")
        muted = outcomes.count("muted")
        if delivered == 0 and muted < len(targets):
            # Every step that refuses a phone logs below WARNING, so without
            # this an alert that reached nobody left nothing to read. Raised,
            # so the automation's trace shows the step failed.
            raise HomeAssistantError(
                f"Finest: notification for automation {automation_key or '(none)'} "
                f"reached none of the {len(targets) - muted} phones it was meant for"
            )
        _LOGGER.info(
            "Finest: notification for automation %s sent to %d of %d devices",
            automation_key,
            delivered,
            len(targets),
        )

    if hass.services.has_service(DOMAIN, "notify"):
        hass.services.async_remove(DOMAIN, "notify")

    async def async_finest_notify_checked(call):
        # No user (Finest's automations), a Home Assistant administrator, or
        # a Finest owner or co-owner (FIX-REVIEW-6); residents and guests are
        # refused, as an admin service refused them (SEC-24).
        if await _service_called_by_member(hass, call):
            raise Unauthorized(context=call.context)
        return await async_finest_notify(call)

    hass.services.async_register(
        DOMAIN,
        "notify",
        async_finest_notify_checked,
        schema=vol.Schema(
            {
                vol.Optional("title", default="Finest"): str,
                vol.Required("message"): str,
                # Used only when neither the call nor the notification config
                # supplies text. See the resolution order above.
                vol.Optional("fallback_title"): str,
                vol.Optional("fallback_message"): str,
                vol.Optional("automation_entity_id"): str,
                vol.Optional("notification_key"): str,
                vol.Optional("trigger_entity_id"): str,
                vol.Optional("trigger_from"): str,
                vol.Optional("trigger_to"): str,
                # Bypass the daily push cap. Reserved for alerts where losing
                # the push is worse than any conceivable flood — the alarm.
                vol.Optional("quota_exempt", default=False): bool,
                # A doorbell's slug: sent to the whole household, the push
                # goes only to the people who may open that doorbell's door
                # (ws_system_automations.async_doorbell_openers_only).
                vol.Optional("doorbell_slug"): str,
                vol.Optional("data"): dict,
            }
        ),
    )
    async_set_service_schema(
        hass,
        DOMAIN,
        "notify",
        {
            "name": "Finest: notify household",
            "description": (
                "Send a push notification to enrolled Finest devices. "
                "Include automation_entity_id for per-account mute support."
            ),
            "fields": {
                "message": {
                    "name": "Message",
                    "required": True,
                    "selector": {"text": {"multiline": True}},
                },
                "title": {"name": "Title", "required": False, "selector": {"text": {}}},
                "automation_entity_id": {
                    "name": "Automation entity id",
                    "required": False,
                    "example": "automation.washing_machine",
                    "selector": {"text": {}},
                },
            },
        },
    )


def _register_finest_doorbell_service(hass) -> None:
    """``finest_app.doorbell_ring`` -- everything a ring does.

    The generated automation's whole body is a call to this. See
    ``doorbell_runtime`` for why: every step wants a timeout and none of them
    want a fixed delay, which YAML does not express.
    """

    async def async_doorbell_ring(call):
        slug = str(call.data.get("slug") or "").strip()
        row = None
        for candidate in fsysauto.list_wire_rows(hass):
            if (
                candidate["definition_id"] == fsysauto.DEFINITION_DOORBELL
                and candidate["slug"] == slug
            ):
                row = candidate
                break
        if row is None:
            _LOGGER.warning("Finest doorbell: there is no doorbell called %s", slug)
            return
        if not row.get("enabled"):
            # Switched off: nothing but its automation calls this (SEC-32).
            _LOGGER.debug("Finest doorbell: %s is switched off; ring ignored", slug)
            return

        instance = fdoorbell.DoorbellInstance.from_dict(row["instance"])
        if instance is None:
            _LOGGER.warning(
                "Finest doorbell: the settings of %s are incomplete, so it was "
                "skipped",
                slug,
            )
            return
        await fdoorbellrt.async_handle_ring(hass, instance)

    if hass.services.has_service(DOMAIN, "doorbell_ring"):
        hass.services.async_remove(DOMAIN, "doorbell_ring")

    async_register_admin_service(
        hass,
        DOMAIN,
        "doorbell_ring",
        async_doorbell_ring,
        schema=vol.Schema({vol.Required("slug"): str}),
    )
    async_set_service_schema(
        hass,
        DOMAIN,
        "doorbell_ring",
        {
            "name": "Finest: doorbell rang",
            "description": (
                "Handle a doorbell press: snapshot, notify, and unlock if the "
                "household's schedule allows it. Called by the generated "
                "doorbell automation; not meant to be called by hand."
            ),
            "fields": {
                "slug": {
                    "name": "Doorbell",
                    "required": True,
                    "selector": {"text": {}},
                }
            },
        },
    )


def _register_finest_alarm_triggered_service(hass) -> None:
    """``finest_app.alarm_triggered`` -- what a trip does beyond the siren.

    The generated alarm automation's whole body is a call to this. See
    ``alarm_runtime`` for why: the snapshot wants a timeout budget and the
    push body names what tripped, neither of which YAML expresses.
    """

    async def async_alarm_triggered(call):
        slug = str(call.data.get("slug") or "").strip()
        row = None
        for candidate in fsysauto.list_wire_rows(hass):
            if (
                candidate["definition_id"] == fsysauto.DEFINITION_ALARM
                and candidate["slug"] == slug
            ):
                row = candidate
                break
        if row is None:
            _LOGGER.warning("Finest alarm: there is no alarm called %s", slug)
            return
        if not row.get("enabled"):
            _LOGGER.debug("Finest alarm: %s is switched off; trip ignored", slug)
            return

        from . import alarm_engine as falarm

        instance = falarm.AlarmInstance.from_dict(row["instance"])
        if instance is None:
            _LOGGER.warning(
                "Finest alarm: the settings of %s are incomplete, so it was skipped",
                slug,
            )
            return
        panel = hass.states.get(instance.panel_entity_id)
        if panel is None or panel.state != "triggered":
            # Its automation fires on the panel going to triggered; a call
            # while it is not is not a trip (SEC-32).
            _LOGGER.warning(
                "Finest alarm: %s is not triggered, so no alarm was sent", slug
            )
            return
        await falarmrt.async_handle_triggered(hass, instance)

    if hass.services.has_service(DOMAIN, "alarm_triggered"):
        hass.services.async_remove(DOMAIN, "alarm_triggered")

    async_register_admin_service(
        hass,
        DOMAIN,
        "alarm_triggered",
        async_alarm_triggered,
        schema=vol.Schema({vol.Required("slug"): str}),
    )
    async_set_service_schema(
        hass,
        DOMAIN,
        "alarm_triggered",
        {
            "name": "Finest: alarm triggered",
            "description": (
                "Handle an alarm trip: snapshot, then a critical notification "
                "naming what tripped. Called by the generated alarm "
                "automation; not meant to be called by hand."
            ),
            "fields": {
                "slug": {
                    "name": "Alarm",
                    "required": True,
                    "selector": {"text": {}},
                }
            },
        },
    )


def _register_finest_alarm_presence_service(hass) -> None:
    """``finest_app.alarm_presence_event`` -- the presence automations' body.

    All four presence definitions compile to one call to this; the runtime
    in ``presence_engine`` owns the judgement (occupancy re-checks,
    skip-next, arm verdicts and their notifications), which YAML cannot
    express.
    """
    instance_types = {
        fpresence.DEFINITION_AUTO_AWAY: fpresence.AutoAwayInstance,
        fpresence.DEFINITION_DISARMED_AWAY: fpresence.DisarmedAwayInstance,
        fpresence.DEFINITION_NIGHT: fpresence.NightScheduleInstance,
        fpresence.DEFINITION_ARRIVAL: fpresence.ArrivalInstance,
    }

    async def async_alarm_presence_event(call):
        definition_id = str(call.data.get("definition_id") or "").strip()
        slug = str(call.data.get("slug") or "").strip()
        kind = str(call.data.get("kind") or "").strip()
        instance_type = instance_types.get(definition_id)
        if instance_type is None:
            _LOGGER.debug(
                "Finest alarm: unknown presence definition %s", definition_id
            )
            return
        row = None
        for candidate in fsysauto.list_wire_rows(hass):
            if (
                candidate["definition_id"] == definition_id
                and candidate["slug"] == slug
            ):
                row = candidate
                break
        if row is None:
            _LOGGER.warning(
                "Finest alarm: there is no %s automation called %s",
                definition_id,
                slug,
            )
            return
        if not row.get("enabled"):
            # The automation is off. Nothing but that automation calls this, so
            # a call for a row that is off did not come from it.
            _LOGGER.debug(
                "Finest alarm: %s/%s is switched off, so the event was ignored",
                definition_id,
                slug,
            )
            return
        instance = instance_type.from_dict(row["instance"])
        if instance is None:
            _LOGGER.warning(
                "Finest alarm: the settings of %s/%s are incomplete, so it was "
                "skipped",
                definition_id,
                slug,
            )
            return
        await fpresence.async_handle_presence_event(
            hass, definition_id, instance, kind
        )

    if hass.services.has_service(DOMAIN, "alarm_presence_event"):
        hass.services.async_remove(DOMAIN, "alarm_presence_event")

    async_register_admin_service(
        hass,
        DOMAIN,
        "alarm_presence_event",
        async_alarm_presence_event,
        schema=vol.Schema(
            {
                vol.Required("definition_id"): str,
                vol.Required("slug"): str,
                vol.Required("kind"): str,
            }
        ),
    )
    async_set_service_schema(
        hass,
        DOMAIN,
        "alarm_presence_event",
        {
            "name": "Finest: alarm presence event",
            "description": (
                "Handle a presence-automation trip (auto-arm, disarmed-"
                "while-away, night schedule, arrival). Called by the "
                "generated automations; not meant to be called by hand."
            ),
            "fields": {
                "definition_id": {
                    "name": "Definition",
                    "required": True,
                    "selector": {"text": {}},
                },
                "slug": {
                    "name": "Instance",
                    "required": True,
                    "selector": {"text": {}},
                },
                "kind": {
                    "name": "Event kind",
                    "required": True,
                    "selector": {"text": {}},
                },
            },
        },
    )


async def _service_called_by_member(hass, call) -> bool:
    """True when a signed-in member made this service call: neither a Home
    Assistant administrator nor a configured Finest owner or co-owner (by the
    session's own identity). Automations call with no user.

    Owners and co-owners count with administrators (FIX-REVIEW-6): an owner
    can already save an automation that sends the same notification with no
    user attached, so cutting their own scripts and dashboard buttons protected
    nothing and broke them. Residents and guests stay cut.
    """
    user_id = getattr(call.context, "user_id", None)
    if not user_id:
        return False
    user = await hass.auth.async_get_user(user_id)
    if user is None:
        return True
    if user.is_admin:
        return False
    try:
        data = await _load_config_store(hass)
        return not _session_is_configured_owner_or_co_owner(data, user, hass=hass)
    except Exception:  # noqa: BLE001 - no answer is "member"
        return True


def _register_notify_service_for_device(hass, device_info: dict) -> None:
    """Register a notify.<slug> service for a single device (expects a non-empty token)."""
    device_name = str(device_info.get("device_name", "") or "").strip()
    username = str(device_info.get("username", "") or "").strip()
    device_id = str(device_info.get("device_id", "") or "").strip()
    apns_token = str(device_info.get("apns_token", "") or "").strip()
    fcm_token = str(device_info.get("fcm_token", "") or "").strip()

    platform_reg = str(device_info.get("platform") or "ios").lower()

    service_name = _notify_service_slug_from_row(device_info)
    for old_slug in _iter_all_candidate_notify_slugs(device_info):
        if (
            old_slug != service_name
            and hass.services.has_service("notify", old_slug)
            and not _notify_slug_taken_by_someone_else(hass, old_slug, username)
        ):
            hass.services.async_remove("notify", old_slug)

    async def async_send(call):
        title = str(call.data.get("title", "Finest") or "Finest").strip()
        message = str(call.data.get("message", "") or "").strip()
        if not message:
            _LOGGER.warning(
                "Finest: notify.%s did not send anything, because the message is "
                "empty. Put the message text in the message field, next to the title",
                service_name,
            )
            _LOGGER.debug(
                "notify.%s service data keys: %s", service_name, list(call.data.keys())
            )
            return
        raw = call.data.get("data")
        extra: dict = {}
        if isinstance(raw, dict):
            extra = raw
        elif raw is not None:
            _LOGGER.debug("Finest App notify.%s: ignoring non-dict data: %r", service_name, raw)
        called_by_member = await _service_called_by_member(hass, call)
        if called_by_member:
            # Home Assistant runs notify.* for any signed-in user. A member's
            # call is a plain message: none of the keys that steer the app.
            if fpushpayload.is_location_request(message):
                return
            extra = fpushpayload.member_data(extra)
            # Their own small allowance, never the household's (WS-INIT-A-3).
            if not await pushquota.can_deliver_member(hass, device_id):
                _LOGGER.warning(
                    "Finest: notify.%s did not send: members have sent this phone "
                    "%d notifications today",
                    service_name,
                    pushquota.MEMBER_DAILY_LIMIT,
                )
                return
        automation_key = _automation_key_from_notify_payload(call.data, extra)
        if automation_key and await _is_automation_muted_for_username(
            hass, _norm_username(username), automation_key
        ):
            _LOGGER.info(
                "Finest: notify.%s did not send, because this person turned off "
                "notifications from automation %s",
                service_name,
                automation_key,
            )
            return
        _LOGGER.debug(
            "Finest App: notify.%s delivering (message_len=%d extra_keys=%s)",
            service_name,
            len(message),
            list(extra.keys()) if extra else [],
        )

        async def _send_for(di: dict) -> bool:
            sent = await _send_push_to_device_info(
                hass, di, title, message, extra or None,
                # A member's push uses its own allowance, counted below.
                quota_exempt=called_by_member,
            )
            if sent and called_by_member:
                await pushquota.record_member_delivery(hass, device_id)
            return sent

        tokens = hass.data[DOMAIN].get("push_tokens", {})
        storage_key = f"{_norm_username(username)}_{device_id}"
        di = tokens.get(storage_key)
        if di is None:
            _LOGGER.warning(
                "Finest: notify.%s did not send, because device %s… is no "
                "longer set up for notifications",
                service_name,
                device_id[:12] if device_id else "?",
            )
            return

        if not frelay.available(hass):
            webhook_id = localpush.mobile_app_webhook_id_for_device(hass, di)
            local_channel = (
                localpush.mobile_app_local_push_channel(hass, webhook_id)
                if webhook_id
                else None
            )
            if local_channel is None:
                _LOGGER.warning(
                    "Finest: notify.%s cannot reach the phone yet, because this "
                    "home is not connected to Finest yet. "
                    "Finest keeps trying automatically",
                    service_name,
                )
                _LOGGER.debug(
                    "Finest App: home registration state: %s",
                    fhomeid.state(hass).get("last_error") or "pending",
                )
                return

        ok = await _send_for(di)
        if ok:
            _LOGGER.info(
                "Finest: notify.%s sent the notification to device %s…",
                service_name,
                device_id[:12] if device_id else "?",
            )
        else:
            _LOGGER.warning(
                "Finest: notify.%s could not send the notification to device %s…",
                service_name,
                device_id[:12] if device_id else "?",
            )
        return

    if _notify_slug_taken_by_someone_else(hass, service_name, username):
        _LOGGER.warning(
            "Finest: notify.%s already belongs to someone else, so %s's phone "
            "did not get it",
            service_name,
            username or "?",
        )
        return
    # Remove old registration if exists (token refresh), then re-register
    if hass.services.has_service("notify", service_name):
        hass.services.async_remove("notify", service_name)
    _notify_slug_owners(hass)[service_name] = _norm_username(username)

    hass.services.async_register(
        "notify",
        service_name,
        async_send,
        schema=vol.Schema({
            vol.Optional("title", default="Finest"): str,
            vol.Required("message"): str,
            vol.Optional("data"): dict,
        }),
    )
    async_set_service_schema(
        hass,
        "notify",
        service_name,
        _notify_service_ui_schema(_effective_push_label(device_info), device_name),
    )
    has_token = _has_push_target(device_info)
    can_deliver = frelay.device_ready(device_info) and frelay.available(hass)
    if not has_token:
        _LOGGER.debug(
            "Finest App: _register_notify_service_for_device called without token "
            "(notify.%s / %s)",
            service_name,
            device_name,
        )
    elif not can_deliver:
        # Remote push goes through the Finest relay and needs both: the home
        # registered with the account service, and a push key from the phone
        # (Finest app versions with end-to-end encrypted push send it).
        if not frelay.available(hass):
            reason = (
                "this home is not connected to Finest yet. "
                "Finest keeps trying automatically"
            )
        else:
            reason = (
                "the phone has not finished setting up notifications yet. This "
                "happens the next time an up-to-date Finest app connects"
            )
        _LOGGER.warning(
            "Finest: set up notify.%s for %s (%s). For now, notifications only "
            "arrive while the Finest app is open, because %s",
            service_name,
            device_name,
            username,
            reason,
        )
    else:
        _LOGGER.info(
            "Finest: set up notify.%s for %s (%s)",
            service_name,
            device_name,
            username,
        )


def _hide_companion_notifier(hass, ha_registration_device_id: str) -> None:
    """Home Assistant makes a notify entity of its own for the phone's
    registration, because the app asks for the local push channel. Finest
    sends through the relay and its notify.<slug> action, never through that
    entity, so it would sit on the phone's device page as an idle notifier."""
    ha_reg = str(ha_registration_device_id or "").strip()
    if not ha_reg:
        return
    try:
        # The registration's device_id is mobile_app's identifier for the
        # device, not a device-registry id: look the device up by it first
        # (it was passed as the registry id and matched nothing,
        # FIX-REVIEW-2-INTEGRATION-4).
        from homeassistant.helpers import device_registry as dr  # noqa: PLC0415

        device = dr.async_get(hass).async_get_device(identifiers={("mobile_app", ha_reg)})
        if device is None:
            return
        reg = er.async_get(hass)
        for entry in er.async_entries_for_device(reg, device.id, include_disabled_entities=True):
            if entry.domain != "notify" or entry.platform != "mobile_app":
                continue
            if entry.disabled_by is not None:
                continue
            reg.async_update_entity(
                entry.entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION
            )
    except Exception:  # noqa: BLE001 - cosmetic; never block a registration
        _LOGGER.debug(
            "Finest App: could not hide the companion notifier for %s", ha_reg[:12], exc_info=True
        )


#: What one push registration may hold (SEC-63). Every field was a string of
#: any length and an account could register any number of phones; each row is
#: a ``notify.*`` service, a line in every household fan-out and part of every
#: rewrite of the store. Far above what the app sends: an APNs token is 64
#: characters, an FCM token under 300.
PUSH_REGISTRATION_FIELD_LIMITS = {
    "device_id": 128,
    "apns_token": 512,
    "fcm_token": 4096,
    "device_name": 128,
    "platform": 16,
    "push_display_name": 128,
    "ha_registration_device_id": 128,
    "app_version": 64,
    "os_version": 64,
    "push_public_key": 128,
    "push_key_id": 64,
}
#: Phones one account may have registered at once.
PUSH_REGISTRATION_MAX_ROWS = 24


def _push_registration_limit_error(hass, msg) -> str:
    for field, limit in PUSH_REGISTRATION_FIELD_LIMITS.items():
        if len(str(msg.get(field) or "")) > limit:
            return "This phone sent notification settings that are too long."
    username = _norm_username(msg.get("username"))
    tokens = hass.data.get(DOMAIN, {}).get("push_tokens", {})
    if not isinstance(tokens, dict):
        return ""
    if f"{username}_{msg.get('device_id')}" in tokens:
        return ""
    held = sum(
        1
        for row in tokens.values()
        if isinstance(row, dict) and _norm_username(row.get("username")) == username
    )
    if held >= PUSH_REGISTRATION_MAX_ROWS:
        return (
            "Too many phones are signed in to this account. Sign out on one "
            "you no longer use and try again."
        )
    return ""


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/register_push_token",
        vol.Required("username"): str,
        vol.Required("device_id"): str,
        vol.Optional("apns_token", default=""): str,
        vol.Optional("fcm_token", default=""): str,
        vol.Required("device_name"): str,
        vol.Optional("platform", default="ios"): str,
        vol.Optional("push_display_name", default=""): str,
        vol.Optional("ha_registration_device_id", default=""): str,
        vol.Optional("app_version", default=""): str,
        vol.Optional("os_version", default=""): str,
        # Android only: this build renders data-only FCM pushes itself
        # (title, channel sound, snapshot, buttons) in its background
        # isolate. The app sends it only when CAPABILITY_PUSH_DATA_ONLY is
        # advertised, so an older integration's schema never sees it.
        vol.Optional("supports_data_only_push", default=False): bool,
        # The install's X25519 public key the home seals pushes to (finest-push
        # v1) and its short id. Sent only when CAPABILITY_PUSH_RELAY_E2E is
        # advertised, so an older schema never sees them.
        vol.Optional("push_public_key", default=""): str,
        vol.Optional("push_key_id", default=""): str,
    }
)
@websocket_api.async_response
async def ws_register_push_token(hass, connection, msg):
    username = msg["username"]
    device_id = msg["device_id"]
    ws_user = getattr(connection, "user", None)
    if ws_user is None:
        connection.send_error(
            msg["id"], "user_not_found", "You are not signed in."
        )
        return
    # Registering a token binds a device to `username`'s notify service, so this
    # has to be self-scoped the same way unregistering already is.
    if not await _ws_session_claims_username(hass, ws_user, username):
        connection.send_error(
            msg["id"],
            "forbidden",
            "This request is for a different account than the one signed in.",
        )
        return
    limit_error = _push_registration_limit_error(hass, msg)
    if limit_error:
        connection.send_error(msg["id"], "too_large", limit_error)
        return
    apns_token = str(msg.get("apns_token", "") or "").strip()
    fcm_token = str(msg.get("fcm_token", "") or "").strip()
    push_public_key = str(msg.get("push_public_key", "") or "").strip()
    push_key_id = str(msg.get("push_key_id", "") or "").strip()
    if push_public_key:
        try:
            fpushe2e.public_key_bytes(push_public_key)
        except fpushe2e.SealError as exc:
            connection.send_error(
                msg["id"],
                "invalid_push_key",
                "This phone sent notification settings that are not valid. "
                "Update the Finest app and try again.",
            )
            _LOGGER.debug("Finest App: invalid push key: %s", exc)
            return
        if not push_key_id:
            push_key_id = fpushe2e.kid(push_public_key)

    device_name = str(msg.get("device_name", "") or "").strip() or "iPhone"
    device_name = _unique_device_name_for_username(
        hass,
        username,
        device_name,
        exclude_device_id=str(device_id),
    )
    platform = str(msg.get("platform", "ios") or "ios").strip().lower()
    if platform not in ("ios", "android"):
        platform = "ios"

    tokens = hass.data[DOMAIN].get("push_tokens", {})
    key = f"{_norm_username(username)}_{device_id}"
    prev = tokens.get(key)
    if _foreign_push_row(prev, username):
        connection.send_error(
            msg["id"],
            "forbidden",
            "This device id belongs to another account on this home.",
        )
        return
    if prev:
        if not apns_token:
            apns_token = str(prev.get("apns_token", "") or "").strip()
        if not fcm_token:
            fcm_token = str(prev.get("fcm_token", "") or "").strip()
        if not push_public_key:
            push_public_key = str(prev.get("push_public_key", "") or "").strip()
            push_key_id = str(prev.get("push_key_id", "") or "").strip()

    push_display_name = str(msg.get("push_display_name", "") or "").strip()
    if prev and not push_display_name:
        push_display_name = str(prev.get("push_display_name", "") or "").strip()

    ha_registration_device_id = str(
        msg.get("ha_registration_device_id", "") or ""
    ).strip()
    if ha_registration_device_id:
        reg_entry = _mobile_app_config_entry_for_registration(
            hass, ha_registration_device_id
        )
        if reg_entry is not None and _norm_loose_id(
            _mobile_app_entry_user_id(reg_entry)
        ) != _norm_loose_id(str(getattr(ws_user, "id", "") or "")):
            # Another user's registration: storing it let this row's removal
            # (revoke_passkey) take that phone's Mobile App entry with it, and
            # hid its notifier (WS-INIT-A-5).
            ha_registration_device_id = ""
    if not ha_registration_device_id and isinstance(prev, dict):
        ha_registration_device_id = str(
            prev.get("ha_registration_device_id", "") or ""
        ).strip()

    if ha_registration_device_id:
        reg_labels = _mobile_app_tracker_labels_by_registration(hass)
        ha_name = str(
            reg_labels.get(ha_registration_device_id.lower())
            or reg_labels.get(ha_registration_device_id)
            or ""
        ).strip()
        if ha_name:
            device_name = _unique_device_name_for_username(
                hass,
                username,
                ha_name,
                exclude_device_id=str(device_id),
            )

    app_version = str(msg.get("app_version", "") or "").strip()
    if prev and not app_version:
        app_version = str(prev.get("app_version", "") or "").strip()
    os_version = str(msg.get("os_version", "") or "").strip()
    if prev and not os_version:
        os_version = str(prev.get("os_version", "") or "").strip()
    if (not app_version or not os_version) and ha_registration_device_id:
        try:
            for entry in hass.config_entries.async_entries("mobile_app"):
                uid = str(getattr(entry, "unique_id", None) or "").strip()
                if not uid or uid.lower() != ha_registration_device_id.lower():
                    continue
                data = getattr(entry, "data", None)
                if not isinstance(data, dict):
                    break
                if not app_version:
                    app_version = str(data.get("app_version") or "").strip()
                if not os_version:
                    os_version = str(data.get("os_version") or "").strip()
                break
        except Exception:
            pass

    try:
        registered_at = float(prev.get("registered_at")) if isinstance(prev, dict) else time.time()
    except Exception:
        registered_at = time.time()
    device_info = {
        "username": username,
        "device_id": device_id,
        "apns_token": apns_token,
        "fcm_token": fcm_token,
        "device_name": device_name,
        "platform": platform,
        "push_display_name": push_display_name,
        "ha_registration_device_id": ha_registration_device_id,
        "app_version": app_version,
        "os_version": os_version,
        # No carry-forward from prev: an older build reinstalled on this
        # device must fall back to FCM's own tray rendering.
        "supports_data_only_push": bool(msg.get("supports_data_only_push")),
        "push_public_key": push_public_key,
        "push_key_id": push_key_id,
        "registered_at": registered_at,
        "last_seen_at": time.time(),
        "logged_out": False,
        # The session this registration came in on: the row lives as long as
        # it does (push_session.py).
        fpushsession.ROW_FIELD: fpushsession.session_id_for(connection),
    }
    if prev and prev.get("push_public_key") == push_public_key:
        # Carry the relay's last word about this install; a new key resets it.
        for carried in ("relay_state", "relay_reason", "relay_at"):
            if carried in prev:
                device_info[carried] = prev[carried]
    if prev:
        prev_row = dict(prev)
        new_slug = _notify_service_slug_from_row(device_info)
        for old_slug in _iter_all_candidate_notify_slugs(prev_row):
            if (
                old_slug != new_slug
                and hass.services.has_service("notify", old_slug)
                and not _notify_slug_taken_by_someone_else(hass, old_slug, username)
            ):
                hass.services.async_remove("notify", old_slug)
    tokens[key] = device_info
    _retire_other_rows_for_install(hass, tokens, key, device_info)
    hass.data[DOMAIN]["push_tokens"] = tokens

    store = hass.data[DOMAIN]["push_token_store"]
    await store.async_save(tokens)
    _watch_push_row_session(hass, key, device_info)

    _sync_notify_service_for_device(hass, device_info)
    _hide_companion_notifier(hass, ha_registration_device_id)

    service_name = _notify_service_slug_from_row(device_info)
    if _has_push_target(device_info):
        _LOGGER.info(
            "Finest: notifications are set up for %s on device %s (notify.%s)",
            username,
            device_id,
            service_name,
        )
    else:
        _LOGGER.info(
            "Finest: device %s / %s is added. Its notify.%s service is set up "
            "once the phone finishes setting up notifications",
            username,
            device_id,
            service_name,
        )
    identity = fhomeid.state(hass)
    connection.send_result(
        msg["id"],
        {
            "registered": True,
            "device_name": device_name,
            "notify_service": (
                f"notify.{service_name}" if _has_push_target(device_info) else None
            ),
            # What the relay last said about this install, so the app knows to
            # (re)register with the account service when it is "unregistered".
            "relay_state": str(device_info.get("relay_state") or ("ok" if push_public_key else "no_key")),
            "relay_reason": str(device_info.get("relay_reason") or ""),
            "home_id": identity.get("home_id", ""),
            "api_url": identity.get("api_url", ""),
        },
    )
    hass.async_create_task(
        _async_clear_layout_sync_push_disconnect(hass, username, str(device_id))
    )
    try:
        data = await _load_config_store(hass)
        storage_key = _resolve_storage_key_from_candidates(
            data, [username], preferred=username
        )
        entry = data.get(storage_key) if storage_key else None
        if isinstance(entry, dict) and pkauth.attach_passkey_device_id(
            entry, device_id=str(device_id), device_label=device_name
        ):
            data[_norm_username(storage_key)] = entry
            await _persist_config_store(hass, data)
    except Exception:
        _LOGGER.debug(
            "Finest App: attach passkey device_id on push register failed",
            exc_info=True,
        )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/unregister_push_token",
        vol.Required("username"): str,
        vol.Required("device_id"): str,
    }
)
@websocket_api.async_response
async def ws_unregister_push_token(hass, connection, msg):
    """Remove stored push credentials for this device; call on app logout.

    Marks ``layoutSyncPushDisconnectedAt`` so layout + sync group are kept for a
    grace period, then prunes stale installs (see ``LAYOUT_SYNC_PUSH_DISCONNECT_GRACE_SEC``).
    """
    username = msg["username"]
    device_id = str(msg.get("device_id", "") or "").strip()
    ws_user = getattr(connection, "user", None)
    if ws_user is None:
        connection.send_error(
            msg["id"], "user_not_found", "You are not signed in."
        )
        return

    preferred_norm = _norm_username(username)
    if not preferred_norm or not device_id:
        connection.send_error(
            msg["id"],
            "invalid_request",
            "The account or device is missing.",
        )
        return

    cands = await _session_own_names(hass, ws_user)
    if not any(_norm_username(c) == preferred_norm for c in cands):
        connection.send_error(
            msg["id"],
            "forbidden",
            "This request is for a different account than the one signed in.",
        )
        return

    removed = await _remove_stored_push_device(hass, username, device_id)
    try:
        await _persist_dashboard_layout_session_end_cleanup(
            hass, cands, username, device_id
        )
    except Exception:
        _LOGGER.exception(
            "Finest: could not stop the dashboard sync for the removed device"
        )
    connection.send_result(msg["id"], {"removed": bool(removed)})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/mark_device_logged_out",
        vol.Required("username"): str,
        vol.Required("device_id"): str,
    }
)
@websocket_api.async_response
async def ws_mark_device_logged_out(hass, connection, msg):
    """Soft logout: keep the panel/grid row, mark logged out, stop push."""
    username = msg["username"]
    device_id = str(msg.get("device_id", "") or "").strip()
    ws_user = getattr(connection, "user", None)
    if ws_user is None:
        connection.send_error(
            msg["id"], "user_not_found", "You are not signed in."
        )
        return
    preferred_norm = _norm_username(username)
    if not preferred_norm or not device_id:
        connection.send_error(
            msg["id"],
            "invalid_request",
            "The account or device is missing.",
        )
        return
    if not await _ws_session_claims_username(hass, ws_user, username):
        connection.send_error(
            msg["id"],
            "forbidden",
            "This request is for a different account than the one signed in.",
        )
        return
    marked = await _mark_stored_push_device_logged_out(hass, username, device_id)
    connection.send_result(msg["id"], {"logged_out": bool(marked)})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/remove_person_device",
        vol.Required("username"): str,
        vol.Required("person_entity_id"): str,
        vol.Required("device_id"): str,
    }
)
@websocket_api.async_response
async def ws_remove_person_device(hass, connection, msg):
    """Panel Remove: drop this install and its passkey. Shared grid stays."""
    username = str(msg.get("username") or "").strip()
    person_id = str(msg.get("person_entity_id") or "").strip()
    device_id = str(msg.get("device_id") or "").strip()
    _, code, err = await _authorize_qr_manager(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return
    if not person_id.startswith("person."):
        connection.send_error(
            msg["id"], "invalid_person", "Choose a person."
        )
        return
    if not device_id:
        connection.send_error(msg["id"], "invalid_device", "The device is missing.")
        return
    data = await _load_config_store(hass)
    slot_storage_key = _find_slot_storage_key_by_person_entity_id(
        data, person_id, hass=hass
    ) or _derived_slot_username(person_id)
    # Removing a phone revokes its passkey and signs it out: on the owner's
    # only phone that locks the owner out, so a co-owner may not (SEC-51).
    code, err = await _authorize_owner_target_or_error(
        hass, data, connection, person_id=person_id, target_username=slot_storage_key
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    entry = _get_user_entry(data, slot_storage_key)
    if not isinstance(entry, dict):
        connection.send_error(
            msg["id"],
            "user_not_found",
            "This person is not set up in Finest yet.",
        )
        return
    await _async_remove_person_install(
        hass,
        data,
        slot_storage_key,
        device_id=device_id,
        person_id=person_id,
        keep_session_id=fpushsession.session_id_for(connection),
    )
    connection.send_result(msg["id"], {"status": "success"})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/unregister_mobile_app_device",
        vol.Required("username"): str,
        vol.Required("registration_device_id"): str,
    }
)
@websocket_api.async_response
async def ws_unregister_mobile_app_device(hass, connection, msg):
    """Remove HA core mobile_app integration for this device (Finest runs as integration; no admin role)."""
    username = msg["username"]
    registration_device_id = str(msg.get("registration_device_id", "") or "").strip()
    ws_user = getattr(connection, "user", None)
    if ws_user is None:
        connection.send_error(
            msg["id"], "user_not_found", "You are not signed in."
        )
        return

    preferred_norm = _norm_username(username)
    if not preferred_norm or not registration_device_id:
        connection.send_error(
            msg["id"],
            "invalid_request",
            "The account or device is missing.",
        )
        return

    cands = await _session_own_names(hass, ws_user)
    if not any(_norm_username(c) == preferred_norm for c in cands):
        connection.send_error(
            msg["id"],
            "forbidden",
            "This request is for a different account than the one signed in.",
        )
        return

    entry = _mobile_app_config_entry_for_registration(hass, registration_device_id)
    if entry is None:
        connection.send_result(msg["id"], {"removed": False})
        return
    if not await _caller_may_manage_mobile_app_entry(
        hass, connection, msg, username, entry
    ):
        connection.send_error(
            msg["id"], "forbidden", "This device belongs to another member."
        )
        return

    try:
        removed = await _async_remove_mobile_app_config_entry_for_registration(
            hass, registration_device_id
        )
    except Exception as err:
        _LOGGER.exception("Finest: could not remove the device from the Mobile App integration")
        connection.send_error(
            msg["id"],
            "remove_failed",
            f"Could not remove the device. Try again later. (details: {err})",
        )
        return

    connection.send_result(msg["id"], {"removed": bool(removed)})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/unlink_mobile_tracker_from_user",
        vol.Required("username"): str,
        vol.Required("registration_device_id"): str,
    }
)
@websocket_api.async_response
async def ws_unlink_mobile_tracker_from_user(hass, connection, msg):
    username = msg["username"]
    registration_device_id = str(msg.get("registration_device_id", "") or "").strip()
    ws_user = getattr(connection, "user", None)
    if ws_user is None:
        connection.send_error(
            msg["id"], "user_not_found", "You are not signed in."
        )
        return

    preferred_norm = _norm_username(username)
    if not preferred_norm or not registration_device_id:
        connection.send_error(
            msg["id"],
            "invalid_request",
            "The account or device is missing.",
        )
        return

    cands = await _session_own_names(hass, ws_user)
    if not any(_norm_username(c) == preferred_norm for c in cands):
        connection.send_error(
            msg["id"],
            "forbidden",
            "This request is for a different account than the one signed in.",
        )
        return
    entry = _mobile_app_config_entry_for_registration(hass, registration_device_id)
    if entry is None:
        connection.send_result(
            msg["id"], {"unlinked": False, "tracker_entity_id": ""}
        )
        return
    if not await _caller_may_manage_mobile_app_entry(
        hass, connection, msg, username, entry
    ):
        connection.send_error(
            msg["id"], "forbidden", "This device belongs to another member."
        )
        return
    try:
        unlinked, entity_id = await _async_unlink_mobile_tracker_from_user_by_registration(
            hass, registration_device_id
        )
    except Exception as err:
        connection.send_error(
            msg["id"],
            "unlink_failed",
            f"Could not unlink the phone. Try again later. (details: {err})",
        )
        return
    connection.send_result(
        msg["id"],
        {"unlinked": bool(unlinked), "tracker_entity_id": entity_id},
    )


async def _resolve_passkey_management_target(hass, connection, msg):
    """Pick the Finest storage row for list/revoke passkeys.

    Self listings must always resolve via the signed-in session → storage key.
    Owners pass QR-manager auth, and the old path used ``msg["username"]`` (vault
    login) as a raw storage key — so passkeys enrolled under a sibling id never
    showed up in **Your devices** even though the user was clearly signed in.

    Explicit ``target_username`` for *another* account still requires QR-manager
    auth, then resolves that username the same way passkey login does.
    """
    username = str(msg.get("username") or "").strip()
    explicit_target = _norm_username(str(msg.get("target_username") or "").strip())
    data = await _load_config_store(hass)
    if not isinstance(data, dict):
        data = {}
    ws_user = getattr(connection, "user", None)
    own_names = await _session_own_names(hass, ws_user) if ws_user is not None else set()
    session_key, scode, serr = authz.resolve_self_device_qr_target(
        ws_user,
        storage_data=data,
        spoofed_username="",
        norm_username=_norm_username,
        user_login_candidates=lambda _user, _claimed: own_names,
        resolve_storage_key=_resolve_storage_key_from_candidates,
    )
    session_cands = own_names
    targeting_other = bool(
        explicit_target
        and explicit_target != (session_key or "")
        and explicit_target not in session_cands
    )
    if targeting_other:
        _, code, err = await _authorize_qr_manager(hass, connection, msg, username)
        if code:
            return None, None, data, code, err
        target, entry = _resolve_user_storage_key_and_entry(
            data, hass, explicit_target
        )
        if not target:
            return None, None, data, "user_not_found", "This account is not set up in Finest yet."
        # A co-owner does not manage the main owner's or another co-owner's
        # passkeys (FIX-REVIEW-2-INTEGRATION-5).
        code, err = await _authorize_owner_target_or_error(
            hass, data, connection, target_username=target
        )
        if code:
            return None, None, data, code, err
        return target, entry, data, None, None

    if scode == "user_not_found" and ws_user is not None:
        # Sign in with Home Assistant asks this first. A configured owner or
        # co-owner without a Finest row yet gets one now, so their first
        # sign-in works; anyone else is refused, with ``owner_required`` while
        # the home has no owner at all (nobody could have invited them).
        seed_key = _owner_seed_key_for_session(data, hass, ws_user)
        if seed_key:
            data[seed_key] = _new_finest_user_storage_row(privileged=True)
            await _persist_config_store(hass, data)
            return seed_key, data[seed_key], data, None, None
        if not _home_has_owner(data, hass):
            return None, None, data, OWNER_REQUIRED_CODE, OWNER_REQUIRED_MESSAGE
    if scode or not session_key:
        return (
            None,
            None,
            data,
            scode or "user_not_found",
            serr or "Could not identify the signed-in account.",
        )
    entry = _get_user_entry(data, session_key)
    if entry is None:
        _, entry = _resolve_user_storage_key_and_entry(data, hass, session_key)
    return session_key, entry, data, None, None


def _enrich_passkey_display_label(stored: str, candidates: list[str]) -> str:
    """Prefer a fuller push / tracker name over a bare OS model like ``iPhone``."""
    s = str(stored or "").strip()
    cands: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        c = str(raw or "").strip()
        if not c:
            continue
        key = c.casefold()
        if key in seen:
            continue
        seen.add(key)
        cands.append(c)
    if not cands:
        return s
    if s:
        exact = [c for c in cands if c.casefold() == s.casefold()]
        if exact:
            return max(exact, key=len)
        sl = s.casefold()
        suffix = []
        for c in cands:
            cl = c.casefold()
            if cl == sl or len(cl) <= len(sl):
                continue
            if cl.endswith(sl) and cl[-len(sl) - 1] in " -_'":
                suffix.append(c)
        if len(suffix) == 1:
            return suffix[0]
        return s
    if len(cands) == 1:
        return cands[0]
    return s


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/list_passkeys",
        vol.Required("username"): str,
        vol.Optional("target_username"): str,
    }
)
@websocket_api.async_response
async def ws_list_passkeys(hass, connection, msg):
    target, entry, _data, code, err = await _resolve_passkey_management_target(
        hass, connection, msg
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    keys = pkauth.normalize_passkeys(entry)
    # Enrich bare OS labels ("iPhone") with this user's push device names when unique.
    label_candidates: list[str] = []
    try:
        label_candidates.extend(_push_device_labels_for_username(hass, target).values())
    except Exception:
        _LOGGER.debug("list_passkeys: push labels unavailable", exc_info=True)
    # Unclaimed Add Device QRs, so the app can list them beside real devices and
    # cancel one that was sent to the wrong person. A ticket disappears from
    # here the moment it is consumed, and a passkey row takes its place.
    pending = pkauth.normalize_enrollment_tickets(entry)
    connection.send_result(
        msg["id"],
        {
            "username": target,
            "passkeys": [
                {
                    "credential_id": k["credential_id"],
                    "device_label": _enrich_passkey_display_label(
                        k.get("device_label") or "",
                        label_candidates,
                    ),
                    "device_id": str(k.get("device_id") or ""),
                    "created_at": k.get("created_at") or 0,
                }
                for k in keys
            ],
            "pending_invites": [
                {
                    "ticket_id": pkauth.enrollment_ticket_public_id(t["token_hash"]),
                    "created_at": t.get("created_at") or 0,
                    "expires_at": t.get("expires_at") or 0,
                    "uses_remaining": t.get("uses_remaining") or 0,
                }
                for t in pending
            ],
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/revoke_enrollment_ticket",
        vol.Required("username"): str,
        vol.Required("ticket_id"): str,
        vol.Optional("target_username"): str,
    }
)
@websocket_api.async_response
async def ws_revoke_enrollment_ticket(hass, connection, msg):
    """Cancel an unclaimed Add Device QR before anyone scans it."""
    ticket_id = str(msg.get("ticket_id") or "").strip()
    if not ticket_id:
        connection.send_error(msg["id"], "missing_ticket", "The invitation is missing.")
        return
    target, entry, data, code, err = await _resolve_passkey_management_target(
        hass, connection, msg
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    if not isinstance(entry, dict):
        connection.send_error(msg["id"], "user_not_found", "This account is not set up in Finest yet.")
        return
    if not pkauth.revoke_enrollment_ticket(entry, ticket_id):
        connection.send_error(
            msg["id"],
            "ticket_not_found",
            "That invitation has already been used, expired, or was cancelled.",
        )
        return
    entry["updated_at"] = time.time()
    data[target] = entry
    await _persist_config_store(hass, data)
    connection.send_result(msg["id"], {"status": "success", "username": target})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/revoke_passkey",
        vol.Required("username"): str,
        vol.Required("credential_id"): str,
        vol.Optional("target_username"): str,
    }
)
@websocket_api.async_response
async def ws_revoke_passkey(hass, connection, msg):
    credential_id = str(msg.get("credential_id") or "").strip()
    if not credential_id:
        connection.send_error(msg["id"], "missing_credential", "No passkey was selected.")
        return
    target, entry, data, code, err = await _resolve_passkey_management_target(
        hass, connection, msg
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    if not isinstance(entry, dict):
        connection.send_error(msg["id"], "user_not_found", "This account is not set up in Finest yet.")
        return
    pk = pkauth.find_passkey(entry, credential_id)
    did = str((pk or {}).get("device_id") or "").strip()
    label = str((pk or {}).get("device_label") or "").strip()
    if not pkauth.revoke_passkey(entry, credential_id):
        connection.send_error(msg["id"], "not_found", "This passkey no longer exists.")
        return
    if not did and label:
        matches = [
            row
            for row in _push_devices_for_username(hass, target)
            if str(row.get("device_name") or row.get("push_display_name") or "")
            .strip()
            .casefold()
            == label.casefold()
        ]
        if len(matches) == 1:
            did = str(matches[0].get("device_id") or "").strip()
    data[_norm_username(target)] = entry
    if did:
        await _async_remove_person_install(
            hass,
            data,
            target,
            device_id=did,
            # The person the app knows itself by: it ignores a sign-out meant
            # for anyone else.
            person_id=_resolved_person_entity_id_for_storage_row(
                hass, data, target, entry
            )
            or f"person.{_norm_username(target)}",
            revoke_passkeys=False,
            keep_session_id=fpushsession.session_id_for(connection),
        )
    else:
        await _persist_config_store(hass, data)
    connection.send_result(msg["id"], {"status": "success"})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/reset_passkey_access",
        vol.Required("username"): str,
        vol.Required("person_entity_id"): str,
    }
)
@websocket_api.async_response
async def ws_reset_passkey_access(hass, connection, msg):
    """Clear passkeys and kick existing sessions. The account stays active."""
    username = str(msg.get("username") or "").strip()
    person_id = str(msg.get("person_entity_id") or "").strip()
    _, code, err = await _authorize_qr_manager(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return
    if not person_id.startswith("person."):
        connection.send_error(msg["id"], "invalid_person", "Choose a person.")
        return
    data = await _load_config_store(hass)
    slot_storage_key = _find_slot_storage_key_by_person_entity_id(
        data, person_id, hass=hass
    ) or _derived_slot_username(person_id)
    code, err = await _authorize_owner_target_or_error(
        hass, data, connection, person_id=person_id, target_username=slot_storage_key
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    entry = _get_user_entry(data, slot_storage_key)
    if not isinstance(entry, dict):
        # Fail closed — never fall back to the caller's row (would wipe the
        # manager's own passkeys on a bad person_entity_id).
        connection.send_error(
            msg["id"],
            "user_not_found",
            "This person is not set up in Finest yet.",
        )
        return
    pkauth.clear_passkeys(entry)
    pkauth.set_enrollment_tickets(entry, [])
    auth_username = slot_storage_key
    slot = _read_guest_settings_for_username(data, slot_storage_key, person_id)
    if slot.get("username"):
        auth_username = slot.get("username") or auth_username
    reg_ids, _ = _registration_ids_for_user_installs(hass, entry, auth_username)
    extra_ids, _ = _registration_ids_for_user_installs(
        hass, entry, slot_storage_key
    )
    reg_ids |= extra_ids
    _drop_all_dashboard_installs_keep_grids(entry)
    data[_norm_username(slot_storage_key)] = entry
    await _persist_config_store(hass, data)
    await _purge_push_tokens_for_username(hass, auth_username)
    if _norm_username(auth_username) != _norm_username(slot_storage_key):
        await _purge_push_tokens_for_username(hass, slot_storage_key)

    try:
        user = await _get_ha_user_for_username(hass, auth_username)
    except Exception:
        user = None
    await _async_remove_finest_mobile_apps_for_ids(hass, reg_ids, users=[user])
    if user is not None:
        await _finalize_passkey_reset_kick(
            hass,
            person_id=person_id,
            auth_username=auth_username,
            user=user,
            local_access_only=bool(slot.get("local_access_only", False)),
        )
    else:
        await _notify_invite_permissions_state_change(
            hass,
            person_id,
            auth_username,
            force_logout=True,
        )
    connection.send_result(msg["id"], {"status": "success"})


def _cred_username_norm(cred) -> str:
    data = getattr(cred, "data", {}) or {}
    return _norm_username(data.get("username", ""))


async def _get_local_credentials_for_username(provider, username: str):
    wanted = _norm_username(username)
    try:
        creds = await provider.async_credentials()
    except Exception:
        return None
    for cred in creds or []:
        if _cred_username_norm(cred) == wanted:
            return cred
    return None


def _credential_username(cred) -> str:
    data = getattr(cred, "data", {}) or {}
    raw = data.get("username")
    return str(raw).strip() if isinstance(raw, str) else ""


def _describe_user_for_log(user) -> str:
    if user is None:
        return "user=<none>"
    return (
        f"user.id={getattr(user, 'id', '<missing>')}, "
        f"user.name={getattr(user, 'name', '<missing>')}, "
        f"is_owner={bool(getattr(user, 'is_owner', False))}, "
        f"is_admin={bool(getattr(user, 'is_admin', False))}"
    )


def _describe_credentials_for_log(cred) -> str:
    if cred is None:
        return "cred=<none>"
    provider_type = str(getattr(cred, "auth_provider_type", "") or "")
    cred_type = str(getattr(cred, "type", "") or "")
    cred_id = str(getattr(cred, "id", "") or "")
    cred_user = _credential_username(cred)
    return (
        f"cred.id={cred_id or '<missing>'}, "
        f"cred.type={cred_type or '<missing>'}, "
        f"provider={provider_type or '<missing>'}, "
        f"cred.username={cred_user or '<missing>'}"
    )


async def _ensure_local_credentials_for_username(provider, username: str, seed_password: str):
    _LOGGER.debug(
        "Guest auth: ensuring credentials for username=%s provider=%s",
        username,
        getattr(provider, "type", "<unknown>"),
    )
    credentials = await _get_local_credentials_for_username(provider, username)
    if credentials is not None:
        _LOGGER.debug(
            "Guest auth: found existing credentials for username=%s (%s)",
            username,
            _describe_credentials_for_log(credentials),
        )
        return credentials, None

    # The local provider needs a password row before its credential can sign in
    # or have its password changed; the credential is created for that row.
    try:
        try:
            await provider.async_add_auth(username, seed_password)
        except InvalidUsername as err:
            # A row left by an earlier attempt that stopped before its user
            # existed; the credential below takes it over.
            if err.translation_key != "username_already_exists":
                raise
        credentials = await provider.async_get_or_create_credentials(
            {"username": username}
        )
    except Exception as err:  # noqa: BLE001 - answered as this helper's error
        _LOGGER.error(
            "Finest: could not set up a password sign-in for %s (details: %s)",
            username,
            err,
        )
        return None, f"Could not set up sign-in for {username}."
    _LOGGER.debug(
        "Guest auth: resolved credentials for username=%s (%s)",
        username,
        _describe_credentials_for_log(credentials),
    )
    return credentials, None


async def _change_local_provider_password(provider, username: str, new_password: str) -> tuple[bool, str | None]:
    attempts = []
    for cand in sorted(_username_variants(username)):
        if cand and cand not in attempts:
            attempts.append(cand)
    cred = await _get_local_credentials_for_username(provider, username)
    if cred is not None:
        cred_user = _credential_username(cred)
        for cand in sorted(_username_variants(cred_user)):
            if cand and cand not in attempts:
                attempts.insert(0, cand)
    _LOGGER.debug(
        "Guest auth: attempting password change for username=%s with candidates=%s",
        username,
        attempts,
    )
    last_err = None
    for cand in attempts:
        try:
            await provider.async_change_password(cand, new_password)
            _LOGGER.debug(
                "Guest auth: password change succeeded requested=%s actual=%s",
                username,
                cand,
            )
            return True, None
        except Exception as e:
            last_err = e
            _LOGGER.debug(
                "Guest auth: password change failed requested=%s candidate=%s error=%s",
                username,
                cand,
                e,
            )
    _LOGGER.error(
        "Finest: could not set the password for %s (details: %s)",
        username,
        last_err,
    )
    return False, str(last_err or "This user no longer exists.")


def _household_dashboard_template_from_global(global_entry: dict) -> dict:
    if not isinstance(global_entry, dict):
        return {}
    return dts.normalize_household_dashboard_template(
        global_entry.get(CONF_DASHBOARD_TEMPLATE)
    )


def _filter_household_template_for_user_entry(
    template: dict,
    entry: dict | None,
    *,
    unrestricted: bool,
    hass=None,
) -> dict:
    """Owners keep the full template; scoped residents/guests keep allowlisted cards.

    With ``hass``, a card in one of the member's rooms counts as allowed too.
    """
    if unrestricted:
        return dts.normalize_household_dashboard_template(template)

    area_id_of = (
        (lambda eid: fmember.entity_area_id(hass, eid)) if hass is not None else None
    )

    def _allows(entity_id: str) -> bool:
        eid = str(entity_id or "").strip().lower()
        if eid.startswith("scene."):
            return True
        return scene_bootstrap.slot_allows_entity_id(entry, eid, area_id_of=area_id_of)

    return dts.filter_household_template_for_entity_access(
        template,
        allows_entity=_allows,
    )


def _set_household_dashboard_template_on_global(
    data: dict, template_payload: dict | None
) -> dict:
    global_entry = _get_global_entry(data)
    normalized = dts.normalize_household_dashboard_template(template_payload or {})
    if dts.household_template_has_layout(normalized):
        global_entry[CONF_DASHBOARD_TEMPLATE] = normalized
        global_entry[CONF_DASHBOARD_TEMPLATE_UPDATED_AT] = time.time()
    else:
        global_entry.pop(CONF_DASHBOARD_TEMPLATE, None)
        global_entry.pop(CONF_DASHBOARD_TEMPLATE_UPDATED_AT, None)
    global_entry["updated_at"] = time.time()
    data["__global__"] = global_entry
    return global_entry


def _apply_household_template_to_device_slot(
    merged_cfg: dict,
    *,
    device_id: str,
    template_payload: dict,
    replace_existing: bool = False,
) -> bool:
    dev = str(device_id or "").strip()
    if not dev or not isinstance(merged_cfg, dict):
        return False
    template = dts.normalize_household_dashboard_template(template_payload)
    if not dts.household_template_has_layout(template):
        return False
    pd = merged_cfg.get("perDevice")
    if not isinstance(pd, dict):
        pd = {}
        merged_cfg["perDevice"] = pd
    slot = pd.get(dev)
    if not isinstance(slot, dict):
        slot = {}
        pd[dev] = slot
    if _slot_has_own_layout_data(slot) and not replace_existing:
        return False
    preserve_keys = (
        "hapticsEnabled",
        "notificationsEnabled",
        "haMobileRegistrationDeviceId",
        "restorePromptDone",
        "restoreEnabled",
        "dashboardSyncGroupId",
    )
    preserved = {k: copy.deepcopy(slot[k]) for k in preserve_keys if k in slot}
    for k in _SHARED_LAYOUT_KEYS:
        slot.pop(k, None)
    for k, v in template.items():
        if k in _SHARED_LAYOUT_KEYS:
            slot[k] = copy.deepcopy(v)
    slot.update(preserved)
    slot["tabEntities"] = _normalize_tab_entities_map(slot.get("tabEntities"))
    pd[dev] = slot
    merged_cfg["perDevice"] = pd
    return True


def _parse_related_manual_entities_text(raw_text: str | None) -> list[str]:
    if raw_text is None:
        return []
    lines: list[str] = []
    for line in str(raw_text).splitlines():
        value = line.strip()
        if not value or value.startswith("#"):
            continue
        lines.append(value)
    return _normalize_related_entity_ids(lines)


def _related_manual_entities_to_text(ids) -> str:
    return "\n".join(_normalize_related_entity_ids(ids))


async def _ensure_related_visibility_for_wizard_automation(
    hass,
    *,
    automation_entity_id: str,
    config: dict,
    clear_exclude: bool = True,
) -> None:
    """Ensure one wizard automation's target devices are related-enabled."""
    if not ohp.automation_description_is_wizard(config.get("description")):
        return
    auto_id = str(automation_entity_id or "").strip().lower()
    if not auto_id.startswith("automation."):
        saved_id = str(config.get("id") or "").strip()
        if saved_id:
            auto_id = f"automation.{saved_id}".lower()

    ent_reg = er.async_get(hass)
    device_ids: list[str] = []
    seen_devices: set[str] = set()
    for raw_eid in ohp._action_target_entity_ids(config):
        eid = str(raw_eid or "").strip()
        if not eid or "." not in eid:
            continue
        entry = ent_reg.async_get(eid)
        if entry is None or not entry.device_id:
            continue
        did = str(entry.device_id).strip()
        if not did or did.casefold() in seen_devices:
            continue
        seen_devices.add(did.casefold())
        device_ids.append(did)

    data = await _load_config_store(hass)
    global_entry = _get_global_entry(data)
    enabled = _normalize_related_device_ids(
        global_entry.get(CONF_RELATED_ENABLED_DEVICE_IDS)
    )
    enabled_folded = {d.casefold() for d in enabled}
    excludes = _normalize_related_automation_ids(
        global_entry.get(CONF_RELATED_AUTOMATIONS_EXCLUDELIST)
    )

    changed = False
    for did in device_ids:
        if did.casefold() in enabled_folded:
            continue
        enabled.append(did)
        enabled_folded.add(did.casefold())
        changed = True

    if clear_exclude and auto_id.startswith("automation."):
        next_excludes = [
            e for e in excludes if e.casefold() != auto_id.casefold()
        ]
        if len(next_excludes) != len(excludes):
            excludes = next_excludes
            changed = True

    if not changed:
        return

    global_entry[CONF_RELATED_ENABLED_DEVICE_IDS] = enabled
    global_entry[CONF_RELATED_AUTOMATIONS_EXCLUDELIST] = excludes
    global_entry["updated_at"] = time.time()
    data["__global__"] = global_entry
    await _persist_config_store(hass, data)
    hass.bus.async_fire(
        "finest_app_dashboard_config_updated",
        {"storage_key": "__global__"},
    )


async def _ensure_related_visibility_for_all_wizard_automations(hass) -> None:
    """Best-effort: enable devices for every existing wizard automation."""
    items = await ohp._collect_wizard_automations(hass)
    if not items:
        return
    ent_reg = er.async_get(hass)
    device_ids: list[str] = []
    seen_devices: set[str] = set()
    for _entity_id, config in items:
        if not ohp.automation_description_is_wizard(config.get("description")):
            continue
        for raw_eid in ohp._action_target_entity_ids(config):
            eid = str(raw_eid or "").strip()
            if not eid or "." not in eid:
                continue
            entry = ent_reg.async_get(eid)
            if entry is None or not entry.device_id:
                continue
            did = str(entry.device_id).strip()
            if not did or did.casefold() in seen_devices:
                continue
            seen_devices.add(did.casefold())
            device_ids.append(did)

    if not device_ids:
        return

    data = await _load_config_store(hass)
    global_entry = _get_global_entry(data)
    enabled = _normalize_related_device_ids(
        global_entry.get(CONF_RELATED_ENABLED_DEVICE_IDS)
    )
    enabled_folded = {d.casefold() for d in enabled}
    changed = False
    for did in device_ids:
        if did.casefold() in enabled_folded:
            continue
        enabled.append(did)
        enabled_folded.add(did.casefold())
        changed = True
    if not changed:
        return
    global_entry[CONF_RELATED_ENABLED_DEVICE_IDS] = enabled
    global_entry["updated_at"] = time.time()
    data["__global__"] = global_entry
    await _persist_config_store(hass, data)
    hass.bus.async_fire(
        "finest_app_dashboard_config_updated",
        {"storage_key": "__global__"},
    )


def _entity_attribute_member_ids(hass, entity_id: str) -> list[str]:
    """Return normalized member entity ids from a group/light-group state."""
    state = hass.states.get(entity_id) if hass is not None else None
    if state is None:
        return []
    return rdc.normalize_attribute_member_ids(state.attributes.get("entity_id"))


def _selected_related_entities_by_device_id(
    hass, entity_ids
) -> tuple[dict[str, list[str]], dict[str, str]]:
    """Group selected registry entities and collect device classes.

    Allowlisted aggregates (light groups / legacy groups) usually have no
    registry device_id. Attach them to each member device so a user-chosen
    "Default card" can resolve to the group instead of being rewritten.
    """
    selected = set(_normalize_related_entity_ids(entity_ids))
    by_device: dict[str, list[str]] = {}
    device_classes: dict[str, str] = {}
    member_device_id_by_entity_id: dict[str, str] = {}
    if not selected:
        return by_device, device_classes
    entity_reg = er.async_get(hass)
    for entity_id in sorted(selected):
        entry = entity_reg.async_get(entity_id)
        if entry is None or getattr(entry, "disabled_by", None) is not None:
            continue
        device_id = str(getattr(entry, "device_id", "") or "").strip()
        if not device_id:
            continue
        by_device.setdefault(device_id, []).append(entity_id)
        member_device_id_by_entity_id[entity_id] = device_id
        device_class = str(
            getattr(entry, "device_class", "") or ""
        ).strip()
        if device_class:
            device_classes[entity_id] = device_class

    # Also map non-selected members so aggregates attach to the right devices.
    aggregate_members_by_id: dict[str, list[str]] = {}
    for aggregate_id in sorted(selected):
        members = _entity_attribute_member_ids(hass, aggregate_id)
        if not members:
            continue
        aggregate_members_by_id[aggregate_id] = members
        for member_id in members:
            if member_id in member_device_id_by_entity_id:
                continue
            entry = entity_reg.async_get(member_id)
            if entry is None or getattr(entry, "disabled_by", None) is not None:
                continue
            device_id = str(getattr(entry, "device_id", "") or "").strip()
            if device_id:
                member_device_id_by_entity_id[member_id] = device_id

    return (
        rdc.attach_aggregates_to_device_entities(
            by_device,
            aggregate_members_by_id=aggregate_members_by_id,
            member_device_id_by_entity_id=member_device_id_by_entity_id,
        ),
        device_classes,
    )


def _resolved_related_primary_entity_map(hass, global_entry: dict) -> dict[str, str]:
    selected_by_device, device_classes = (
        _selected_related_entities_by_device_id(
            hass,
            global_entry.get(CONF_RELATED_ENTITIES_ALLOWLIST),
        )
    )
    enabled = set(
        _normalize_related_device_ids(
            global_entry.get(CONF_RELATED_ENABLED_DEVICE_IDS)
        )
    )
    if enabled:
        selected_by_device = {
            device_id: ids
            for device_id, ids in selected_by_device.items()
            if device_id in enabled
        }
    return rdc.validated_primary_entity_map(
        global_entry.get(CONF_RELATED_PRIMARY_ENTITY_BY_DEVICE_ID),
        selected_by_device,
        device_class_by_entity_id=device_classes,
    )


async def _async_person_entity_id_for_username(hass, data: dict, username: str) -> str:
    """Resolve login to ``person.*`` via HA auth user_id when sync lookup fails."""
    pid = _person_entity_id_for_username(hass, data, username)
    if pid.startswith("person."):
        return pid
    uname = _norm_username(username)
    if not uname or hass is None:
        return ""
    variants = {_norm_username(v) for v in _username_variants(uname) if _norm_username(v)}
    try:
        users = await hass.auth.async_get_users()
    except Exception:
        return ""
    variant_set = {_norm_username(c) for c in variants}
    try:
        person_states = hass.states.async_all("person")
    except Exception:
        person_states = []
    for user in users or []:
        session_candidates = _session_identity_candidates(user)
        session_ids = {_norm_username(c) for c in session_candidates if _norm_username(c)}
        if not (session_ids & variant_set):
            continue
        uid = _norm_loose_id(getattr(user, "id", "") or "")
        if not uid:
            continue
        for state in person_states:
            attrs = state.attributes or {} if state else {}
            if _norm_loose_id(attrs.get("user_id", "") or "") == uid:
                return state.entity_id.strip().lower()
    return ""


async def _same_people_as_stored(
    hass, data: dict, requested: list[str], stored: list[str]
) -> list[str]:
    """``requested`` with each name that is the same person as a ``stored`` one
    replaced by the stored name.

    The panel names a person by their person's slug until they have a Finest
    row (``owner_test``), while the config flow stores their Home Assistant
    login (``owner``). Compared as strings, an unchanged owner read as a new
    one and the home's first Save was refused with ``owner_exists``.
    """
    if not requested or not stored:
        return requested
    stored_by_person: dict[str, str] = {}
    for name in stored:
        pid = await _async_person_entity_id_for_username(hass, data, name)
        if pid.startswith("person."):
            stored_by_person.setdefault(pid, name)
    out: list[str] = []
    for name in requested:
        if name in stored:
            out.append(name)
            continue
        pid = await _async_person_entity_id_for_username(hass, data, name)
        out.append(stored_by_person.get(pid, name))
    return _normalize_usernames(out)


async def _person_ids_for_usernames(hass, data: dict, usernames: list[str]) -> list[str]:
    resolved: list[str] = []
    seen: set[str] = set()
    for uname in usernames:
        pid = _person_entity_id_for_username(hass, data, uname)
        if not pid.startswith("person."):
            pid = await _async_person_entity_id_for_username(hass, data, uname)
        if not pid.startswith("person.") or pid in seen:
            continue
        seen.add(pid)
        resolved.append(pid)
    return resolved


async def _best_effort_inviter_person_entity_id(hass, invited_by_username: str) -> str:
    """Resolve ``invited_by`` (owner username at invite time) to ``person.*``."""
    uname = _norm_username(invited_by_username)
    if not uname or hass is None:
        return ""
    store_data: dict = {}
    try:
        store_data = await _load_config_store(hass)
    except Exception:
        store_data = {}
    pid = _person_entity_id_for_username(hass, store_data, uname)
    if pid.startswith("person."):
        return pid.strip().lower()
    for owner_pid in _main_owner_person_ids(store_data, hass=hass):
        p = str(owner_pid or "").strip().lower()
        if p.startswith("person."):
            return p
    return ""


def _home_resident_location_sharing_enabled(hass, data: dict) -> bool:
    opts = _first_finest_options(hass)
    if CONF_RESIDENT_LOCATION_SHARING_ENABLED in opts:
        return bool(opts.get(CONF_RESIDENT_LOCATION_SHARING_ENABLED))
    global_entry = _get_global_entry(data)
    if CONF_RESIDENT_LOCATION_SHARING_ENABLED in global_entry:
        return bool(global_entry.get(CONF_RESIDENT_LOCATION_SHARING_ENABLED))
    return False


def _storage_key_for_person_entity_id(
    data: dict, person_id: str, *, hass=None
) -> str:
    target = str(person_id or "").strip().lower()
    if not target.startswith("person."):
        return ""
    found = _find_slot_storage_key_by_person_entity_id(data, target, hass=hass)
    if found:
        return found
    return _norm_username(target.split(".", 1)[1])


def _lan_ssids_from_options(hass) -> list[str]:
    entry = _first_finest_config_entry(hass)
    if entry is None:
        return []
    return nestfi.normalize_lan_ssids(entry.options.get(CONF_LAN_SSIDS))


async def _effective_lan_ssids(hass) -> list[str]:
    return _lan_ssids_from_options(hass)


def _slot_resident_location_history_map(data: dict, hass=None) -> dict[str, bool]:
    """Per-person movement-history visibility from Finest invite/resident slots only."""
    out: dict[str, bool] = {}
    stamps: dict[str, float] = {}

    def _updated_at(entry_obj: dict) -> float:
        try:
            return float(entry_obj.get("updated_at") or 0.0)
        except Exception:
            return 0.0

    def _assign(alias: str, enabled: bool, updated_at: float) -> None:
        pid = str(alias or "").strip().lower()
        if not pid.startswith("person."):
            return
        prev = stamps.get(pid)
        if prev is None or updated_at >= prev:
            stamps[pid] = updated_at
            out[pid] = enabled

    for key, entry in data.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            continue
        if not fcfg.is_user_storage_key(key):
            continue
        if not ors.is_user_invite_storage_row(key, entry):
            continue
        resolved = _resolved_person_entity_id_for_storage_row(hass, data, key, entry)
        seed_pid = (
            resolved
            if resolved.startswith("person.")
            else f"person.{_norm_username(key)}"
        )
        slot = _normalize_guest_slot(seed_pid, entry, data=data, hass=hass)
        enabled = bool(slot.get(_SHARE_SELF_KEY, False))
        updated_at = max(_updated_at(entry), _updated_at(slot))
        for alias in _person_entity_id_aliases_for_storage_row(hass, data, key, entry):
            _assign(alias, enabled, updated_at)
    return out


def _map_resident_location_history_get(
    m: dict[str, bool],
    person_id: str,
    default: bool = False,
    *,
    hass=None,
    data: dict | None = None,
) -> bool:
    pl = str(person_id or "").strip().lower()
    if not pl.startswith("person."):
        return default
    if pl in m:
        return bool(m[pl])
    if isinstance(data, dict):
        sk = _find_slot_storage_key_by_person_entity_id(data, pl, hass=hass)
        if sk:
            for alias in _person_entity_id_aliases_for_storage_row(hass, data, sk):
                if alias in m:
                    return bool(m[alias])
    for k, v in m.items():
        if str(k).strip().lower() == pl:
            return bool(v)
    return default


def _global_resident_location_history_overrides(data: dict, hass=None) -> dict[str, bool]:
    """Per-person top-level row field for HA-native accounts without invite slots."""
    out: dict[str, bool] = {}
    stamps: dict[str, float] = {}

    def _updated_at(entry_obj: dict) -> float:
        try:
            return float(entry_obj.get("updated_at") or 0.0)
        except Exception:
            return 0.0

    def _assign(alias: str, enabled: bool, updated_at: float) -> None:
        pid = str(alias or "").strip().lower()
        if not pid.startswith("person."):
            return
        prev = stamps.get(pid)
        if prev is None or updated_at >= prev:
            stamps[pid] = updated_at
            out[pid] = enabled

    for key, entry in data.items():
        if not isinstance(key, str) or not fcfg.is_user_storage_key(key) or not isinstance(entry, dict):
            continue
        if ors.is_user_invite_storage_row(key, entry):
            continue
        if _SHARE_SELF_KEY not in entry:
            continue
        enabled = bool(entry.get(_SHARE_SELF_KEY))
        resolved = _resolved_person_entity_id_for_storage_row(hass, data, key, entry)
        seed_pid = (
            resolved
            if resolved.startswith("person.")
            else f"person.{_norm_username(key)}"
        )
        updated_at = _updated_at(entry)
        for alias in _person_entity_id_aliases_for_storage_row(hass, data, key, entry):
            _assign(alias, enabled, updated_at)
        _assign(seed_pid, enabled, updated_at)
    return out


def _resident_location_history_merged_map(data: dict, hass=None) -> dict[str, bool]:
    """Per-home resident location sharing value applied across all known person ids."""
    merged = dict(_slot_resident_location_history_map(data, hass=hass))
    merged.update(_global_resident_location_history_overrides(data, hass=hass))
    return merged


def _slot_resident_live_location_map(data: dict, hass=None) -> dict[str, bool]:
    """Per-person live map-pin sharing from Finest invite/resident slots only."""
    out: dict[str, bool] = {}
    stamps: dict[str, float] = {}

    def _updated_at(entry_obj: dict) -> float:
        try:
            return float(entry_obj.get("updated_at") or 0.0)
        except Exception:
            return 0.0

    def _assign(alias: str, enabled: bool, updated_at: float) -> None:
        pid = str(alias or "").strip().lower()
        if not pid.startswith("person."):
            return
        prev = stamps.get(pid)
        if prev is None or updated_at >= prev:
            stamps[pid] = updated_at
            out[pid] = enabled

    for key, entry in data.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            continue
        if not fcfg.is_user_storage_key(key):
            continue
        if not ors.is_user_invite_storage_row(key, entry):
            continue
        resolved = _resolved_person_entity_id_for_storage_row(hass, data, key, entry)
        seed_pid = (
            resolved
            if resolved.startswith("person.")
            else f"person.{_norm_username(key)}"
        )
        slot = _normalize_guest_slot(seed_pid, entry, data=data, hass=hass)
        enabled = bool(slot.get(_SHARE_SELF_LIVE_KEY, False))
        updated_at = max(_updated_at(entry), _updated_at(slot))
        for alias in _person_entity_id_aliases_for_storage_row(hass, data, key, entry):
            _assign(alias, enabled, updated_at)
    return out


def _global_resident_live_location_overrides(data: dict, hass=None) -> dict[str, bool]:
    """Per-person live sharing for HA-native accounts without invite slots."""
    out: dict[str, bool] = {}
    stamps: dict[str, float] = {}

    def _updated_at(entry_obj: dict) -> float:
        try:
            return float(entry_obj.get("updated_at") or 0.0)
        except Exception:
            return 0.0

    def _assign(alias: str, enabled: bool, updated_at: float) -> None:
        pid = str(alias or "").strip().lower()
        if not pid.startswith("person."):
            return
        prev = stamps.get(pid)
        if prev is None or updated_at >= prev:
            stamps[pid] = updated_at
            out[pid] = enabled

    for key, entry in data.items():
        if not isinstance(key, str) or not fcfg.is_user_storage_key(key) or not isinstance(entry, dict):
            continue
        if _SHARE_SELF_LIVE_KEY not in entry:
            continue
        enabled = bool(entry.get(_SHARE_SELF_LIVE_KEY))
        resolved = _resolved_person_entity_id_for_storage_row(hass, data, key, entry)
        seed_pid = (
            resolved
            if resolved.startswith("person.")
            else f"person.{_norm_username(key)}"
        )
        updated_at = _updated_at(entry)
        for alias in _person_entity_id_aliases_for_storage_row(hass, data, key, entry):
            _assign(alias, enabled, updated_at)
        _assign(seed_pid, enabled, updated_at)
    return out


def _resident_live_location_merged_map(data: dict, hass=None) -> dict[str, bool]:
    """Per-home live location sharing applied across all known person ids."""
    merged = dict(_slot_resident_live_location_map(data, hass=hass))
    merged.update(_global_resident_live_location_overrides(data, hass=hass))
    return merged


def _map_resident_live_location_get(
    m: dict[str, bool],
    person_id: str,
    default: bool = False,
    *,
    hass=None,
    data: dict | None = None,
) -> bool:
    return _map_resident_location_history_get(
        m,
        person_id,
        default,
        hass=hass,
        data=data,
    )


_USER_PRIMARY_LOCATION_KEYS = (
    "primaryLocationDevice",
    "primaryLocationDeviceManualRequired",
)


def _scrub_primary_location_device_from_user_config(entry: dict) -> bool:
    """Primary location prefs live on the user row, not ``entry['config']``."""
    if not isinstance(entry, dict):
        return False
    cfg = entry.get("config")
    if not isinstance(cfg, dict):
        return False
    changed = False
    for key in _USER_PRIMARY_LOCATION_KEYS:
        if key in cfg:
            cfg.pop(key, None)
            changed = True
    return changed


def _entry_primary_location_device_tracker(entry: dict) -> str:
    """Account-level primary tracker on the Finest user / invite storage row."""
    if not isinstance(entry, dict):
        return ""
    return str(entry.get("primaryLocationDevice") or "").strip().lower()


def _entry_primary_location_device_manual_required(entry: dict) -> bool:
    if not isinstance(entry, dict):
        return False
    return bool(entry.get("primaryLocationDeviceManualRequired", False))


def _set_entry_primary_location_device(
    entry: dict,
    tracker_id: str,
    *,
    mark_manual: bool,
) -> None:
    """Persist account primary on the user row (not dashboard ``config``)."""
    if not isinstance(entry, dict):
        return
    if tracker_id:
        entry["primaryLocationDevice"] = tracker_id
        entry["primaryLocationDeviceManualRequired"] = False
    else:
        entry["primaryLocationDevice"] = ""
        entry["primaryLocationDeviceManualRequired"] = bool(mark_manual)
    _scrub_primary_location_device_from_user_config(entry)


def _strip_primary_location_device_from_incoming_config(cfg: dict) -> None:
    """Dashboard save must not overwrite account primary (dedicated websocket command only)."""
    if not isinstance(cfg, dict):
        return
    for key in _USER_PRIMARY_LOCATION_KEYS:
        cfg.pop(key, None)


def _global_primary_location_device_overrides(data: dict, hass=None) -> dict[str, str]:
    """HA-native accounts (no Finest invite slot) store per-person tracker in their row."""
    out: dict[str, str] = {}
    for key, entry in data.items():
        if not isinstance(key, str) or not fcfg.is_user_storage_key(key) or not isinstance(entry, dict):
            continue
        if ors.is_user_invite_storage_row(key, entry):
            continue
        pid = ""
        if hass is not None:
            pid = _person_entity_id_for_finest_config_row(hass, data, key, entry)
        if not pid:
            pid = f"person.{_norm_username(key)}"
        vv = _entry_primary_location_device_tracker(entry)
        if vv and (vv.startswith("device_tracker.") or vv.startswith("sensor.")):
            out[pid.strip().lower()] = vv
    return out


def _primary_location_device_merged_map(data: dict, hass=None) -> dict[str, str]:
    """Invite/resident slots plus per-person row overrides."""
    merged: dict[str, str] = {}
    for key, entry in data.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            continue
        if not fcfg.is_user_storage_key(key):
            continue
        if not ors.is_user_invite_storage_row(key, entry):
            continue
        person_id = f"person.{_norm_username(key)}"
        slot = _normalize_guest_slot(person_id, entry)
        canon = str(slot.get("person_entity_id") or person_id).strip().lower()
        if not canon.startswith("person."):
            continue
        tracker = str(slot.get("primaryLocationDevice") or "").strip().lower()
        if tracker and (tracker.startswith("device_tracker.") or tracker.startswith("sensor.")):
            merged[canon] = tracker
    merged.update(_global_primary_location_device_overrides(data, hass=hass))
    return merged


def _global_primary_manual_required_overrides(data: dict, hass=None) -> dict[str, bool]:
    """HA-native owner rows: per-person manual-primary flag (no Finest invite slot)."""
    out: dict[str, bool] = {}
    for key, entry in data.items():
        if not isinstance(key, str) or not fcfg.is_user_storage_key(key) or not isinstance(entry, dict):
            continue
        if ors.is_user_invite_storage_row(key, entry):
            continue
        pid = f"person.{_norm_username(key)}"
        out[pid] = _entry_primary_location_device_manual_required(entry)
    return out


def _primary_location_manual_required_merged_map(data: dict, hass=None) -> dict[str, bool]:
    """Invite/resident slots plus owner-row overrides for primary-device manual pick."""
    merged: dict[str, bool] = {}
    for key, entry in data.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            continue
        if not fcfg.is_user_storage_key(key):
            continue
        if not ors.is_user_invite_storage_row(key, entry):
            continue
        person_id = f"person.{_norm_username(key)}"
        slot = _normalize_guest_slot(person_id, entry)
        canon = str(slot.get("person_entity_id") or person_id).strip().lower()
        if not canon.startswith("person."):
            continue
        merged[canon] = bool(slot.get("primaryLocationDeviceManualRequired", False))
    merged.update(_global_primary_manual_required_overrides(data, hass=hass))
    return merged


def _resolve_storage_key_from_candidates(data: dict, candidates: set[str], preferred: str = "") -> str:
    preferred_norm = _norm_username(preferred) if preferred else ""
    # Reserved rows such as `__global__` hold household-wide settings and are never a
    # user's own row; without this a caller could name one and have it treated as such.
    if preferred_norm and not fcfg.is_user_storage_key(preferred_norm):
        preferred_norm = ""
    ordered = []
    if preferred_norm:
        ordered.extend(sorted(_username_variants(preferred_norm)))
    ordered.extend(sorted(candidates))

    # 1) First existing entry among ordered candidates.
    for cand in ordered:
        if cand and fcfg.is_user_storage_key(cand) and isinstance(data.get(cand), dict):
            return cand
    # 2) Preferred username (even if no entry yet).
    if preferred_norm:
        return preferred_norm
    return ""


def _merge_user_storage_rows(target_entry: dict, source_entry: dict) -> bool:
    changed = False
    if not isinstance(target_entry, dict) or not isinstance(source_entry, dict):
        return False

    target_cfg = _load_merged_config(target_entry)
    source_cfg = _load_merged_config(source_entry)

    if source_cfg:
        for key, value in source_cfg.items():
            if key == "perDevice":
                continue
            if key not in target_cfg:
                target_cfg[key] = copy.deepcopy(value)
                changed = True

        source_pd = source_cfg.get("perDevice")
        if isinstance(source_pd, dict):
            target_pd = target_cfg.setdefault("perDevice", {})
            for dev_id, source_slot in source_pd.items():
                if not isinstance(source_slot, dict):
                    continue
                existing_slot = target_pd.get(dev_id)
                if not isinstance(existing_slot, dict):
                    target_pd[dev_id] = copy.deepcopy(source_slot)
                    changed = True
                    continue
                for k, v in source_slot.items():
                    if k not in existing_slot:
                        existing_slot[k] = copy.deepcopy(v)
                        changed = True
        _store_merged_config(target_entry, target_cfg)

    metadata_keys = (
        "primaryLocationDevice",
        "primaryLocationDeviceManualRequired",
        _SHARE_SELF_KEY,
        _SHARE_SELF_LIVE_KEY,
        "display_name",
        "user_type",
        _VIEW_OTHERS_KEY,
        "show_resident_list",
        "show_guest_list",
    )
    source_newer = False
    try:
        source_newer = float(source_entry.get("updated_at") or 0.0) >= float(
            target_entry.get("updated_at") or 0.0
        )
    except Exception:
        source_newer = False

    # Two rows of one person: access that either of them ended or paused stays
    # so, and a row made up with the defaults does not turn a resident into a
    # guest.
    for flag in ("revoked", "account_on_hold"):
        if source_entry.get(flag) and not target_entry.get(flag):
            target_entry[flag] = True
            for detail in ("hold_reason", "expiry_hold_started_at"):
                if source_entry.get(detail):
                    target_entry[detail] = copy.deepcopy(source_entry[detail])
            changed = True

    for key in metadata_keys:
        if key not in source_entry:
            continue
        if key not in target_entry:
            target_entry[key] = copy.deepcopy(source_entry[key])
            changed = True
            continue
        if key == "user_type" and target_entry.get(key) == "resident":
            continue
        if source_newer and target_entry.get(key) != source_entry.get(key):
            target_entry[key] = copy.deepcopy(source_entry[key])
            changed = True

    try:
        target_updated = float(target_entry.get("updated_at") or 0.0)
    except Exception:
        target_updated = 0.0
    try:
        source_updated = float(source_entry.get("updated_at") or 0.0)
    except Exception:
        source_updated = 0.0
    merged_updated = max(target_updated, source_updated)
    if float(target_entry.get("updated_at") or 0.0) != merged_updated:
        target_entry["updated_at"] = merged_updated
        changed = True

    return changed


def _dedupe_storage_rows_for_person(
    data: dict,
    person_entity_id: str,
    *,
    hass=None,
    preferred_keep_key: str = "",
) -> tuple[bool, str]:
    keys = _storage_keys_for_person_entity_id(data, person_entity_id, hass=hass)
    if len(keys) <= 1:
        return False, (keys[0] if keys else "")

    preferred = _norm_username(preferred_keep_key)
    if preferred and preferred in keys:
        keep_key = preferred
    else:
        keep_key = _canonical_storage_key_for_person(data, keys)
    if not keep_key:
        return False, ""

    keep_entry = _get_user_entry(data, keep_key)
    if not isinstance(keep_entry, dict):
        keep_entry = _new_finest_user_storage_row()

    changed = False
    for key in keys:
        if key == keep_key:
            continue
        other_entry = _get_user_entry(data, key)
        if isinstance(other_entry, dict):
            if _merge_user_storage_rows(keep_entry, other_entry):
                changed = True
        if key in data:
            data.pop(key, None)
            changed = True

    if data.get(keep_key) is not keep_entry:
        data[keep_key] = keep_entry
        changed = True
    return changed, keep_key


def _person_friendly_name(hass, person_entity_id: str) -> str:
    state = hass.states.get(person_entity_id)
    attrs = state.attributes or {} if state else {}
    friendly = str(attrs.get("friendly_name", "") or "").strip()
    if friendly:
        return friendly
    if person_entity_id.startswith("person."):
        return person_entity_id.split(".", 1)[1].replace("_", " ").strip()
    return person_entity_id


def _ensure_co_owner_access_slot(data: dict, person_id: str, hass=None) -> str:
    """Return storage key for a co-owner invite slot, creating a resident row if needed."""
    slot_storage_key = _find_slot_storage_key_by_person_entity_id(data, person_id)
    if slot_storage_key:
        return slot_storage_key
    if not _person_id_is_co_owner_only(data, person_id, hass=hass):
        return ""
    slot_storage_key = _derived_slot_username(person_id)
    if not slot_storage_key:
        return ""
    _materialize_invite_slot_row(data, slot_storage_key)
    sk = _norm_username(slot_storage_key)
    entry = _get_user_entry(data, sk)
    if isinstance(entry, dict):
        entry["user_type"] = "resident"
        data[sk] = entry
    return slot_storage_key


async def _apply_owner_profile_display_name(
    hass,
    data: dict,
    store: Store,
    connection,
    msg: dict,
    *,
    person_id: str,
    actor_user,
) -> None:
    """Update display name for an owner/co-owner editing their own profile only."""
    display_name = str(msg.get("display_name", "") or "").strip()
    if not display_name:
        connection.send_error(
            msg["id"],
            "invalid_display_name",
            "Enter a name.",
        )
        return
    resolved_pid = await _resolve_person_entity_for_session_user(hass, actor_user)
    target_pid = str(resolved_pid or person_id or "").strip().lower()
    if not target_pid.startswith("person."):
        target_pid = str(person_id or "").strip().lower()
    if _invite_display_name_in_use(data, display_name, exclude_person_entity_id=target_pid):
        connection.send_error(
            msg["id"],
            "duplicate_display_name",
            f"A user named '{display_name}' already exists.",
        )
        return

    warnings: list[str] = []
    ok_name, name_err = await _set_user_name(hass, actor_user, display_name)
    if not ok_name:
        warnings.append(f"failed_to_update_user_name({name_err or 'unknown_error'})")
    ok_person_name, person_name_err = await _set_person_name(
        hass,
        target_pid,
        display_name,
        user_id=str(getattr(actor_user, "id", "") or ""),
    )
    if not ok_person_name:
        warnings.append(
            f"failed_to_update_person_name({person_name_err or 'unknown_error'})"
        )

    storage_key = _storage_key_for_person_entity_id(data, target_pid)
    if not storage_key:
        storage_key = _resolve_storage_key_from_candidates(
            data, _session_identity_candidates(actor_user)
        )
    if storage_key:
        sk = _norm_username(storage_key)
        entry = data.get(sk)
        if isinstance(entry, dict):
            entry["display_name"] = display_name
            entry["updated_at"] = time.time()
            data[sk] = entry
            await _persist_config_store(hass, data)

    slot = _normalize_guest_slot(
        target_pid,
        {
            "display_name": display_name,
            "person_entity_id": target_pid,
        },
    )
    connection.send_result(
        msg["id"],
        {"status": "success", "guest_slot": slot, "warnings": warnings},
    )


def _remove_co_owner_in_data(data: dict, *, person_id: str, storage_key: str, hass=None) -> None:
    """Take one person off the co-owner list and leave the others as they are.

    The list holds logins. Writing it back from the persons that could be found
    dropped every co-owner whose person could not be (INTC-12).
    """
    pid = str(person_id or "").strip().lower()
    sk = _norm_username(storage_key)
    keep = [
        u
        for u in _co_owner_usernames_from_data(data, hass=hass)
        if _norm_username(u)
        and _norm_username(u) != sk
        and (not pid or _person_entity_id_for_username(hass, data, u) != pid)
    ]
    global_entry = _get_global_entry(data)
    global_entry[CONF_CO_OWNER_USERNAMES] = keep
    global_entry["updated_at"] = time.time()
    data["__global__"] = global_entry
    if hass is not None:
        _update_options_fields(hass, {CONF_CO_OWNER_USERNAMES: keep})


def _add_co_owner_in_data(data: dict, person_id: str, hass=None) -> None:
    """Add one person's login to the co-owner list."""
    uname = _norm_username(_storage_key_for_person_entity_id(data, person_id, hass=hass))
    if not uname:
        return
    names = _normalize_usernames(
        [*_co_owner_usernames_from_data(data, hass=hass), uname]
    )
    global_entry = _get_global_entry(data)
    global_entry[CONF_CO_OWNER_USERNAMES] = names
    global_entry["updated_at"] = time.time()
    data["__global__"] = global_entry
    if hass is not None:
        _update_options_fields(hass, {CONF_CO_OWNER_USERNAMES: names})


def _invite_role_refusal(
    data: dict, hass, username: str, role: str
) -> tuple[str, str]:
    """Why an invite cannot give ``username`` the owner or co-owner role, or
    ("", ""). A home has one owner: ``owner`` is only ever the owner already
    there (a re-invite), and the owner is never made a co-owner by an invite
    (that would leave the home without one)."""
    uname = _norm_username(username)
    owners = {_norm_username(u) for u in _owner_usernames_from_data(data, hass=hass)}
    if role == "owner" and owners and uname not in owners:
        return OWNER_EXISTS_CODE, OWNER_EXISTS_MESSAGE
    if role == "co_owner" and uname in owners:
        return "forbidden", "They own this home."
    return "", ""


def _login_collides_with_owner_login(data: dict, hass, username: str) -> bool:
    """Whether a login would be read as the owner's or a co-owner's without
    being that configured login (SEC-55).

    Owner checks match a bare name against the local part of an email
    (``_login_ids_match``: ``stefan`` is ``stefan@home.rs``), so that an owner
    written as an email in Settings still matches their vault login. Invites
    checked roles and the person entity, never this: a co-owner invited a
    guest called ``stefan``, enrolled it themselves, and that session was the
    main owner in every owner-gated command.
    """
    uname = _norm_username(username)
    if not uname:
        return False
    configured = {
        _norm_username(u)
        for u in (
            *_owner_usernames_from_data(data, hass=hass),
            *_co_owner_usernames_from_data(data, hass=hass),
        )
        if _norm_username(u)
    }
    if uname in configured:
        # That very login: re-inviting the owner or a co-owner, which the
        # owner-target guards decide.
        return False
    return any(_login_ids_match(uname, c) for c in configured)


def _assign_invite_owner_role(
    hass,
    data: dict,
    storage_key: str,
    *,
    role: str,
) -> None:
    """Add a freshly invited username as owner or co-owner (mutually exclusive).

    Never a second owner, and never the owner demoted: the invite handlers
    refuse both first (``_invite_role_refusal``); this only makes sure."""
    uname = _norm_username(storage_key)
    if not uname or role not in ("owner", "co_owner"):
        return
    if _invite_role_refusal(data, hass, uname, role)[0]:
        _LOGGER.warning(
            "Finest: did not make %s %s: a home has one owner", uname, role
        )
        return
    owners = [
        u
        for u in _owner_usernames_from_data(data, hass=hass)
        if _norm_username(u) and _norm_username(u) != uname
    ]
    co_owners = [
        u
        for u in _co_owner_usernames_from_data(data, hass=hass)
        if _norm_username(u) and _norm_username(u) != uname
    ]
    if role == "owner":
        owners.append(uname)
    else:
        co_owners.append(uname)
    owners = _normalize_usernames(owners)
    co_owners = _normalize_usernames(co_owners)
    global_entry = _get_global_entry(data)
    global_entry[CONF_OWNER_USERNAMES] = owners
    global_entry[CONF_CO_OWNER_USERNAMES] = co_owners
    global_entry["updated_at"] = time.time()
    data["__global__"] = global_entry
    entry = _get_user_entry(data, uname)
    if not isinstance(entry, dict):
        data[uname] = _new_finest_user_storage_row(privileged=True)
    else:
        ors.persist_resident_slot_fields(entry)
        data[uname] = entry
    if hass is not None:
        _update_options_fields(
            hass,
            {
                CONF_OWNER_USERNAMES: owners,
                CONF_CO_OWNER_USERNAMES: co_owners,
            },
        )


async def _async_session_self_person_ids(
    hass, data: dict, session_user
) -> set[str]:
    """``person.*`` ids that may represent the signed-in user (profile self-edit)."""
    out: set[str] = set()
    if session_user is None:
        return out

    actor_person = await _resolve_person_entity_for_session_user(hass, session_user)
    if actor_person.startswith("person."):
        out.add(actor_person.strip().lower())

    session_candidates = await _session_own_names(hass, session_user)
    for cand in session_candidates:
        pid = _person_entity_id_for_username(hass, data, cand)
        if pid.startswith("person."):
            out.add(pid.strip().lower())
        pid_async = await _async_person_entity_id_for_username(hass, data, cand)
        if pid_async.startswith("person."):
            out.add(pid_async.strip().lower())

    session_user_id = _norm_loose_id(getattr(session_user, "id", "") or "")
    if session_user_id:
        try:
            for state in hass.states.async_all("person"):
                attrs = state.attributes or {}
                if _norm_loose_id(attrs.get("user_id", "") or "") == session_user_id:
                    out.add(state.entity_id.strip().lower())
        except Exception:
            pass

    storage_key = _find_slot_storage_key_for_session(
        hass, data, session_user
    )
    if not storage_key:
        for cand in session_candidates:
            if cand and isinstance(data.get(cand), dict) and fcfg.is_user_storage_key(cand):
                storage_key = _norm_username(cand)
                break
    if storage_key:
        entry = _get_user_entry(data, storage_key)
        out.update(
            _person_entity_id_aliases_for_storage_row(
                hass, data, storage_key, entry if isinstance(entry, dict) else None
            )
        )

    return out


async def _person_id_is_session_self(
    hass, data: dict, session_user, person_entity_id: str
) -> bool:
    person_norm = str(person_entity_id or "").strip().lower()
    if not person_norm.startswith("person."):
        return False
    self_ids = await _async_session_self_person_ids(hass, data, session_user)
    return person_norm in self_ids


def _session_is_configured_owner_or_co_owner(
    data: dict, session_user, *, hass=None
) -> bool:
    if session_user is None:
        return False
    if bool(getattr(session_user, "is_admin", False)):
        return True
    session_candidates = _session_identity_candidates(session_user)
    owner_usernames = _owner_usernames_from_data(data, hass=hass)
    co_owner_usernames = _co_owner_usernames_from_data(data, hass=hass)
    return _username_matches_configured_owner_lists(
        session_candidates,
        owner_usernames,
        co_owner_usernames,
    )


async def _session_may_set_own_profile_picture(
    hass, data: dict, session_user, username: str
) -> bool:
    """Self profile photo: owners, co-owners, and residents; not guests."""
    if session_user is None:
        return False
    self_ids = await _async_session_self_person_ids(hass, data, session_user)
    if not self_ids:
        return False
    if _session_is_configured_owner_or_co_owner(data, session_user, hass=hass):
        return True
    saw_resident = False
    for pid in self_ids:
        ut = _user_type_for_person_from_storage(data, pid)
        if ut == "guest":
            return False
        if ut == "resident":
            saw_resident = True
    return saw_resident


async def _async_resolved_person_entity_id_for_storage_row(
    hass,
    data: dict,
    storage_key: str,
    entry: dict | None = None,
) -> str:
    """Canonical live ``person.*`` for a Finest login row (HA ``user_id`` link wins)."""
    sk = _norm_username(storage_key)
    if not sk:
        return ""
    if entry is None and isinstance(data, dict):
        entry = _get_user_entry(data, sk)
    if isinstance(entry, dict):
        stored = str(entry.get("person_entity_id") or "").strip().lower()
        if stored.startswith("person.") and hass is not None:
            try:
                if hass.states.get(stored) is not None:
                    return stored
            except Exception:
                return stored
        elif stored.startswith("person."):
            return stored
    pid = await _async_person_entity_id_for_username(hass, data, sk)
    if pid.startswith("person."):
        return pid.strip().lower()
    sync_pid = _resolved_person_entity_id_for_storage_row(hass, data, sk, entry)
    if sync_pid.startswith("person."):
        return sync_pid.strip().lower()
    return ""


def _person_entity_id_for_finest_config_row(hass, data: dict, storage_key: str, entry: dict) -> str:
    """Map a ``finest_app`` config-store row to a canonical ``person.*`` id (for app roster filtering)."""
    if not isinstance(storage_key, str) or not fcfg.is_user_storage_key(storage_key):
        return ""
    if not isinstance(entry, dict):
        return ""
    return _resolved_person_entity_id_for_storage_row(hass, data, storage_key, entry)


def _finest_configured_person_entity_ids(hass, data: dict | None) -> list[str]:
    """Every ``person.*`` linked to a non-global row in the Finest app config store."""
    if not isinstance(data, dict):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for key, entry in data.items():
        if not isinstance(key, str) or not fcfg.is_user_storage_key(key):
            continue
        if not isinstance(entry, dict):
            continue
        pid = _person_entity_id_for_finest_config_row(hass, data, key, entry)
        if not pid or not pid.startswith("person."):
            continue
        if pid in seen:
            continue
        seen.add(pid)
        out.append(pid)
    out.sort()
    return out


async def _resolve_session_slot_person(
    hass,
    data: dict,
    session_user,
    actor_person: str = "",
) -> tuple[str, str]:
    """Return ``(storage_key, person_entity_id)`` for the signed-in session."""
    storage_key = _find_slot_storage_key_for_session(
        hass, data, session_user, actor_person
    )
    if not storage_key:
        return "", ""
    entry = _get_user_entry(data, storage_key)
    person_id = await _async_resolved_person_entity_id_for_storage_row(
        hass, data, storage_key, entry
    )
    if not person_id.startswith("person."):
        return storage_key, ""
    if isinstance(entry, dict):
        stored = str(entry.get("person_entity_id") or "").strip().lower()
        if stored != person_id:
            entry["person_entity_id"] = person_id
            if not str(entry.get("username") or "").strip():
                entry["username"] = _norm_username(storage_key)
            entry["updated_at"] = time.time()
            data[storage_key] = entry
            await _persist_config_store(hass, data)
    return storage_key, person_id


def _user_type_for_person_from_storage(
    data: dict, person_entity_id: str, *, hass=None
) -> str:
    target = str(person_entity_id or "").strip().lower()
    if not target.startswith("person."):
        return "resident"
    for key, entry in data.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            continue
        if not fcfg.is_user_storage_key(key):
            continue
        if not ors.is_user_invite_storage_row(key, entry):
            continue
        if not _person_entity_id_matches_storage_row(hass, data, key, target, entry):
            continue
        kind = _entry_user_type(entry)
        if kind in ("guest", "resident"):
            return kind
        slot_pid = _resolved_person_entity_id_for_storage_row(hass, data, key, entry)
        if not slot_pid.startswith("person."):
            slot_pid = f"person.{_norm_username(key)}"
        slot = _normalize_guest_slot(slot_pid, entry, data=data, hass=hass)
        normalized_kind = str(slot.get("user_type", "guest") or "guest").strip().lower()
        return normalized_kind if normalized_kind in ("guest", "resident") else "guest"
    if _is_guest_person_entity_id(target):
        return "guest"
    return "resident"


async def _resolve_ha_user_for_person_entity(hass, person_entity_id: str):
    state = hass.states.get(person_entity_id)
    attrs = state.attributes or {} if state else {}
    user_id = str(attrs.get("user_id", "") or "").strip()
    if not user_id:
        return None, "This person is not linked to a Home Assistant user."
    try:
        user = await hass.auth.async_get_user(user_id)
    except Exception as e:
        return None, str(e)
    if user is None:
        return None, "This user no longer exists."
    return user, None


def _qr_invite_expired(now_ts: float, slot: dict) -> bool:
    if not _slot_qr_security_active(slot):
        return False
    qr_exp = slot.get("qr_expires_at")
    if qr_exp is None:
        return False
    try:
        return float(qr_exp) <= now_ts
    except Exception:
        return False


def _qr_uses_exhausted(slot: dict) -> bool:
    if not _slot_qr_security_active(slot):
        return False
    try:
        return int(slot.get("qr_uses_remaining", 0)) <= 0
    except Exception:
        return True


def _clear_slot_invite_qr_fields(slot: dict) -> bool:
    """Remove invite QR security metadata. Returns True when a QR was configured."""
    had_qr = _slot_qr_security_active(slot)
    slot["qr_max_uses"] = 1
    slot["qr_uses_remaining"] = 0
    slot["qr_expires_at"] = None
    slot["qr_pin_salt"] = ""
    slot["qr_pin_verifier"] = ""
    slot["updated_at"] = time.time()
    return had_qr


def _materialize_invite_slot_row(data: dict, storage_key: str) -> None:
    """Ensure a storage row exists for an invitation slot (idempotent).

    Call from guest/resident invite handlers immediately before the first
    ``_write_guest_settings_for_username`` for that slot.
    """
    sk = _norm_username(storage_key)
    if not sk or isinstance(data.get(sk), dict):
        return
    data[sk] = _new_finest_user_storage_row()


def _entry_user_type(entry: dict) -> str:
    return ors.entry_user_type(entry)


def _find_slot_storage_key_by_person_entity_id(
    data: dict, slot_person_entity_id: str, *, hass=None
) -> str:
    """The row of this person: one that says so, before one merely named like it."""
    keys = _storage_keys_for_person_entity_id(data, slot_person_entity_id, hass=hass)
    return keys[0] if keys else ""


def _normalize_home_config(cfg: dict | None) -> dict:
    """Working-copy merge (layout + prefs in ``perDevice``) for in-memory handlers."""
    merged = copy.deepcopy(fds.BASE_CONFIG)
    if not isinstance(cfg, dict):
        merged["perDevice"] = {}
        return merged
    for k, v in cfg.items():
        if k == "perDevice":
            continue
        merged[k] = copy.deepcopy(v)
    pd = cfg.get("perDevice")
    merged["perDevice"] = copy.deepcopy(pd) if isinstance(pd, dict) else {}
    return merged


def _dashboard_layout_root(entry: dict) -> dict:
    return entry.setdefault("dashboard_layout", fsg.default_layout_root())


def _persist_layout_bundle_to_sync_group(
    entry: dict, merged_cfg: dict, device_id: str, bundle: dict
) -> None:
    """Write shared layout once to ``syncGroups[gid]`` and refresh hydrated device rows."""
    dev = str(device_id or "").strip()
    if not dev:
        return
    root = _dashboard_layout_root(entry)
    pd = root.setdefault("perDevice", {})
    if not isinstance(pd, dict):
        pd = {}
        root["perDevice"] = pd
    raw_install = pd.get(dev)
    install, _ = fsg.split_device_slot(raw_install if isinstance(raw_install, dict) else {})
    gid = fsg.ensure_sync_group_id(install)
    pd[dev] = install
    sg = root.setdefault("syncGroups", {})
    if not isinstance(sg, dict):
        sg = {}
        root["syncGroups"] = sg
    fsg.write_shared_layout(sg, gid, bundle if isinstance(bundle, dict) else {})
    merged_pd = merged_cfg.setdefault("perDevice", {})
    if not isinstance(merged_pd, dict):
        merged_pd = {}
        merged_cfg["perDevice"] = merged_pd
    for kid, inst in pd.items():
        if not isinstance(kid, str) or not isinstance(inst, dict):
            continue
        if str(inst.get("dashboardSyncGroupId") or "").strip() != gid:
            continue
        merged_pd[kid.strip()] = fsg.hydrate_device_view(inst, sg, kid.strip())


def _load_merged_config(entry: dict) -> dict:
    fds.coerce_storage_entry(entry)
    main = fds.normalize_main_config(entry.get("config"))
    lo_root = _dashboard_layout_root(entry)
    hydrated = fsg.hydrate_all_devices(lo_root)
    return _normalize_home_config({**main, "perDevice": hydrated})


def _store_merged_config(entry: dict, merged: dict) -> None:
    merged_pd = merged.get("perDevice") if isinstance(merged.get("perDevice"), dict) else {}
    main_pd: dict[str, dict] = {}
    for dev_id, slot in merged_pd.items():
        kk = str(dev_id or "").strip()
        if not kk:
            continue
        install, _ = fsg.split_device_slot(slot if isinstance(slot, dict) else {})
        main_pd[kk] = install
    household = {k: copy.deepcopy(v) for k, v in merged.items() if k != "perDevice"}
    for key in _USER_PRIMARY_LOCATION_KEYS:
        household.pop(key, None)
    entry["config"] = fds.normalize_main_config({**household, "perDevice": main_pd})
    lo_root = _dashboard_layout_root(entry)
    fsg.dehydrate_merged_per_device(lo_root, merged_pd)
    entry["dashboard_layout"] = lo_root
    entry["updated_at"] = time.time()
    _scrub_primary_location_device_from_user_config(entry)


def _invite_display_name_in_use(
    data: dict, display_name: str, exclude_person_entity_id: str = ""
) -> bool:
    wanted = _norm_username(display_name)
    if not wanted:
        return False
    exclude = str(exclude_person_entity_id or "").strip().lower()
    for key, entry in data.items():
        if not fcfg.is_user_storage_key(key) or not isinstance(entry, dict):
            continue
        slot_id = str(entry.get("person_entity_id") or f"person.{key}").strip().lower()
        if exclude and slot_id == exclude:
            continue
        current_name = _norm_username(str(entry.get("display_name", "") or ""))
        if current_name and current_name == wanted:
            return True
    return False


_LIFETIME_KEYS = ("is_indefinite_lifetime", "lifetime_unit", "lifetime_value")

#: What an owner decides about a member: what a save must not put back from an
#: older copy. Not the whole row, which also holds the member's own settings.
_ACCESS_REVISION_KEYS = (
    "display_name",
    "user_type",
    "local_access_only",
    "permissions_mode",
    "allowed_domains",
    "allowed_entity_ids",
    "allowed_area_ids",
    "expires_at",
    "revoked",
    "account_on_hold",
    "hold_reason",
    "feature_permissions",
    "people_shown_on_map",
    "view_others_location_history",
)


def _access_revision(slot: dict) -> str:
    """Names the access a member has now. A form sends back the one it was
    opened on, and a save from an older one is refused (SEC-83)."""
    access = {}
    for key in _ACCESS_REVISION_KEYS:
        value = slot.get(key)
        access[key] = sorted(map(str, value)) if isinstance(value, list) else value
    raw = json.dumps(access, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _slot_is_resident(slot: dict) -> bool:
    return str(slot.get("user_type", "guest") or "guest").strip().lower() == "resident"


def _expiry_for_slot(now_ts: float, slot: dict):
    # A resident lives here: an end date sent for one is the form's leftover
    # from before Resident was chosen, and nobody is shown it (APPS-7).
    if _slot_is_resident(slot):
        return None
    if bool(slot.get("is_indefinite_lifetime", True)):
        return None
    unit = slot.get("lifetime_unit", "days")
    value = max(1, int(slot.get("lifetime_value", 1)))
    if unit == "minutes":
        return now_ts + (value * 60)
    if unit == "hours":
        return now_ts + (value * 3600)
    return now_ts + (value * 86400)


async def _apply_expiry_if_needed(
    hass,
    data: dict,
    person_id: str,
    slot: dict,
) -> bool:
    """If a slot just crossed its expiry, persist hold state, disable creds, and notify.

    Returns True when the expiry was first applied (caller should deny access).
    Returns False when not expired or already in expiry hold (no-op).
    """
    now_ts = time.time()
    if not _guest_slot_is_expired(now_ts, slot):
        return False
    if slot.get("hold_reason") == "invitation_expired":
        # Already applied; credentials already disabled.
        return True
    auth_username = str(slot.get("username") or "").strip()
    slot_storage_key = _norm_username(auth_username)
    if not slot_storage_key:
        return False

    slot["revoked"] = True
    slot["account_on_hold"] = True
    slot["hold_reason"] = "invitation_expired"
    slot["expiry_hold_started_at"] = now_ts
    slot["updated_at"] = now_ts
    if not _write_guest_settings_for_username(data, slot_storage_key, slot):
        _LOGGER.error(
            "Finest: could not pause the expired invitation for %r, because its "
            "details are missing",
            slot_storage_key,
        )
        return False
    await _persist_config_store(hass, data)

    # Soft hold phase: the row and the login stay for 7 days so the owner can
    # extend access; the guest signs in again with their passkey then. What
    # ends now (WS-INIT-A-2): Finest's sessions, and control of devices (Read
    # Only; Home Assistant's own check does not read the hold). The login is
    # switched off, and every session revoked, in _run_expiry_purge_after.
    try:
        expired_user = await _get_ha_user_for_guest_slot(hass, person_id, auth_username)
    except Exception:  # noqa: BLE001
        expired_user = None
    await _sync_member_ha_group(hass, data, slot_storage_key, user=expired_user)
    if expired_user is not None:
        await _revoke_user_refresh_tokens(hass, expired_user, finest_only=True)

    try:
        await _notify_invite_permissions_state_change(
            hass,
            person_id,
            auth_username,
            account_on_hold=True,
            hold_reason="invitation_expired",
        )
    except Exception:
        pass

    _schedule_expiry_purge_task(hass, person_id, slot)
    _LOGGER.info(
        "Finest: the invitation for %s (%s) expired (%s), so their access is "
        "paused",
        person_id, auth_username, slot.get("expires_at"),
    )
    return True


def _schedule_expiry_purge_task(hass, person_id: str, slot: dict) -> None:
    """Schedule the 7-day credential purge for an expired invite slot.

    Safe to call multiple times — creates a new task each time, but the task
    re-checks the slot state before purging, so only the first one to fire wins.
    """
    started = float(slot.get("expiry_hold_started_at") or 0.0)
    if started <= 0:
        return  # Purge already completed (expiry_hold_started_at == 0.0 means purged).
    deadline = started + _EXPIRY_PURGE_DELAY_SECONDS
    delay = max(0.0, deadline - time.time())
    auth_username = str(slot.get("username") or "").strip()
    asyncio.create_task(
        _run_expiry_purge_after(hass, person_id, auth_username, started, delay)
    )
    _LOGGER.info(
        "Finest: the expired invitation for %s (%s) will be removed in %.0f "
        "seconds",
        person_id, auth_username, delay,
    )


async def _run_expiry_purge_after(
    hass,
    person_id: str,
    auth_username: str,
    hold_started_at: float,
    delay: float,
) -> None:
    """Wait *delay* seconds then hard-purge credentials for an expired invite.

    Re-loads the slot before acting so an owner extending access cancels the purge.
    Sets expiry_hold_started_at=0.0 after purge to signal completion.
    """
    try:
        if delay > 0:
            await asyncio.sleep(delay)

        data = await _load_config_store(hass)
        slot_storage_key = _norm_username(auth_username)
        if not slot_storage_key:
            return
        slot = _read_guest_settings_for_username(data, slot_storage_key, person_id)

        # Only purge if still in the same expiry hold (not extended / cleared by owner).
        if slot.get("hold_reason") != "invitation_expired":
            return
        stored_started = float(slot.get("expiry_hold_started_at") or 0.0)
        if stored_started <= 0 or stored_started != hold_started_at:
            return

        user = None
        try:
            user = await _get_ha_user_for_guest_slot(hass, person_id, auth_username)
        except Exception:
            pass
        if user is not None and _ha_user_is_privileged(user):
            # An administrator's login is never switched off from here, as in
            # purge_finest_user_slot: only its Finest sessions end.
            await _revoke_user_refresh_tokens(hass, user, finest_only=True)
        elif user is not None:
            await _revoke_user_refresh_tokens(hass, user)
            await _set_user_enabled(hass, user, False)
            await _remove_user_mobile_app_entries(hass, user)
            # Nobody pressed anything: the invitation ran out. Say what
            # happened to the login where the owner looks (the logbook).
            fhachanges.log_entry(
                hass,
                f"{auth_username}'s invitation expired, so Finest switched off their "
                "Home Assistant login and signed it out everywhere",
                entity_id=person_id if str(person_id).startswith("person.") else None,
            )

        await _purge_push_tokens_for_username(hass, auth_username)

        slot["expiry_hold_started_at"] = 0.0
        slot["updated_at"] = time.time()
        if not _write_guest_settings_for_username(data, slot_storage_key, slot):
            _LOGGER.error(
                "Finest: could not remove the expired invitation for %r, because "
                "its details are missing",
                slot_storage_key,
            )
            return
        await _persist_config_store(hass, data)
        _LOGGER.info(
            "Finest: removed the expired invitation for %s (%s)",
            person_id, auth_username,
        )
    except asyncio.CancelledError:
        pass
    except Exception as e:
        _LOGGER.error(
            "Finest: could not remove the expired invitation for %s (details: %s)",
            person_id,
            e,
        )


_EXPIRY_SWEEP_SECONDS = 60


async def _apply_due_expiries(hass) -> int:
    """Apply every invitation whose time ran out and nobody applied yet.

    Expiry used to be applied only when the guest's own app asked
    (``get_person_access_profile``), so a guest whose client never asked kept
    their access for good (WS-INIT-A-2). Runs at start and once a minute.
    """
    applied = 0
    data = await _load_config_store(hass)
    now_ts = time.time()
    for key, entry in list(data.items()):
        if not isinstance(key, str) or not isinstance(entry, dict):
            continue
        if not fcfg.is_user_storage_key(key):
            continue
        if not ors.is_user_invite_storage_row(key, entry):
            continue
        person_id = fmember._slot_person_id(hass, data, key, entry)
        slot = _read_guest_settings_for_username(data, key, person_id)
        if slot.get("hold_reason") == "invitation_expired":
            continue
        if not _guest_slot_is_expired(now_ts, slot):
            continue
        try:
            if await _apply_expiry_if_needed(hass, data, person_id, slot):
                applied += 1
        except Exception:  # noqa: BLE001 - one row must not stop the sweep
            _LOGGER.exception("Finest: could not apply the expiry of %s", person_id)
    return applied


def _start_expiry_sweep(hass) -> None:
    from datetime import timedelta

    from homeassistant.helpers.event import async_track_time_interval

    if hass.data[DOMAIN].get("expiry_sweep_unsub"):
        return

    async def _sweep(_now=None) -> None:
        try:
            await _apply_due_expiries(hass)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Finest: the invitation expiry check failed")

    hass.data[DOMAIN]["expiry_sweep_unsub"] = async_track_time_interval(
        hass, _sweep, timedelta(seconds=_EXPIRY_SWEEP_SECONDS)
    )


async def _recover_expiry_purge_tasks(hass) -> None:
    """Called once at startup: apply expiries that came due, re-schedule purges.

    Handles the case where HA was restarted before the purge deadline, and
    invitations that ran out while it was down.
    """
    try:
        await _apply_due_expiries(hass)
    except Exception as e:  # noqa: BLE001
        _LOGGER.error("Finest: could not apply expired invitations (details: %s)", e)
    try:
        data = await _load_config_store(hass)
        for key, entry in data.items():
            if not isinstance(key, str) or not isinstance(entry, dict):
                continue
            if not fcfg.is_user_storage_key(key):
                continue
            if not ors.is_user_invite_storage_row(key, entry):
                continue
            person_id = f"person.{key}"
            slot = _read_guest_settings_for_username(data, key, person_id)
            if slot.get("hold_reason") == "invitation_expired":
                _schedule_expiry_purge_task(hass, person_id, slot)
    except Exception as e:
        _LOGGER.error(
            "Finest: could not schedule the removal of expired invitations "
            "(details: %s)",
            e,
        )


async def _get_local_provider(hass):
    return next((p for p in hass.auth.auth_providers if p.type == "homeassistant"), None)


async def _set_user_enabled(hass, user, enabled: bool) -> tuple[bool, str | None]:
    try:
        await hass.auth.async_update_user(user, is_active=enabled)
        return True, None
    except Exception as e:
        return False, str(e)


async def _set_user_local_access_only(hass, user, local_only: bool) -> tuple[bool, str | None]:
    try:
        await hass.auth.async_update_user(user, local_only=local_only)
        return True, None
    except Exception as e:
        return False, str(e)


async def _sync_member_ha_group(hass, data: dict, storage_key: str, *, user=None) -> str:
    """Put a member in the Home Assistant group their access calls for.

    Called right after the owner changed them (invite, Change access, adopt,
    give access back), so their choice counts as explicit; see member_access.
    Never fails the caller: when Home Assistant does not take the member's own
    group they are made read-only instead, and the People tab says so.
    """
    try:
        # As stored now: another save's changes are in there and not in ``data``.
        if isinstance(data, fcfg.LoadedConfig):
            data = await _load_config_store(hass)
        return await fmember.async_sync_member_group(
            hass, data, storage_key, explicit=True, user=user
        )
    except Exception:  # noqa: BLE001
        _LOGGER.exception(
            "Finest: could not update the Home Assistant group of %s", storage_key
        )
        return fmember.STATUS_FAILED


async def _migrate_single_owner(hass, reason: str) -> None:
    """A home has one owner (the owner's rule, 2026-11-29). A stored owner list
    with more than one name keeps the first as the owner and makes the rest
    co-owners, written once to the entry options and the ``__global__`` row
    and logged. Every read already sees one owner before this runs
    (``ws_auth.one_owner_split``). A failure is logged and retried at the next
    start; it never blocks setup."""
    try:
        data = await _load_config_store(hass)
        global_entry = _get_global_entry(data)
        opts = _first_finest_options(hass) or {}
        opt_owners = _normalize_usernames(opts.get(CONF_OWNER_USERNAMES))
        stored_owners = _normalize_usernames(global_entry.get(CONF_OWNER_USERNAMES))
        if len(opt_owners) <= 1 and len(stored_owners) <= 1:
            return
        owners_raw = opt_owners or stored_owners
        co_raw = _normalize_usernames(
            opts.get(CONF_CO_OWNER_USERNAMES)
        ) or _normalize_usernames(global_entry.get(CONF_CO_OWNER_USERNAMES))
        owners, co_owners = one_owner_split(owners_raw, co_raw)
        global_entry[CONF_OWNER_USERNAMES] = owners
        global_entry[CONF_CO_OWNER_USERNAMES] = co_owners
        global_entry["updated_at"] = time.time()
        data["__global__"] = global_entry
        _update_options_fields(
            hass, {CONF_OWNER_USERNAMES: owners, CONF_CO_OWNER_USERNAMES: co_owners}
        )
        await _persist_config_store(hass, data)
        _LOGGER.warning(
            "Finest: a home has one owner now (%s). %s stays the owner; these "
            "owners became co-owners: %s",
            reason,
            owners[0] if owners else "nobody",
            ", ".join(u for u in owners_raw if u not in owners),
        )
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Finest: could not settle this home's one owner (%s)", reason)


async def _migrate_voice_permission(hass, reason: str) -> None:
    """The once-only voice grant for members who existed before the key
    (``permissions.migrate_voice_for_existing_members``). A failure is logged
    and retried at the next start; it never blocks setup."""
    try:
        data = await _load_config_store(hass)
        if fperm.voice_migration_done(data):
            return
        changed = fperm.migrate_voice_for_existing_members(data)
        await _persist_config_store(hass, data)
        _LOGGER.info(
            "Finest: voice is now given per person; the %d people already in "
            "this home keep it (%s): %s",
            len(changed),
            reason,
            ", ".join(sorted(changed)) or "nobody yet",
        )
    except Exception:  # noqa: BLE001
        _LOGGER.exception(
            "Finest: could not keep voice for the people already in this home (%s)",
            reason,
        )


async def _reconcile_member_ha_groups(hass, reason: str) -> None:
    try:
        data = await _load_config_store(hass)
        await fmember.async_reconcile_member_groups(hass, data, reason=reason)
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Finest: could not check who may control devices (%s)", reason)


async def _set_user_name(hass, user, name: str) -> tuple[bool, str | None]:
    try:
        await hass.auth.async_update_user(user, name=str(name))
        return True, None
    except Exception as e:
        return False, str(e)


async def _remove_user_best_effort(hass, user) -> tuple[bool, str | None]:
    if user is None:
        return True, None
    try:
        await hass.auth.async_remove_user(user)
        return True, None
    except Exception as e:
        return False, str(e)


async def _cleanup_failed_guest_creation(hass, provider, slot_username: str, user) -> None:
    # Best-effort rollback for partial provisioning failures.
    try:
        ok_remove_user, remove_user_err = await _remove_user_best_effort(hass, user)
        if ok_remove_user and user is not None:
            _LOGGER.warning(
                "Finest: setting up guest %s failed, so the new Home Assistant "
                "user was removed again",
                slot_username,
            )
        else:
            _LOGGER.error(
                "Finest: setting up guest %s failed, and the new Home Assistant "
                "user could not be removed (details: %s)",
                slot_username,
                remove_user_err,
            )
    except Exception as e:
        _LOGGER.exception(
            "Finest: setting up guest %s failed, and the new Home Assistant user "
            "could not be removed (details: %s)",
            slot_username,
            e,
        )

    # Removing the user removes its password row with its credential; this
    # catches a row whose credential never reached a user.
    try:
        await provider.async_remove_auth(slot_username)
        _LOGGER.warning(
            "Finest: setting up guest %s failed, so their new "
            "password sign-in was removed again",
            slot_username,
        )
    except InvalidUser:
        pass  # already gone with the user
    except Exception:  # noqa: BLE001 - a rollback must not hide the failure it undoes
        _LOGGER.exception(
            "Finest: setting up guest %s failed, and their new password sign-in "
            "could not be removed",
            slot_username,
        )


def _person_storage_collection(hass):
    """The people Home Assistant stores, the list Settings → People shows, or
    None while the person integration is not set up.

    Home Assistant keeps them on ``PersonData.storage_collection``. This used
    to read ``hass.data["person"]`` as a tuple, which it no longer is, so
    every caller silently skipped storage: deleting a member left their person
    on the People page (app#49), and renames, pictures and tracker cleanup
    never reached it either."""
    data = hass.data.get(DATA_PERSON)
    return getattr(data, "storage_collection", None)


def _resolve_person_storage_item_id(
    hass, person_entity_id: str, *, user_id: str | None = None
) -> str:
    """Map ``person.*`` to HA person storage ``id`` (People UI reads storage ``name``)."""
    pid = str(person_entity_id or "").strip().lower()
    if not pid.startswith("person."):
        return ""
    slug = pid.split(".", 1)[1]

    state = hass.states.get(pid)
    attrs = state.attributes or {} if state else {}
    attr_id = str(attrs.get(CONF_ID) or "").strip()
    if attr_id:
        return attr_id

    try:
        entry = er.async_get(hass).async_get(pid)
        if entry and entry.unique_id:
            rid = str(entry.unique_id).strip()
            if rid:
                return rid
    except Exception:
        pass

    uid = _norm_loose_id(user_id or "")
    if not uid:
        uid = _norm_loose_id(attrs.get("user_id", "") or "")

    storage = _person_storage_collection(hass)
    if storage is not None:
        for person in storage.async_items():
            item_id = str(person.get(CONF_ID) or "").strip()
            if not item_id:
                continue
            item_uid = _norm_loose_id(person.get("user_id", "") or "")
            if (uid and item_uid == uid) or item_id == slug:
                return item_id

    return slug


async def _set_person_name(
    hass,
    person_entity_id: str,
    name: str,
    *,
    user_id: str | None = None,
) -> tuple[bool, str | None]:
    """Sync display name to person storage (People UI) and entity registry."""
    pid = str(person_entity_id or "").strip().lower()
    if not pid.startswith("person."):
        return False, "invalid_person_entity_id"
    display = str(name or "").strip()
    if not display:
        return False, "empty_name"

    storage = _person_storage_collection(hass)
    target_id = _resolve_person_storage_item_id(hass, pid, user_id=user_id)

    storage_updated = False
    if storage is not None and target_id:
        known_ids = {
            str(person.get(CONF_ID) or "").strip()
            for person in storage.async_items()
            if str(person.get(CONF_ID) or "").strip()
        }
        if target_id not in known_ids:
            _LOGGER.warning(
                "Finest: could not update person %s, because Home Assistant has "
                "no stored entry for it",
                pid,
            )
            _LOGGER.debug(
                "Finest: person storage id %r not found for %s (known=%s)",
                target_id,
                pid,
                sorted(known_ids),
            )
        else:
            try:
                # Home Assistant updates the person.* entity from storage itself.
                await storage.async_update_item(target_id, {CONF_NAME: display})
                storage_updated = True
            except Exception as e:
                _LOGGER.warning(
                    "Finest: could not rename person %s: %s", pid, e
                )

    try:
        registry = er.async_get(hass)
        if registry.async_get(pid) is not None:
            registry.async_update_entity(pid, name=display)
    except Exception as e:
        if not storage_updated:
            return False, str(e)

    if not storage_updated:
        return False, "person_storage_not_updated"
    return True, None


def _normalize_person_picture_path(picture: str | None) -> str | None:
    """A person's picture as a path on this home ("/api/image/serve/…"), or
    None. Never an address of its own: every member's app loads the picture,
    and what it loads from the home it loads with that member's token."""
    raw = str(picture or "").strip()
    if not raw.startswith("/") or raw.startswith("//") or "\\" in raw:
        return None
    # "/\t/host/x": a browser drops tabs and newlines from a URL, so the panel
    # could have read it as //host/x (FIX-REVIEW Still open).
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return None
    return raw


async def _set_person_picture(
    hass, person_entity_id: str, picture: str | None
) -> tuple[bool, str | None]:
    """Set HA person ``picture`` (surfaces as ``entity_picture`` on ``person.*``)."""
    pid = str(person_entity_id or "").strip()
    if not pid.startswith("person."):
        return False, "invalid_person_entity_id"
    picture_val = _normalize_person_picture_path(picture)

    storage = _person_storage_collection(hass)
    storage_updated = False
    if storage is not None:
        try:
            target_id = _resolve_person_storage_item_id(hass, pid)
            await storage.async_update_item(target_id, {"picture": picture_val})
            storage_updated = True
        except Exception as e:
            _LOGGER.warning(
                "Finest: could not change the picture of person %s: %s", pid, e
            )

    try:
        registry = er.async_get(hass)
        entry = registry.async_get(pid)
        if entry is not None:
            registry.async_update_entity(pid, picture=picture_val)
    except Exception as e:
        if not storage_updated:
            return False, str(e)

    return True, None


async def _ensure_guest_person_entity(
    hass, person_entity_id: str, slot_username: str, user
) -> tuple[bool, str | None]:
    """Ensure a real HA person entity exists and is linked to this guest user."""
    user_id = str(getattr(user, "id", "") or "").strip()
    slug = person_entity_id.split(".", 1)[-1]
    base_name = slot_username or slug
    display_name = str(getattr(user, "name", "") or "").strip() or base_name
    storage = _person_storage_collection(hass)

    existing = hass.states.get(person_entity_id)
    if existing is not None:
        linked_user_id = str((existing.attributes or {}).get("user_id") or "").strip()
        if linked_user_id or not user_id or storage is None:
            return True, None
        # A person with no user: its member was deleted and the person stayed
        # (before app#49 was fixed, or removed by hand in Home Assistant).
        # The invite flow already refused a person that belongs to someone
        # else, so this one becomes the new member's.
        try:
            await storage.async_update_item(
                _resolve_person_storage_item_id(hass, person_entity_id),
                {"user_id": user_id},
            )
        except Exception as e:
            return False, f"person_link_failed({e})"
        await _set_person_name(hass, person_entity_id, display_name, user_id=user_id)
        return True, None

    if storage is not None and any(
        str(p.get(CONF_ID) or "").strip() == slug for p in storage.async_items()
    ):
        # Stored, but with no entity: what deleting a member left behind
        # before app#49 was fixed, until Home Assistant restarts. It holds
        # the id this person needs, so Home Assistant would name the new one
        # person.<slug>_2; remove it first.
        try:
            await storage.async_delete_item(slug)
        except Exception as e:
            return False, f"stale_person_not_removed({e})"

    # Canonical HA flow:
    # 1) create auth user (done earlier), 2) create person with username slug as name/id seed.
    # Using slot username (guestN) ensures person id becomes guestN => person.guestN.
    try:
        await async_create_person(
            hass,
            slot_username or base_name,
            user_id=(user_id or None),
            device_trackers=[],
        )
    except Exception:
        pass

    # Final check + friendly name sync.
    if hass.states.get(person_entity_id) is None:
        return False, f"person_entity_not_created({person_entity_id})"
    # Keep display name in entity registry in sync (non-fatal).
    await _set_person_name(hass, person_entity_id, display_name)
    return True, None


async def _delete_guest_person_entity(hass, person_entity_id: str) -> tuple[bool, str | None]:
    """Delete a deleted member's person from Home Assistant.

    The person lives in person storage, the list Settings → People shows;
    deleting it there makes Home Assistant remove the ``person.*`` entity and
    its registry entry too. Removing only the registry entry hides the entity
    until the next restart while the person stays on the People page, so it
    never counts as deleted (app#49). A person stored but without an entity
    (left that way by the old code) is deleted as well.
    """
    pid = str(person_entity_id or "").strip().lower()
    if not pid.startswith("person."):
        return False, "invalid_person_entity_id"
    storage = _person_storage_collection(hass)
    if storage is None:
        return False, "person_storage_unavailable"

    item_id = _resolve_person_storage_item_id(hass, pid)
    stored_ids = {str(p.get(CONF_ID) or "").strip() for p in storage.async_items()}
    if item_id and item_id in stored_ids:
        try:
            await storage.async_delete_item(item_id)
        except Exception as e:
            return False, str(e)
    elif hass.states.get(pid) is not None:
        # Defined in configuration.yaml, which only the household can change.
        return False, f"person_not_in_storage({pid})"

    registry = er.async_get(hass)
    if registry.async_get(pid) is not None:
        registry.async_remove(pid)
    if hass.states.get(pid) is not None:
        return False, f"person_entity_not_deleted({pid})"
    return True, None


async def _get_ha_user_for_guest_slot(hass, slot_person_entity_id: str, slot_username: str):
    """``member_access._ha_user_for_slot``, raising when there is no user."""
    user = await fmember._ha_user_for_slot(hass, slot_person_entity_id, slot_username)
    if user is not None:
        return user
    raise ValueError(
        f"There is no Home Assistant user for {slot_person_entity_id} ({slot_username})."
    )


async def _ensure_guest_user_exists(
    hass,
    slot_username: str,
    display_name: str,
    local_only_default: bool = True,
    allow_existing: bool = True,
):
    _LOGGER.debug(
        "Guest auth: ensure guest user start username=%s display_name=%s local_only_default=%s",
        slot_username,
        display_name,
        bool(local_only_default),
    )
    try:
        existing = await _get_ha_user_for_username(hass, slot_username)
        if bool(getattr(existing, "is_owner", False)) or bool(getattr(existing, "is_admin", False)):
            return (
                None,
                f"The username {slot_username} belongs to an owner or "
                "administrator and cannot be used for a guest.",
                False,
            )
        if not allow_existing:
            return None, f"The username {slot_username} is already in use.", False
        _LOGGER.debug(
            "Guest auth: guest user already exists for username=%s (%s)",
            slot_username,
            _describe_user_for_log(existing),
        )
        return existing, None, False
    except Exception:
        _LOGGER.debug(
            "Guest auth: no existing HA user resolved for username=%s, creating/linking",
            slot_username,
        )

    provider = await _get_local_provider(hass)
    if not provider:
        _LOGGER.error(
            "Finest: could not create guest %s, because Home Assistant's "
            "username and password sign-in is not available",
            slot_username,
        )
        return None, "Home Assistant's username and password sign-in is not available.", False

    temp_password = _guest_invite_password()
    credentials, cred_err = await _ensure_local_credentials_for_username(
        provider, slot_username, temp_password
    )
    if credentials is None:
        _LOGGER.error(
            "Finest: could not set up a password sign-in for guest %s "
            "(details: %s)",
            slot_username,
            cred_err,
        )
        return None, cred_err or f"Could not create credentials for {slot_username}", False

    # A user with this login was returned above, so the credential is new: the
    # user is created here and the credential linked to it.
    display_or_slot = str(display_name or slot_username).strip() or slot_username
    user_obj = None
    try:
        user_obj = await hass.auth.async_create_user(
            display_or_slot,
            group_ids=["system-users"],
            local_only=bool(local_only_default),
        )
        await hass.auth.async_link_user(user_obj, credentials)
    except Exception as err:  # noqa: BLE001 - answered as this helper's error
        _LOGGER.error(
            "Finest: could not create or link a Home Assistant user for guest %s "
            "(details: %s)",
            slot_username,
            err,
        )
        await _cleanup_failed_guest_creation(hass, provider, slot_username, user_obj)
        return None, f"Could not create or link a Home Assistant user for {slot_username}.", False
    created_now = True
    _LOGGER.debug(
        "Guest auth: created username=%s (%s)",
        slot_username,
        _describe_user_for_log(user_obj),
    )
    # Ensure credentials have a valid password for login.
    ok_pwd, pwd_err = await _change_local_provider_password(provider, slot_username, temp_password)
    if not ok_pwd:
        _LOGGER.error(
            "Finest: could not set the first password for guest %s (details: %s)",
            slot_username,
            pwd_err,
        )
        if created_now:
            await _cleanup_failed_guest_creation(hass, provider, slot_username, user_obj)
        return None, f"Could not set the password for {slot_username}: {pwd_err or 'unknown error'}", False
    # It starts as a regular user (created in system-users above); once the
    # invite is saved, _sync_member_ha_group moves a limited member to their own
    # Finest group (member_access).

    ok_local, local_err = await _set_user_local_access_only(
        hass, user_obj, bool(local_only_default)
    )
    if not ok_local:
        _LOGGER.error(
            "Finest: could not set home-network-only sign-in to %s for guest %s "
            "(details: %s)",
            bool(local_only_default),
            slot_username,
            local_err,
        )
        if created_now:
            await _cleanup_failed_guest_creation(hass, provider, slot_username, user_obj)
        return (
            None,
            f"Could not apply local access policy for {slot_username}: {local_err or 'unknown_error'}",
            False,
        )
    # Ensure login is enabled for fresh/recreated guest.
    await _set_user_enabled(hass, user_obj, True)
    user_by_id = user_obj
    try:
        uid = str(getattr(user_obj, "id", "") or "").strip()
        if uid:
            fetched = await hass.auth.async_get_user(uid)
            if fetched is not None:
                user_by_id = fetched
    except Exception:
        user_by_id = user_obj

    if bool(getattr(user_by_id, "is_owner", False)) or bool(getattr(user_by_id, "is_admin", False)):
        if created_now:
            await _cleanup_failed_guest_creation(hass, provider, slot_username, user_by_id)
        return (
            None,
            f"Guest user creation unsafe for {slot_username}: created user is privileged",
            False,
        )

    try:
        resolved = await _get_ha_user_for_username(hass, slot_username)
        rid = str(getattr(resolved, "id", "") or "").strip()
        uid = str(getattr(user_by_id, "id", "") or "").strip()
        if rid and uid and rid != uid:
            if created_now:
                await _cleanup_failed_guest_creation(hass, provider, slot_username, user_by_id)
            return None, f"The username {slot_username} is already in use.", False
    except Exception:
        # Some HA variants may not resolve by username immediately; continue with created user.
        pass

    _LOGGER.debug(
        "Guest auth: ensure guest user complete username=%s resolved=(%s)",
        slot_username,
        _describe_user_for_log(user_by_id),
    )
    return user_by_id, None, created_now


def _guest_invite_password(length: int = 14) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _register_invalidation_wait(hass, inv_id: str, target_username: str) -> asyncio.Event:
    waits = hass.data.setdefault(DOMAIN, {}).setdefault("invalidation_waits", {})
    ev = asyncio.Event()
    waits[inv_id] = {"username": _norm_username(target_username), "event": ev}
    return ev


#: How long a change that ends someone's sign-in waits for their phone to say it
#: has signed out before it goes ahead anyway. The owner's app is waiting on the
#: reply, so this stays short; the ack is a courtesy, never a security gate.
SIGN_OUT_ACK_TIMEOUT_S = 6.0


async def _wait_for_invalidation_ack(
    hass, inv_id: str, timeout_sec: float = SIGN_OUT_ACK_TIMEOUT_S
) -> None:
    waits = hass.data.get(DOMAIN, {}).get("invalidation_waits") or {}
    rec = waits.get(inv_id)
    if not rec:
        return
    ev = rec["event"]
    try:
        await asyncio.wait_for(ev.wait(), timeout=timeout_sec)
    except asyncio.TimeoutError:
        _LOGGER.warning(
            "Finest: the phone did not confirm the sign-out within %s seconds, so "
            "access is removed anyway",
            timeout_sec,
        )
        _LOGGER.debug("Finest App: invalidation %s not acked", inv_id)
    finally:
        waits.pop(inv_id, None)


async def _finalize_passkey_reset_kick(
    hass,
    *,
    person_id: str,
    auth_username: str,
    user,
    local_access_only: bool,
) -> None:
    """End Finest's sessions after a passkey reset ("Sign out of every phone").

    Only Finest's own refresh tokens go (``FINEST_CLIENT_IDS``); the person's
    browser sessions, Home Assistant app and long-lived tokens stay. The
    login is not switched off and on, and "Only at home" is not written: an
    administrator's own setting of either stays as it is.
    """
    del local_access_only  # kept in the signature for callers; never re-applied
    try:
        inv_id = secrets.token_hex(16)
        should_require_ack = bool(_active_device_ids_for_username(hass, auth_username))
        if should_require_ack:
            _register_invalidation_wait(hass, inv_id, auth_username)
        await _notify_invite_permissions_state_change(
            hass,
            person_id,
            auth_username,
            force_logout=True,
            invalidation_id=inv_id,
            ack_required=should_require_ack,
        )
        if should_require_ack:
            # Wait only when the user appears active; logged-out users will not ack.
            await _wait_for_invalidation_ack(hass, inv_id)
        await _revoke_user_refresh_tokens(hass, user, finest_only=True)
    except Exception:
        _LOGGER.exception(
            "Finest: could not sign %s out of their other sessions after the "
            "passkey reset",
            auth_username,
        )


USER_SESSION_SIGNALS = fcfg.USER_SESSION_SIGNALS
ACTIVE_DEVICE_WINDOW_SECONDS = 30 * 24 * 60 * 60


def _active_device_ids_for_username(hass, username: str, now_ts: float | None = None) -> list[str]:
    un = _norm_username(username)
    if not un:
        return []
    now_ts = time.time() if now_ts is None else float(now_ts)
    cutoff = now_ts - ACTIVE_DEVICE_WINDOW_SECONDS
    tokens = hass.data.get(DOMAIN, {}).get("push_tokens", {}) or {}
    if not isinstance(tokens, dict):
        return []
    out: list[str] = []
    seen: set[str] = set()
    # Same physical device can get a new Finest/mobile_app device_id after clear/reinstall.
    # Collapse duplicates by platform+device_name and keep only the freshest one.
    by_fingerprint: dict[str, tuple[float, str]] = {}
    for row in tokens.values():
        if not isinstance(row, dict):
            continue
        if _norm_username(row.get("username", "")) != un:
            continue
        if row.get("logged_out"):
            continue
        did = str(row.get("device_id", "") or "").strip()
        if not did or did in seen:
            continue
        last_seen = row.get("last_seen_at", row.get("registered_at"))
        try:
            last_seen_ts = float(last_seen)
        except Exception:
            continue
        if last_seen_ts < cutoff:
            continue
        plat = str(row.get("platform", "") or "").strip().lower()
        name = str(row.get("device_name", "") or "").strip().lower()
        fp = f"{plat}|{name}" if (plat or name) else ""
        if fp:
            prev = by_fingerprint.get(fp)
            if prev is None or last_seen_ts > prev[0]:
                by_fingerprint[fp] = (last_seen_ts, did)
            continue
        seen.add(did)
        out.append(did)
    if by_fingerprint:
        deduped = sorted(by_fingerprint.values(), key=lambda item: item[0], reverse=True)
        for _, did in deduped:
            if did in seen:
                continue
            seen.add(did)
            out.append(did)
    return out


async def _notify_and_await_sign_out(
    hass, person_id: str, username: str, **notify
) -> None:
    """Tell the person's phones about a change that ends their sign-in, then
    give a phone that may be listening a moment to confirm before it does.

    The wait is only asked of a phone seen lately (a registered, signed-in
    device): a person who never signed in, or whose phone is gone, has nothing
    to answer, and waiting for them only made the owner's app give up first
    and report a failure for a change that went through.
    """
    inv_id = secrets.token_hex(16)
    expect_ack = bool(_active_device_ids_for_username(hass, username))
    if expect_ack:
        _register_invalidation_wait(hass, inv_id, username)
    await _notify_invite_permissions_state_change(
        hass,
        person_id,
        username,
        invalidation_id=inv_id,
        ack_required=expect_ack,
        **notify,
    )
    if expect_ack:
        await _wait_for_invalidation_ack(hass, inv_id)


async def _append_user_session_mailbox(
    hass,
    *,
    slot_person_entity_id: str,
    username: str,
    force_logout: bool = False,
    invite_consumed: bool = False,
    account_on_hold: bool | None = None,
    invitation_recreated: bool = False,
    access_restored: bool = False,
    owner_roles_changed: bool = False,
    invalidation_id: str | None = None,
    ack_required: bool = False,
    hold_reason: str = "",
    target_device_ids: list[str] | None = None,
) -> None:
    """Persist latest invite-permission event per username for pull on connect."""
    un = _norm_username(username)
    if not un:
        return
    entry = {
        "person_entity_id": slot_person_entity_id,
        "username": username,
        "version": int(time.time() * 1000),
        "force_logout": bool(force_logout),
        "invite_consumed": bool(invite_consumed),
        "invitation_recreated": bool(invitation_recreated),
        "issued_at": time.time(),
    }
    if force_logout:
        entry["access_invalidated"] = True
    if invalidation_id:
        entry["invalidation_id"] = str(invalidation_id)
        entry["ack_required"] = bool(ack_required)
    if account_on_hold is not None:
        entry["account_on_hold"] = bool(account_on_hold)
    if access_restored:
        entry["access_restored"] = True
    if owner_roles_changed:
        entry["owner_roles_changed"] = True
    if hold_reason:
        entry["hold_reason"] = str(hold_reason)
    targets = [
        str(d or "").strip()
        for d in (target_device_ids or [])
        if str(d or "").strip()
    ]
    if targets:
        entry["target_device_ids"] = targets
    data = await _load_config_store(hass)
    if _get_user_entry(data, un) is None:
        # Nobody here has this name: no letterbox for it (SEC-77).
        return
    box = data.get(USER_SESSION_SIGNALS) or {}
    if not isinstance(box, dict):
        box = {}
    if targets:
        active_device_ids = targets
    else:
        active_device_ids = _active_device_ids_for_username(
            hass, un, now_ts=entry["issued_at"]
        )
    entry["required_active_device_ids"] = active_device_ids
    entry["acked_device_ids"] = []
    box[un] = entry
    data[USER_SESSION_SIGNALS] = box
    await _persist_config_store(hass, data)


async def _read_user_session_mailbox(hass, username_norm: str) -> list[dict]:
    data = await _load_config_store(hass)
    box = data.get(USER_SESSION_SIGNALS) or {}
    if not isinstance(box, dict):
        return []
    entry = box.get(username_norm)
    if not isinstance(entry, dict) or not entry:
        return []
    return [entry]


async def _ack_user_session_signal_device(hass, username: str, device_id: str) -> None:
    un = _norm_username(username)
    did = str(device_id or "").strip()
    if not un or not did:
        return
    tokens = hass.data.get(DOMAIN, {}).get("push_tokens", {}) or {}
    if isinstance(tokens, dict):
        key = f"{un}_{did}"
        row = tokens.get(key)
        if isinstance(row, dict):
            row["last_seen_at"] = time.time()
            tokens[key] = row
            hass.data[DOMAIN]["push_tokens"] = tokens
            store_tokens = hass.data[DOMAIN].get("push_token_store")
            if store_tokens is not None:
                try:
                    await store_tokens.async_save(tokens)
                except Exception:
                    pass
    data = await _load_config_store(hass)
    box = data.get(USER_SESSION_SIGNALS) or {}
    if not isinstance(box, dict):
        return
    entry = box.get(un)
    if not isinstance(entry, dict):
        return
    acked = entry.get("acked_device_ids")
    if not isinstance(acked, list):
        acked = []
    if did not in acked:
        acked.append(did)
    required = entry.get("required_active_device_ids")
    if not isinstance(required, list):
        required = []
    entry["acked_device_ids"] = acked
    if required:
        if all(str(req or "").strip() in acked for req in required):
            box.pop(un, None)
        else:
            box[un] = entry
    else:
        # No active devices were known at emit time; first ack clears it.
        box.pop(un, None)
    data[USER_SESSION_SIGNALS] = box
    await _persist_config_store(hass, data)


async def _ws_session_claims_username(hass, session_user, username: str) -> bool:
    """True when ``username`` is one the session has actually authenticated as.

    ``username`` is the *claim under test*, so it must be compared against the
    session's proven identity rather than folded into it -- doing the latter made
    this return True for any non-empty string.
    """
    if session_user is None:
        return False
    req = _norm_username(username)
    if not req:
        return False
    return req in await _session_own_names(hass, session_user)


def _emit_invite_permissions_event(
    hass,
    slot_person_entity_id: str,
    username: str,
    force_logout: bool = False,
    invite_consumed: bool = False,
    account_on_hold: bool | None = None,
    invitation_recreated: bool = False,
    access_restored: bool = False,
    owner_roles_changed: bool = False,
    invalidation_id: str | None = None,
    ack_required: bool = False,
    hold_reason: str = "",
    target_device_ids: list[str] | None = None,
):
    payload = {
        "person_entity_id": slot_person_entity_id,
        "username": username,
        "version": int(time.time() * 1000),
        "force_logout": bool(force_logout),
        "invite_consumed": bool(invite_consumed),
        "invitation_recreated": bool(invitation_recreated),
    }
    if force_logout:
        payload["access_invalidated"] = True
    if invalidation_id:
        payload["invalidation_id"] = str(invalidation_id)
        payload["ack_required"] = bool(ack_required)
    if account_on_hold is not None:
        payload["account_on_hold"] = bool(account_on_hold)
    if access_restored:
        payload["access_restored"] = True
    if owner_roles_changed:
        payload["owner_roles_changed"] = True
    if hold_reason:
        payload["hold_reason"] = str(hold_reason)
    targets = [
        str(d or "").strip()
        for d in (target_device_ids or [])
        if str(d or "").strip()
    ]
    if targets:
        payload["target_device_ids"] = targets
    hass.bus.async_fire(
        "finest_app_invite_permissions_updated",
        payload,
    )


async def _notify_invite_permissions_state_change(
    hass,
    slot_person_entity_id: str,
    username: str,
    *,
    force_logout: bool = False,
    invite_consumed: bool = False,
    account_on_hold: bool | None = None,
    invitation_recreated: bool = False,
    access_restored: bool = False,
    owner_roles_changed: bool = False,
    invalidation_id: str | None = None,
    ack_required: bool = False,
    hold_reason: str = "",
    target_device_ids: list[str] | None = None,
):
    """Emit realtime invite-permissions event and optionally fan out via push channel.

    Security remains server-first: this notifier never gates revoke/renew logic.
    """
    _emit_invite_permissions_event(
        hass,
        slot_person_entity_id,
        username,
        force_logout=force_logout,
        invite_consumed=invite_consumed,
        account_on_hold=account_on_hold,
        invitation_recreated=invitation_recreated,
        access_restored=access_restored,
        owner_roles_changed=owner_roles_changed,
        invalidation_id=invalidation_id,
        ack_required=ack_required,
        hold_reason=hold_reason,
        target_device_ids=target_device_ids,
    )
    targets = [
        str(d or "").strip()
        for d in (target_device_ids or [])
        if str(d or "").strip()
    ]
    push_notifier = hass.data.get(DOMAIN, {}).get("push_notifier")
    if callable(push_notifier):
        try:
            payload = {
                "person_entity_id": slot_person_entity_id,
                "username": username,
                "force_logout": bool(force_logout),
                "access_invalidated": bool(force_logout),
                "invite_consumed": bool(invite_consumed),
                "account_on_hold": account_on_hold,
                "invitation_recreated": bool(invitation_recreated),
                "access_restored": bool(access_restored),
                "owner_roles_changed": bool(owner_roles_changed),
                "invalidation_id": invalidation_id,
                "ack_required": bool(ack_required),
                "hold_reason": str(hold_reason or ""),
            }
            if targets:
                payload["target_device_ids"] = targets
            # Awaited, not spawned: callers end the person's sessions right
            # after this, and the relay sends nothing to a phone whose session
            # is gone, so the push has to be out first.
            await push_notifier(payload)
        except Exception:
            # Best-effort push: never break revoke/renew/invite flows.
            pass
    try:
        await _append_user_session_mailbox(
            hass,
            slot_person_entity_id=slot_person_entity_id,
            username=username,
            force_logout=force_logout,
            invite_consumed=invite_consumed,
            account_on_hold=account_on_hold,
            invitation_recreated=invitation_recreated,
            access_restored=access_restored,
            owner_roles_changed=owner_roles_changed,
            invalidation_id=invalidation_id,
            ack_required=ack_required,
            hold_reason=hold_reason,
            target_device_ids=targets or None,
        )
    except Exception:
        pass


async def _revoke_user_refresh_tokens(
    hass, user, *, finest_only: bool = False
) -> tuple[bool, str | None]:
    """End a Home Assistant user's sessions.

    ``finest_only`` ends only Finest's own (refresh tokens of
    ``FINEST_CLIENT_IDS``: the app's passkey and Home Assistant-login
    sessions) -- "Sign out of every phone". Without it every session goes,
    browser, Home Assistant app and long-lived tokens included: only for
    actions that also turn the login off (End access, Delete, a guest's
    expiry), whose confirmations say so.
    """
    try:
        refresh_tokens = getattr(user, "refresh_tokens", {}) or {}
        if hasattr(refresh_tokens, "values"):
            token_values = list(refresh_tokens.values())
        elif isinstance(refresh_tokens, (list, tuple, set)):
            token_values = list(refresh_tokens)
        else:
            token_values = []
        if finest_only:
            token_values = [
                rt
                for rt in token_values
                if str(getattr(rt, "client_id", "") or "") in FINEST_CLIENT_IDS
            ]
        for rt in token_values:
            rt_id = getattr(rt, "id", None)
            try:
                await hass.auth.async_remove_refresh_token(rt)
            except Exception:
                if not rt_id:
                    continue
                try:
                    await hass.auth.async_remove_refresh_token(rt_id)
                except Exception:
                    # Best effort: continue revoking remaining tokens.
                    pass
        return True, None
    except Exception as e:
        return False, str(e)


async def _event_audience_for_session(hass, connection, msg):
    """Who this subscriber may hear about (WS-INIT-A-6): None means everyone.

    Owners, co-owners and Home Assistant administrators hear every member's
    events; anyone else only their own (and events that name nobody). The two
    subscriptions used to forward every member's login name, hold and revoke
    state, and install ids to every subscriber.
    """
    ws_user = getattr(connection, "user", None)
    if ws_user is None:
        return set()
    if bool(getattr(ws_user, "is_admin", False)):
        return None
    _, owner_code, _err = await _authorize_owner_or_error(hass, connection, msg, "")
    if not owner_code:
        return None
    mine = await _session_own_names(hass, ws_user)
    try:
        key = _find_slot_storage_key_for_session(
            hass, await _load_config_store(hass), ws_user
        )
    except Exception:  # noqa: BLE001
        key = ""
    if key:
        mine.add(_norm_username(key))
    mine.discard("")
    return mine


def _event_is_for(audience, name) -> bool:
    if audience is None:
        return True
    who = _norm_username(str(name or ""))
    return not who or who == "__global__" or who in audience


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/subscribe_invite_permissions",
    }
)
@websocket_api.async_response
async def ws_subscribe_invite_permissions(hass, connection, msg):
    audience = await _event_audience_for_session(hass, connection, msg)

    @websocket_api.callback
    def _forward(event):
        if not _event_is_for(audience, (event.data or {}).get("username")):
            return
        payload = dict(event.data or {})
        payload["event_type"] = "finest_app_invite_permissions_updated"
        connection.send_message(websocket_api.event_message(msg["id"], payload))

    connection.subscriptions[msg["id"]] = hass.bus.async_listen(
        "finest_app_invite_permissions_updated",
        _forward,
    )
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/subscribe_dashboard_config",
    }
)
@websocket_api.async_response
async def ws_subscribe_dashboard_config(hass, connection, msg):
    """Same bus event as save_config fires, without generic subscribe_events (restricted for some users)."""
    audience = await _event_audience_for_session(hass, connection, msg)

    @websocket_api.callback
    def _forward(event):
        if not _event_is_for(audience, (event.data or {}).get("storage_key")):
            return
        connection.send_message(
            websocket_api.event_message(
                msg["id"],
                {
                    "event_type": getattr(
                        event, "event_type", "finest_app_dashboard_config_updated"
                    ),
                    "data": dict(event.data or {}),
                },
            )
        )

    connection.subscriptions[msg["id"]] = hass.bus.async_listen(
        "finest_app_dashboard_config_updated",
        _forward,
    )
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/get_home_label",
    }
)
@websocket_api.async_response
async def ws_get_home_label(hass, connection, msg):
    data = await _load_config_store(hass)
    options = _first_finest_options(hass)
    global_home_label = options.get(CONF_HOME_LABEL, "")
    if not isinstance(global_home_label, str):
        global_home_label = ""
    global_home_label = global_home_label.strip()

    user_home_label = ""
    ws_user = getattr(connection, "user", None)
    if ws_user is not None:
        storage_key = _resolve_storage_key_from_candidates(
            data,
            await _session_own_names(hass, ws_user),
        )
        if storage_key and isinstance(data.get(storage_key), dict):
            entry = data.get(storage_key) or {}
            cfg = entry.get("config")
            if isinstance(cfg, dict):
                v = cfg.get("home_label")
                if isinstance(v, str):
                    user_home_label = v.strip()

    home_label = user_home_label or global_home_label

    connection.send_result(
        msg["id"],
        {
            "home_label": home_label,
            "has_home_label": bool(home_label),
            "is_user_override": bool(user_home_label),
        },
    )


async def _sync_ha_core_location_name(hass, home_label: str) -> bool:
    """Mirror Finest home label into HA ``location_name`` (mDNS / discovery title).

    Best-effort: label persist must not fail if core config rejects the write.
    """
    label = str(home_label or "").strip()
    if not label:
        return False
    current = str(getattr(hass.config, "location_name", "") or "").strip()
    if current == label:
        return True
    try:
        await hass.config.async_update(location_name=label)
        await fhachanges.async_record_change(
            hass, fhachanges.CHANGE_LOCATION_NAME, {"from": current, "to": label}
        )
        fhachanges.log_entry(
            hass,
            f"Finest renamed Home Assistant from “{current}” to “{label}”, the home's name in Finest",
        )
        return True
    except Exception:  # noqa: BLE001
        _LOGGER.exception(
            "Finest: could not rename the Home Assistant location to %r", label
        )
        return False


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/set_home_label",
        vol.Required("username"): str,
        vol.Required("home_label"): str,
    }
)
@websocket_api.async_response
async def ws_set_home_label(hass, connection, msg):
    username = msg["username"]
    home_label = str(msg["home_label"]).strip()

    if not home_label:
        connection.send_error(msg["id"], "invalid_label", "Enter a name for the home.")
        return

    if len(home_label) > 64:
        connection.send_error(msg["id"], "invalid_label", "The home name can be at most 64 characters.")
        return

    user, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return

    data = await _load_config_store(hass)
    storage_key = _resolve_storage_key_from_candidates(
        data,
        _user_login_candidates(user, username),
        preferred=username,
    )
    if not storage_key:
        connection.send_error(msg["id"], "invalid_user", "Could not find your Finest account details.")
        return

    entry = data.get(storage_key)
    if not isinstance(entry, dict):
        connection.send_error(
            msg["id"],
            "no_user_config",
            "Your Finest profile is not set up yet. Open the Finest app home screen once, then try again.",
        )
        return
    cfg = entry.get("config")
    if not isinstance(cfg, dict):
        cfg = copy.deepcopy(fds.BASE_CONFIG)
    cfg["home_label"] = home_label
    entry["config"] = cfg
    entry.setdefault("dashboard_layout", fsg.default_layout_root())
    entry["updated_at"] = time.time()
    data[storage_key] = entry

    actor_person = await _resolve_person_entity_for_session_user(hass, user)
    configured_owner_ids = _main_owner_person_ids(data, hass=hass)
    is_configured_owner = bool(
        actor_person and _person_id_in_co_owner_list(actor_person, configured_owner_ids)
    )
    updated_global_default = bool(is_configured_owner)
    if updated_global_default:
        _update_options_fields(hass, {CONF_HOME_LABEL: home_label})

    await _persist_config_store(hass, data)
    ha_location_synced = False
    if updated_global_default:
        ha_location_synced = await _sync_ha_core_location_name(hass, home_label)
    connection.send_result(
        msg["id"],
        {
            "status": "success",
            "home_label": home_label,
            "updated_global_default": updated_global_default,
            "ha_location_name_synced": ha_location_synced,
            "storage_key": storage_key,
        },
    )


def _dashboard_template_last_updated(global_entry: dict) -> float:
    if not isinstance(global_entry, dict):
        return 0.0
    raw = global_entry.get(CONF_DASHBOARD_TEMPLATE_UPDATED_AT)
    if isinstance(raw, (int, float)) and float(raw) > 0:
        return float(raw)
    return 0.0


def _dashboard_template_sources_from_registry(hass, global_entry: dict) -> dict:
    from homeassistant.helpers import area_registry as ar
    from homeassistant.helpers import device_registry as dr

    entity_reg = er.async_get(hass)
    area_reg = ar.async_get(hass)
    device_reg = dr.async_get(hass)

    related = _merged_related_entities_allowlist(global_entry, hass)
    helpers = _normalize_helper_entity_ids(global_entry.get(CONF_HELPERS_VISIBLE_ALLOWLIST))
    selected_related = set(eid.casefold() for eid in related)
    approved_device_ids = set(
        _normalize_related_device_ids(global_entry.get(CONF_RELATED_ENABLED_DEVICE_IDS))
    )
    primary_by_device_id = _resolved_related_primary_entity_map(
        hass, global_entry
    )
    manual_entity_rows: list[dict] = []
    device_entity_rows: list[dict] = []
    device_ids: set[str] = set()
    area_ids: set[str] = set()
    for eid, ent in entity_reg.entities.items():
        row_id = str(eid or "").strip().lower()
        if not row_id:
            continue
        if getattr(ent, "disabled_by", None) is not None:
            continue
        if selected_related and row_id.casefold() not in selected_related:
            continue
        did = str(ent.device_id or "").strip()
        aid = str(ent.area_id or "").strip()
        if not aid and did:
            dev = device_reg.async_get(did)
            if dev and dev.area_id:
                aid = str(dev.area_id).strip()
        if aid:
            area_ids.add(aid)
        row = {
            "entity_id": row_id,
            "device_id": did,
            "area_id": aid,
            "domain": row_id.split(".", 1)[0] if "." in row_id else "",
            "original_name": str(ent.original_name or ""),
            "name": str(ent.name or ""),
            "icon": str(ent.icon or ""),
            "device_class": str(ent.device_class or "") if ent.device_class else "",
        }
        if did and did in approved_device_ids:
            device_ids.add(did)
            device_entity_rows.append(row)
            continue
        # Allowlisted entities without an approved device (e.g. Manual Alarm)
        # stay available as manual template sources / security cards.
        if selected_related and row_id.casefold() in selected_related:
            manual_entity_rows.append(row)

    device_rows: list[dict] = []
    for did in sorted(device_ids):
        dev = device_reg.async_get(did)
        if dev is None:
            continue
        device_rows.append(
            {
                "id": did,
                "name": str(dev.name or ""),
                "name_by_user": str(dev.name_by_user or ""),
                "area_id": str(dev.area_id or ""),
                "manufacturer": str(dev.manufacturer or ""),
                "model": str(dev.model or ""),
                "primary_entity_id": primary_by_device_id.get(did, ""),
            }
        )
        if dev.area_id:
            area_ids.add(str(dev.area_id))

    area_rows: list[dict] = []
    for aid in sorted(area_ids):
        area = area_reg.areas.get(aid)
        if area is None:
            continue
        area_rows.append(
            {
                "id": aid,
                "name": str(area.name or ""),
                "icon": str(area.icon or ""),
            }
        )

    return {
        "entity_rows": device_entity_rows,
        "device_entity_rows": device_entity_rows,
        "manual_entity_rows": manual_entity_rows,
        "device_rows": device_rows,
        "area_rows": area_rows,
        "approved_device_ids": sorted(approved_device_ids),
        "related_primary_entity_by_device_id": primary_by_device_id,
        "related_entities_allowlist": related,
        "helpers_visible_allowlist": helpers,
    }


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/get_dashboard_template",
        vol.Optional("username"): str,
    }
)
@websocket_api.async_response
async def ws_get_dashboard_template(hass, connection, msg):
    """Any signed-in user may read the household template (scoped users get a filtered copy).

    Who is asking comes from the session alone. The panel sends Home Assistant's display
    name, which is not a login name, so ``username`` is only a hint for picking the
    session's own row, and only when the session's credentials prove it.
    """
    ws_user = getattr(connection, "user", None)
    if ws_user is None:
        connection.send_error(msg["id"], "user_not_found", "You are not signed in.")
        return
    data = await _load_config_store(hass)
    global_entry = _get_global_entry(data)
    template = _household_dashboard_template_from_global(global_entry)
    has_template = dts.household_template_has_layout(template)

    cands = await _session_own_names(hass, ws_user)
    claimed = _norm_username(msg.get("username") or "")
    preferred = claimed if claimed and any(_norm_username(c) == claimed for c in cands) else ""
    resolved_key, _ = await _resolve_session_slot_person(hass, data, ws_user)
    storage_key = _resolve_storage_key_from_candidates(data, cands, preferred=preferred)
    if resolved_key:
        storage_key = resolved_key
    entry = data.get(storage_key) if storage_key else None
    if not isinstance(entry, dict):
        entry = None
    privileged = bool(
        storage_key
        and _username_is_configured_owner_or_co_owner(data, hass, storage_key)
    )
    filtered = _filter_household_template_for_user_entry(
        template,
        entry,
        unrestricted=privileged,
        hass=hass,
    )

    connection.send_result(
        msg["id"],
        {
            "template": filtered,
            "has_template": has_template,
            "updated_at": _dashboard_template_last_updated(global_entry),
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/save_dashboard_template",
        vol.Required("username"): str,
        vol.Required("template"): dict,
    }
)
@websocket_api.async_response
async def ws_save_dashboard_template(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_qr_manager(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return
    data = await _load_config_store(hass)
    global_entry = _set_household_dashboard_template_on_global(data, msg.get("template"))
    await _persist_config_store(hass, data)
    hass.bus.async_fire(
        "finest_app_dashboard_config_updated",
        {"storage_key": "__global__"},
    )
    template = _household_dashboard_template_from_global(global_entry)
    connection.send_result(
        msg["id"],
        {
            "status": "success",
            "template": template,
            "has_template": dts.household_template_has_layout(template),
            "updated_at": _dashboard_template_last_updated(global_entry),
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/clear_dashboard_template",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_clear_dashboard_template(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_qr_manager(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return
    data = await _load_config_store(hass)
    global_entry = _set_household_dashboard_template_on_global(data, None)
    await _persist_config_store(hass, data)
    hass.bus.async_fire(
        "finest_app_dashboard_config_updated",
        {"storage_key": "__global__"},
    )
    connection.send_result(
        msg["id"],
        {
            "status": "success",
            "template": {},
            "has_template": False,
            "updated_at": _dashboard_template_last_updated(global_entry),
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/list_dashboard_template_sources",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_list_dashboard_template_sources(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_qr_manager(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return
    data = await _load_config_store(hass)
    global_entry = _get_global_entry(data)
    connection.send_result(
        msg["id"],
        _dashboard_template_sources_from_registry(hass, global_entry),
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/apply_household_dashboard_template",
        vol.Required("username"): str,
        vol.Required("device_id"): str,
        vol.Optional("replace_existing"): bool,
    }
)
@websocket_api.async_response
async def ws_apply_household_dashboard_template(hass, connection, msg):
    username = msg["username"]
    ws_user, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    cands = await _session_own_names(hass, ws_user)

    data = await _load_config_store(hass)
    resolved_key, _ = await _resolve_session_slot_person(hass, data, ws_user)
    storage_key = _resolve_storage_key_from_candidates(data, cands, preferred=username)
    if resolved_key:
        storage_key = resolved_key
    if not storage_key:
        connection.send_error(
            msg["id"], "invalid_user", "Could not find your Finest account details."
        )
        return
    privileged = _username_is_configured_owner_or_co_owner(data, hass, storage_key)
    entry = data.get(storage_key)
    if privileged:
        if not isinstance(entry, dict):
            entry = _new_finest_user_storage_row(privileged=True)
            data[storage_key] = entry
    elif not _is_provisioned_invite_row(
        storage_key, entry if isinstance(entry, dict) else None
    ):
        connection.send_error(msg["id"], *_no_invite_error(hass, data))
        return

    global_entry = _get_global_entry(data)
    template = _household_dashboard_template_from_global(global_entry)
    if not dts.household_template_has_layout(template):
        connection.send_error(
            msg["id"],
            "template_not_configured",
            "No household dashboard template is configured.",
        )
        return

    template = _filter_household_template_for_user_entry(
        template,
        entry,
        unrestricted=privileged,
        hass=hass,
    )

    dev_id = str(msg.get("device_id", "") or "").strip()
    if not dev_id:
        connection.send_error(msg["id"], "invalid_device_id", "The device is missing.")
        return
    replace_existing = bool(msg.get("replace_existing"))

    limit_error = _dashboard_slot_write_error(entry, dev_id)
    if limit_error:
        connection.send_error(msg["id"], "too_large", limit_error)
        return

    merged = _load_merged_config(entry)
    _ensure_dashboard_sync_group_on_device_slot(merged, dev_id)
    applied = _apply_household_template_to_device_slot(
        merged,
        device_id=dev_id,
        template_payload=template,
        replace_existing=replace_existing,
    )
    if not applied and not replace_existing:
        connection.send_error(
            msg["id"],
            "layout_not_empty",
            "The current dashboard is not empty. Choose to replace it to continue.",
        )
        return
    _normalize_config_tab_entities(merged)
    _store_merged_config(entry, merged)
    data[storage_key] = entry
    await _persist_config_store(hass, data)
    hass.bus.async_fire(
        "finest_app_dashboard_config_updated",
        {"storage_key": storage_key},
    )
    connection.send_result(
        msg["id"],
        {"status": "success", "applied": applied, "config": merged},
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/upsert_automation_config",
        vol.Required("username"): str,
        vol.Required("config"): dict,
        vol.Optional("automation_id"): str,
        # automation_save_places_entity: file the automation under this
        # category once it registers, so the app needs no follow-up calls.
        vol.Optional("category_name"): str,
    }
)
@websocket_api.async_response
async def ws_upsert_automation_config(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return

    raw_config = dict(msg.get("config") or {})
    automation_id = str(msg.get("automation_id") or raw_config.get("id") or "").strip()
    if not automation_id:
        automation_id = str(int(time.time() * 1000))
    if fautoscope.is_system_automation_id(automation_id) or fautoscope.is_system_automation_id(
        raw_config.get("id")
    ):
        # Finest's own: saved only by ws_system_automations, which keeps their
        # trigger guard (SEC-32, SEC-59).
        connection.send_error(
            msg["id"],
            "forbidden",
            "This automation belongs to Finest and cannot be edited here.",
        )
        return
    # One id: a config whose own id differed was written over the entry named
    # in the request and kept the other id.
    raw_config["id"] = automation_id
    if not _require_ha_admin(connection):
        refusal = fautoscope.non_admin_refusal(raw_config)
        if refusal:
            connection.send_error(
                msg["id"],
                "forbidden",
                f"This automation {refusal}. Only a Home Assistant administrator can save it.",
            )
            return
    created = ohp.automation_entity_id_for_config(hass, automation_id) is None

    try:
        saved_id = await ohp.upsert_automation_config(hass, automation_id, raw_config)
    except vol.Invalid as exc:
        connection.send_error(msg["id"], "invalid_config", str(exc))
        return
    except Exception:
        _LOGGER.exception("Finest: could not save automation %s", automation_id)
        connection.send_error(
            msg["id"], "save_failed", "Could not save the automation. Try again."
        )
        return

    # Wait here (not in the app) for the reloaded automation to register, pin
    # a new one's entity id and file it under its category: one round trip
    # instead of the app polling get_states (app#33).
    placed = await ohp.async_place_saved_automation(
        hass,
        saved_id,
        created=created,
        category_name=msg.get("category_name"),
    )
    entity_id = placed.get("entity_id")

    try:
        await _ensure_related_visibility_for_wizard_automation(
            hass,
            automation_entity_id=entity_id or f"automation.{saved_id}",
            config=raw_config,
            # Never un-exclude here — users who unchecked stay opted out.
            clear_exclude=False,
        )
    except Exception:  # pragma: no cover - visibility is best-effort
        _LOGGER.exception(
            "Finest: could not make the devices used by automation.%s visible "
            "in the app",
            saved_id,
        )

    connection.send_result(
        msg["id"],
        {
            "automation_id": saved_id,
            # The real entity id, or None if it never registered. (Before
            # automation_save_places_entity this was always a guess.)
            "entity_id": entity_id,
            "created": created,
            "category_id": placed.get("category_id"),
            "category_assigned": bool(placed.get("category_assigned")),
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/list_wizard_automation_summaries",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_list_wizard_automation_summaries(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    # One-shot per HA process: enable related devices for existing wizard
    # automations (climate targets under choose were never auto-enabled).
    domain_data = hass.data.setdefault(DOMAIN, {})
    if not domain_data.get("wizard_related_visibility_healed"):
        try:
            await _ensure_related_visibility_for_all_wizard_automations(hass)
            domain_data["wizard_related_visibility_healed"] = True
        except Exception:  # pragma: no cover
            _LOGGER.exception(
                "Finest: could not make the devices used by Finest automations "
                "visible in the app"
            )
    rows = await ohp.list_wizard_automation_summaries(hass)
    connection.send_result(msg["id"], {"automations": rows})


#: Automations one person may mute, and how long a key may be (SEC-63): the
#: map was unbounded and is part of the person's row.
AUTOMATION_MUTES_MAX = 500
AUTOMATION_MUTE_KEY_MAX = 255


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/set_automation_notification_mutes",
        vol.Required("username"): str,
        vol.Required("mutes"): dict,
    }
)
@websocket_api.async_response
async def ws_set_automation_notification_mutes(hass, connection, msg):
    username = msg["username"]
    ws_user, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return

    raw_mutes = msg.get("mutes")
    if not isinstance(raw_mutes, dict):
        connection.send_error(msg["id"], "invalid_request", "These notification settings are not valid.")
        return

    data = await _load_config_store(hass)
    storage_key = _resolve_storage_key_from_candidates(
        data, _user_login_candidates(ws_user, username), preferred=username
    )
    if not storage_key:
        connection.send_error(msg["id"], "invalid_user", "Could not find your Finest account details.")
        return

    if len(raw_mutes) > AUTOMATION_MUTES_MAX or any(
        len(str(key)) > AUTOMATION_MUTE_KEY_MAX for key in raw_mutes
    ):
        connection.send_error(msg["id"], "too_large", "Too many notification settings were sent.")
        return

    entry = data.get(storage_key)
    if not isinstance(entry, dict):
        # A row is made by an invitation, or for the owner. This made one for
        # any Home Assistant login that asked (SEC-63).
        if not _username_is_configured_owner_or_co_owner(data, hass, storage_key):
            connection.send_error(msg["id"], *_no_invite_error(hass, data))
            return
        entry = _new_finest_user_storage_row(privileged=True)
        data[storage_key] = entry

    merged = _load_merged_config(entry)
    existing = merged.get("automationNotificationMutes")
    if not isinstance(existing, dict):
        existing = {}
    for key, value in raw_mutes.items():
        norm_key = anotif.normalize_automation_key(str(key))
        if not norm_key:
            continue
        if value:
            existing[norm_key] = True
        else:
            existing.pop(norm_key, None)
    if len(existing) > AUTOMATION_MUTES_MAX:
        connection.send_error(msg["id"], "too_large", "Too many automations are muted.")
        return
    merged["automationNotificationMutes"] = existing
    _store_merged_config(entry, merged)
    data[storage_key] = entry
    await _persist_config_store(hass, data)
    hass.bus.async_fire(
        "finest_app_dashboard_config_updated",
        {"storage_key": storage_key},
    )
    connection.send_result(
        msg["id"],
        {"automationNotificationMutes": dict(existing)},
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/upsert_scene_config",
        vol.Required("username"): str,
        vol.Required("config"): dict,
        vol.Optional("scene_id"): str,
    }
)
@websocket_api.async_response
async def ws_upsert_scene_config(hass, connection, msg):
    username = msg["username"]
    raw_config = dict(msg.get("config") or {})
    scene_id = str(msg.get("scene_id") or raw_config.get("id") or "").strip()
    if not scene_id:
        connection.send_error(msg["id"], "invalid_request", "No scene was selected.")
        return
    if not scene_bootstrap.is_finest_managed_scene_config_id(scene_id):
        connection.send_error(
            msg["id"],
            "forbidden",
            "Only Finest scenes can be changed here.",
        )
        return

    ws_user, code, err = await _authorize_scene_upsert_or_error(
        hass, connection, msg, username, scene_id
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return

    owner_user, owner_code, _owner_err = await _authorize_owner_or_error(
        hass, connection, msg, username
    )
    unrestricted_entity_access = owner_code is None
    if not unrestricted_entity_access:
        data = await _load_config_store(hass)
        storage_key, person_id = await _resolve_session_slot_person(
            hass, data, ws_user
        )
        slot = None
        if person_id:
            slot = _read_guest_settings_for_username(
                data, storage_key, person_id, hass=hass
            )
        try:
            scene_bootstrap.validate_scene_entities_for_access(
                raw_config.get("entities"),
                slot,
                unrestricted=False,
                area_id_of=lambda eid: fmember.entity_area_id(hass, eid),
            )
            await fws_sysauto.assert_member_scene_entities(
                hass, ws_user, raw_config.get("entities")
            )
        except ValueError as exc:
            connection.send_error(msg["id"], "forbidden", str(exc))
            return

    new_scene_creator = ""
    try:
        existing = await scene_bootstrap.get_scene_config(hass, scene_id=scene_id)
        if (
            existing is None
            and scene_bootstrap.is_finest_custom_scene_config_id(scene_id)
        ):
            data = await _load_config_store(hass)
            _, person_id = await _resolve_session_slot_person(
                hass, data, ws_user
            )
            if person_id:
                user_type = _user_type_for_person_from_storage(
                    data, person_id, hass=hass
                )
                if not scene_bootstrap.may_create_custom_scene_for_user_type(
                    user_type
                ):
                    connection.send_error(
                        msg["id"],
                        "forbidden",
                        "Guests cannot create scenes.",
                    )
                    return
            session_creator = await _resolve_scene_creator_slug_for_session(
                hass, ws_user, username
            )
            if not session_creator:
                connection.send_error(
                    msg["id"],
                    "forbidden",
                    "Could not tell who is creating this scene.",
                )
                return
            await scene_bootstrap.assert_can_create_custom_scene(
                hass, scene_id, session_creator
            )
            new_scene_creator = session_creator
        saved_id = await scene_bootstrap.upsert_scene_config(
            hass, scene_id, raw_config, creator_slug=new_scene_creator
        )
        if existing is None and scene_bootstrap.is_finest_custom_scene_config_id(scene_id):
            # Ownership by user id from now on (INJECTION-4).
            creators_data = await _load_config_store(hass)
            fws_auth.set_scene_creator_user_id(
                creators_data,
                str(saved_id or scene_id),
                str(getattr(ws_user, "id", "") or ""),
            )
            await _persist_config_store(hass, creators_data)
    except ValueError as exc:
        connection.send_error(msg["id"], "invalid_request", str(exc))
        return
    except Exception:
        _LOGGER.exception("Finest: could not save scene %s", scene_id)
        connection.send_error(
            msg["id"], "save_failed", "Could not save the scene. Try again."
        )
        return

    saved_key = str(saved_id or scene_id).strip().lower()
    entity_id = f"scene.{saved_key}"
    for suffix, _, _ in scene_bootstrap.DEFAULT_SCENES:
        if saved_key in (
            scene_bootstrap.default_scene_unique_id(suffix),
            scene_bootstrap.legacy_scene_unique_id(suffix),
        ):
            entity_id = (
                scene_bootstrap.resolve_preset_scene_entity_id(hass, suffix)
                or scene_bootstrap.default_scene_entity_id(suffix)
            )
            break
    # A limited member's group lists the household scenes whose devices are
    # all theirs (member_access.member_policy), so a changed scene re-checks.
    hass.async_create_task(_reconcile_member_ha_groups(hass, "scene saved"))
    connection.send_result(
        msg["id"],
        {
            "scene_id": saved_id,
            "entity_id": entity_id,
        },
    )


async def _async_resolve_owner_merged_dashboard_layout(hass, data: dict) -> dict | None:
    """Canonical household dashboard layout for translation catalog."""
    owner_names = _owner_usernames_from_data(data, hass=hass)
    if not owner_names:
        owner_names = _co_owner_usernames_from_data(data, hass=hass)
    for uname in owner_names:
        key = _resolve_storage_key_from_candidates(
            data, {_norm_username(uname)}, preferred=uname
        )
        if not key:
            continue
        entry = data.get(key)
        if not isinstance(entry, dict):
            continue
        merged = _load_merged_config(entry)
        _reconcile_shared_dashboard_storage(merged)
        slot = tprev.pick_canonical_layout_slot(merged)
        layout = tprev.merge_layout_into_config(merged, slot)
        han = layout.get("homeAreaNameOverrides")
        if not isinstance(han, dict):
            main = merged.get("homeAreaNameOverrides")
            if isinstance(main, dict):
                layout["homeAreaNameOverrides"] = copy.deepcopy(main)
        return layout
    for _key, entry in data.items():
        if not fcfg.is_user_storage_key(_key) or not isinstance(entry, dict):
            continue
        merged = _load_merged_config(entry)
        slot = tprev.pick_canonical_layout_slot(merged)
        if not slot and not merged.get("tabEntities"):
            continue
        _reconcile_shared_dashboard_storage(merged)
        return tprev.merge_layout_into_config(merged, tprev.pick_canonical_layout_slot(merged))
    return None


def _ha_friendly_name_for_entity(hass, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    if state is not None:
        fn = str(state.attributes.get("friendly_name") or "").strip()
        if fn:
            return fn
    tail = entity_id.split(".", 1)[-1] if "." in entity_id else entity_id
    return tail.replace("_", " ")


def _area_friendly_names_from_registry(hass, area_keys: set[str]) -> dict[str, str]:
    from homeassistant.helpers import area_registry as ar

    reg = ar.async_get(hass)
    out: dict[str, str] = {}
    for ak in area_keys:
        key = str(ak or "").strip()
        if not key or key == tprev.K_DASHBOARD_UNASSIGNED_AREA_ID:
            continue
        entry = reg.areas.get(key)
        if entry is not None and entry.name:
            out[key] = str(entry.name).strip()
    return out


async def _async_build_entity_meta_for_catalog(hass, entity_ids: list[str]) -> dict[str, dict]:
    from homeassistant.helpers import area_registry as ar
    from homeassistant.helpers import device_registry as dr

    entity_reg = er.async_get(hass)
    device_reg = dr.async_get(hass)
    area_reg = ar.async_get(hass)
    out: dict[str, dict] = {}
    for eid in entity_ids:
        entry = entity_reg.entities.get(eid)
        domain = eid.split(".", 1)[0] if "." in eid else ""
        device_class = None
        area_id = None
        device_id = None
        registry_entity_role_name = None
        device_nomenclature_prefix = None
        if entry is not None:
            domain = entry.domain or domain
            device_class = entry.device_class
            area_id = entry.area_id
            device_id = entry.device_id
            registry_entity_role_name = dn.entity_registry_original_role_name(
                {
                    "original_name": entry.original_name,
                    "name": entry.name,
                }
            )
        state = hass.states.get(eid)
        if state is not None and not device_class:
            dc = state.attributes.get("device_class")
            if dc:
                device_class = str(dc)
        area_registry_name = None
        area_candidates: list[str] = []
        if area_id:
            area_entry = area_reg.areas.get(area_id)
            if area_entry is not None:
                area_registry_name = area_entry.name
                if area_registry_name:
                    area_candidates.append(area_registry_name)
        if device_id is not None:
            device_row = device_reg.async_get(device_id)
            if device_row is not None:
                device_nomenclature_prefix = dn.device_nomenclature_prefix_from_registry_row(
                    device_registry_row={
                        "name": device_row.name,
                        "name_by_user": device_row.name_by_user,
                    },
                    area_candidates=area_candidates,
                )
        out[eid] = {
            "domain": domain,
            "device_class": device_class,
            "area_id": area_id,
            "area_registry_name": area_registry_name,
            "device_id": device_id,
            "registry_entity_role_name": registry_entity_role_name,
            "device_nomenclature_prefix": device_nomenclature_prefix,
            "ha_friendly_name": _ha_friendly_name_for_entity(hass, eid),
        }
    return out


async def _async_translation_catalog_context(hass) -> dict:
    """Shared layout, labels, and entity meta for translation catalog / previews."""
    data = await _load_config_store(hass)
    layout = await _async_resolve_owner_merged_dashboard_layout(hass, data)
    if layout is None:
        layout = {
            "dashboardSortMode": "room",
            "tabEntities": {},
            "homeAreaOrder": [],
            "deviceTypeOrder": [],
            "customSectionOrder": [],
            "customSectionTitles": {},
            "homeAreaNameOverrides": {},
        }

    tab_entities = layout.get("tabEntities")
    if not isinstance(tab_entities, dict):
        tab_entities = {}
    global_entry = _get_global_entry(data)
    related_allowlist = _merged_related_entities_allowlist(global_entry, hass)
    entity_ids = tprev.merge_translation_catalog_entity_ids(
        tab_entities, related_allowlist
    )

    labels_payload = await _load_entity_labels_payload(hass)
    home_instance_id = await _resolve_labels_home_instance_id(hass)
    raw_labels = _entity_labels_for_home(labels_payload, home_instance_id)

    entity_meta = await _async_build_entity_meta_for_catalog(hass, entity_ids)
    section_assignments = tprev.build_section_assignments(
        entity_ids,
        tab_entities,
        entity_meta,
    )
    area_keys = tprev.collect_area_keys_for_catalog(
        layout=layout,
        entity_ids=entity_ids,
        entity_meta=entity_meta,
        section_assignments=section_assignments,
    )
    area_friendly_by_id = _area_friendly_names_from_registry(hass, area_keys)
    section_assignments = tprev.build_section_assignments(
        entity_ids,
        tab_entities,
        entity_meta,
        known_area_ids=set(area_friendly_by_id.keys()),
    )
    for eid in entity_ids:
        meta = entity_meta.get(eid)
        if not isinstance(meta, dict):
            continue
        ak = str(section_assignments.get(eid, {}).get("area_key") or meta.get("area_id") or "")
        if ak and ak in area_friendly_by_id:
            meta["area_registry_name"] = area_friendly_by_id[ak]

    return {
        "layout": layout,
        "tab_entities": tab_entities,
        "entity_ids": entity_ids,
        "labels_by_entity": raw_labels,
        "entity_meta": entity_meta,
        "area_friendly_by_id": area_friendly_by_id,
        "home_instance_id": home_instance_id,
    }


def _translation_entity_patches(ctx: dict, entity_ids: list[str]) -> dict:
    return tprev.build_entity_translation_patches(
        entity_ids=entity_ids,
        labels_by_entity=ctx["labels_by_entity"],
        layout=ctx["layout"],
        entity_meta=ctx["entity_meta"],
        area_friendly_by_id=ctx["area_friendly_by_id"],
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/get_translation_catalog",
        vol.Required("username"): str,
        vol.Optional("group_by_sort"): vol.In(["room", "device", "custom"]),
    }
)
@websocket_api.async_response
async def ws_get_translation_catalog(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_qr_manager(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return

    ctx = await _async_translation_catalog_context(hass)
    group_by = msg.get("group_by_sort")
    catalog = tprev.build_translation_catalog_payload(
        layout=ctx["layout"],
        entity_ids=ctx["entity_ids"],
        labels_by_entity=ctx["labels_by_entity"],
        entity_meta=ctx["entity_meta"],
        group_by_sort=group_by,
        area_friendly_by_id=ctx["area_friendly_by_id"],
    )

    _, owner_code, _ = await _authorize_owner_or_error(hass, connection, msg, username)
    catalog["can_edit_labels"] = owner_code is None

    connection.send_result(
        msg["id"],
        {
            **catalog,
            "home_instance_id": ctx["home_instance_id"],
        },
    )


_ENTITY_LABELS_BATCH_MAX = 50


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/set_entity_labels_batch",
        vol.Required("username"): str,
        vol.Required("updates"): list,
    }
)
@websocket_api.async_response
async def ws_set_entity_labels_batch(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return

    updates = msg.get("updates")
    if not isinstance(updates, list) or len(updates) > _ENTITY_LABELS_BATCH_MAX:
        connection.send_error(
            msg["id"],
            "invalid_updates",
            f"You can change at most {_ENTITY_LABELS_BATCH_MAX} names at once.",
        )
        return

    payload = await _load_entity_labels_payload(hass)
    home_instance_id = await _resolve_labels_home_instance_id(hass)
    saved: list[dict] = []

    for item in updates:
        if not isinstance(item, dict):
            connection.send_error(msg["id"], "invalid_updates", "These changes are not valid.")
            return
        entity_id = _normalize_entity_label_entity_id(item.get("entity_id"))
        if not entity_id or "." not in entity_id:
            connection.send_error(msg["id"], "invalid_entity_id", "One of the entities is not valid.")
            return
        locale_tag = _normalize_entity_label_locale(item.get("locale_tag"))
        if len(locale_tag) > 16:
            connection.send_error(msg["id"], "invalid_locale_tag", "The language code is too long.")
            return
        label = str(item.get("label") or "").strip()
        if len(label) > 128:
            connection.send_error(msg["id"], "invalid_label", "The name is too long.")
            return
        _set_entity_label_value(
            payload,
            home_instance_id=home_instance_id,
            entity_id=entity_id,
            locale_tag=locale_tag,
            label=label,
        )
        saved.append(
            {"entity_id": entity_id, "locale_tag": locale_tag, "label": label}
        )

    store: Store = hass.data[DOMAIN]["entity_labels_store"]
    await store.async_save(payload)

    affected = list(dict.fromkeys(s["entity_id"] for s in saved))
    ctx = await _async_translation_catalog_context(hass)
    labels = ctx["labels_by_entity"]
    for item in saved:
        eid = item["entity_id"]
        loc = item["locale_tag"]
        row = labels.setdefault(eid, {"en": "", "sr": ""})
        row[loc] = item["label"]
    entities = _translation_entity_patches(ctx, affected)

    connection.send_result(
        msg["id"],
        {
            "status": "success",
            "saved": saved,
            "home_instance_id": home_instance_id,
            "entities": entities,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/preview_entity_labels",
        vol.Required("username"): str,
        vol.Required("entities"): list,
    }
)
@websocket_api.async_response
async def ws_preview_entity_labels(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_qr_manager(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return

    raw_entities = msg.get("entities")
    if not isinstance(raw_entities, list) or len(raw_entities) > _ENTITY_LABELS_BATCH_MAX:
        connection.send_error(
            msg["id"],
            "invalid_entities",
            f"You can change at most {_ENTITY_LABELS_BATCH_MAX} items at once.",
        )
        return

    ctx = await _async_translation_catalog_context(hass)
    labels = ctx["labels_by_entity"]
    requested: list[str] = []

    for item in raw_entities:
        if not isinstance(item, dict):
            connection.send_error(msg["id"], "invalid_entities", "One of the entities is not valid.")
            return
        eid = _normalize_entity_label_entity_id(item.get("entity_id"))
        if not eid or eid not in ctx["entity_ids"]:
            connection.send_error(msg["id"], "invalid_entity_id", f"Unknown entity: {eid}.")
            return
        draft = item.get("labels")
        row = dict(labels.get(eid, {"en": "", "sr": ""}))
        if isinstance(draft, dict):
            for loc in ("en", "sr"):
                if loc in draft:
                    row[loc] = str(draft.get(loc) or "").strip()
        labels[eid] = row
        requested.append(eid)

    if not requested:
        connection.send_result(msg["id"], {"entities": {}})
        return

    connection.send_result(
        msg["id"],
        {"entities": _translation_entity_patches(ctx, requested)},
    )


def _push_devices_for_username(hass, username: str) -> list[dict]:
    """Registered Finest app installs for a HA login (no raw push tokens)."""
    tokens = hass.data.get(DOMAIN, {}).get("push_tokens", {}) or {}
    target = _norm_username(username)
    if not target:
        return []
    out: list[dict] = []
    for info in tokens.values():
        if not isinstance(info, dict):
            continue
        if _norm_username(str(info.get("username") or "")) != target:
            continue
        out.append(
            {
                "device_id": str(info.get("device_id") or ""),
                "device_name": str(info.get("device_name") or ""),
                "platform": str(info.get("platform") or ""),
                "push_display_name": str(info.get("push_display_name") or ""),
                "last_seen_at": info.get("last_seen_at"),
                "has_push_token": _has_push_target(info),
                "logged_out": bool(info.get("logged_out")),
                **_push_quota_fields(hass, str(info.get("device_id") or "")),
            }
        )
    out.sort(key=lambda d: float(d.get("last_seen_at") or 0), reverse=True)
    return out


def _admin_push_devices_with_quota(hass) -> list[dict]:
    """All enrolled push devices with quota stats for the admin panel."""
    tokens = hass.data.get(DOMAIN, {}).get("push_tokens", {}) or {}
    if not isinstance(tokens, dict):
        return []
    seen: set[str] = set()
    out: list[dict] = []
    for info in tokens.values():
        if not isinstance(info, dict):
            continue
        did = str(info.get("device_id") or "").strip()
        if not did or did in seen:
            continue
        has_token = _has_push_target(info)
        if not has_token:
            continue
        seen.add(did)
        label = str(info.get("push_display_name") or "").strip()
        if not label:
            label = str(info.get("device_name") or "").strip()
        out.append(
            {
                "device_id": did,
                "device_name": str(info.get("device_name") or ""),
                "push_display_name": label,
                "platform": str(info.get("platform") or ""),
                "username": _norm_username(str(info.get("username") or "")),
                "last_seen_at": info.get("last_seen_at"),
                **_push_quota_fields(hass, did),
            }
        )
    out.sort(
        key=lambda row: (
            str(row.get("username") or ""),
            str(row.get("push_display_name") or row.get("device_name") or ""),
        )
    )
    return out


def _automation_admin_label(
    hass, entity_id: str, alias_by_entity: dict[str, str]
) -> str:
    eid = anotif.normalize_automation_key(str(entity_id or ""))
    if not eid:
        return str(entity_id or "").strip()
    alias = str(alias_by_entity.get(eid) or "").strip()
    if alias:
        return alias
    st = hass.states.get(eid)
    if st is not None:
        attrs = getattr(st, "attributes", None) or {}
        friendly = str(attrs.get("friendly_name") or "").strip()
        if friendly:
            return friendly
    slug = eid.removeprefix("automation.").replace("_", " ").strip()
    return slug or eid


def _normalize_muted_automation_entity_ids(raw_mutes: dict | None) -> list[str]:
    if not isinstance(raw_mutes, dict):
        return []
    seen: set[str] = set()
    out: list[str] = []
    for key, value in raw_mutes.items():
        if not value:
            continue
        norm = anotif.normalize_automation_key(str(key))
        if not norm or norm in seen:
            continue
        seen.add(norm)
        out.append(norm)
    return sorted(out)


async def _admin_automation_notification_mutes(hass, data: dict) -> dict:
    """Household-wide view of per-user automation notification mutes."""
    summaries = await ohp.list_wizard_automation_summaries(hass)
    alias_by_entity = {
        str(row.get("entity_id") or "").strip(): str(row.get("alias") or "").strip()
        for row in summaries
        if str(row.get("entity_id") or "").strip()
    }

    users_out: list[dict] = []
    by_automation: dict[str, list[dict]] = {}
    total = 0

    for storage_key, entry in sorted(data.items()):
        if not fcfg.is_user_storage_key(storage_key) or not isinstance(entry, dict):
            continue
        merged = _load_merged_config(entry)
        muted_keys = _normalize_muted_automation_entity_ids(
            merged.get("automationNotificationMutes")
        )
        if not muted_keys:
            continue

        pid = await _async_resolved_person_entity_id_for_storage_row(
            hass, data, storage_key, entry
        )
        display_name = _person_friendly_name(hass, pid) if pid.startswith("person.") else ""
        if not display_name:
            display_name = str(storage_key or "").strip()

        muted_automations = []
        for automation_entity_id in muted_keys:
            label = _automation_admin_label(hass, automation_entity_id, alias_by_entity)
            muted_automations.append(
                {
                    "automation_entity_id": automation_entity_id,
                    "label": label,
                }
            )
            by_automation.setdefault(automation_entity_id, []).append(
                {
                    "username": storage_key,
                    "display_name": display_name,
                    "person_entity_id": pid if pid.startswith("person.") else "",
                }
            )

        total += len(muted_automations)
        users_out.append(
            {
                "username": storage_key,
                "display_name": display_name,
                "person_entity_id": pid if pid.startswith("person.") else "",
                "muted_automations": muted_automations,
            }
        )

    automations_out = []
    for automation_entity_id in sorted(by_automation.keys()):
        rows = by_automation[automation_entity_id]
        automations_out.append(
            {
                "automation_entity_id": automation_entity_id,
                "label": _automation_admin_label(
                    hass, automation_entity_id, alias_by_entity
                ),
                "users": sorted(
                    rows,
                    key=lambda row: str(
                        row.get("display_name") or row.get("username") or ""
                    ).lower(),
                ),
            }
        )

    return {
        "users": users_out,
        "by_automation": automations_out,
        "total_mutes": total,
    }


def _admin_people_shown_labels(hass, allowed: list) -> list[dict]:
    if not isinstance(allowed, list):
        return []
    if "__all__" in allowed:
        return [{"person_entity_id": "__all__", "friendly_name": "Everyone"}]
    out: list[dict] = []
    for raw in allowed:
        pid = str(raw or "").strip().lower()
        if not pid.startswith("person."):
            continue
        out.append(
            {
                "person_entity_id": pid,
                "friendly_name": _person_friendly_name(hass, pid) or pid,
            }
        )
    return out


def _admin_device_access_labels(hass, slot: dict) -> dict:
    mode = str(slot.get("permissions_mode") or "all")
    entity_ids = [
        str(e).strip().lower()
        for e in (slot.get("allowed_entity_ids") or [])
        if str(e or "").strip()
    ]
    domains = sorted(
        {
            str(d).strip().lower()
            for d in (slot.get("allowed_domains") or [])
            if str(d or "").strip()
        }
    )
    area_ids = [
        str(a).strip()
        for a in (slot.get("allowed_area_ids") or [])
        if str(a or "").strip()
    ]
    area_labels = []
    if area_ids:
        area_names = _area_friendly_names_from_registry(hass, set(area_ids))
        for aid in area_ids:
            area_labels.append(area_names.get(aid) or aid)
    entity_labels = [_ha_friendly_name_for_entity(hass, eid) for eid in entity_ids]
    return {
        "permissions_mode": mode,
        "allowed_domains": domains,
        "allowed_area_ids": area_ids,
        "allowed_area_labels": area_labels,
        "allowed_entity_ids": entity_ids,
        "allowed_entity_labels": entity_labels,
    }


def _admin_invite_status(now_ts: float, slot: dict) -> str:
    # First: an expiry also marks the row revoked, and what lets that person
    # back in is a new end date, not "give access back".
    if slot.get("hold_reason") == "invitation_expired":
        return "expired"
    if slot.get("revoked"):
        return "revoked"
    if _guest_slot_is_expired(now_ts, slot):
        return "expired"
    if slot.get("account_on_hold"):
        return "paused"
    return "active"


def _enrich_person_admin_row(
    hass,
    data: dict,
    *,
    person_entity_id: str,
    role: str,
    slot: dict | None = None,
) -> dict:
    pid = str(person_entity_id or "").strip().lower()
    slot = dict(slot) if isinstance(slot, dict) else {}
    if slot and not slot.get("person_entity_id"):
        slot["person_entity_id"] = pid
    storage_key = ""
    if pid:
        candidate_keys = _storage_keys_for_person_entity_id(data, pid, hass=hass)
        canonical_key = _canonical_storage_key_for_person(data, candidate_keys)
        if canonical_key:
            storage_key = canonical_key
        else:
            storage_key = _find_slot_storage_key_by_person_entity_id(data, pid, hass=hass)
    username = str(slot.get("username") or "").strip()
    if not username and storage_key:
        username = storage_key
    if not username and pid.startswith("person."):
        username = _derived_slot_username(pid)
    row_entry = data.get(_norm_username(storage_key)) if storage_key else None
    if not isinstance(row_entry, dict):
        row_entry = {}

    primary_map = _primary_location_device_merged_map(data, hass=hass)
    history_map = _resident_location_history_merged_map(data, hass=hass)
    manual_map = _global_primary_manual_required_overrides(data, hass=hass)

    primary = str(slot.get("primaryLocationDevice") or "").strip().lower()
    if not primary:
        primary = primary_map.get(pid, "")
    manual_required = bool(slot.get("primaryLocationDeviceManualRequired", False))
    if not slot and pid:
        manual_required = manual_map.get(pid, manual_required)

    display_name = str(slot.get("display_name") or "").strip()
    friendly = _person_friendly_name(hass, pid) if pid else display_name
    if not friendly:
        friendly = display_name or username or pid

    person_state = None
    if pid:
        st = hass.states.get(pid)
        if st is not None:
            person_state = st.state

    now_ts = time.time()
    allowed = slot.get(_PEOPLE_SHOWN_KEY) or []
    if not isinstance(allowed, list):
        allowed = []
    device_access = _admin_device_access_labels(hass, slot)

    return {
        "person_entity_id": pid,
        "username": username,
        "role": role,
        "user_type": str(slot.get("user_type") or role),
        "display_name": display_name,
        "friendly_name": friendly,
        "person_state": person_state,
        "status": _admin_invite_status(now_ts, slot) if slot else "active",
        "revoked": bool(slot.get("revoked", False)),
        "account_on_hold": bool(slot.get("account_on_hold", False)),
        "hold_reason": str(slot.get("hold_reason") or ""),
        "local_access_only": bool(slot.get("local_access_only", False)),
        _VIEW_OTHERS_KEY: bool(
            slot.get(_VIEW_OTHERS_KEY, False)
        ),
        "show_resident_list": slot.get("show_resident_list", True) is not False,
        "show_guest_list": slot.get("show_guest_list", True) is not False,
        _SHARE_SELF_KEY: _map_resident_location_history_get(
            history_map,
            pid,
            default=bool(slot.get(_SHARE_SELF_KEY, False)),
            hass=hass,
            data=data,
        ),
        _SHARE_SELF_LIVE_KEY: _map_resident_live_location_get(
            _resident_live_location_merged_map(data, hass=hass),
            pid,
            default=bool(slot.get(_SHARE_SELF_LIVE_KEY, False)),
            hass=hass,
            data=data,
        ),
        "permissions_mode": device_access["permissions_mode"],
        "people_shown_on_map": list(allowed),
        "people_shown_on_map_labels": _admin_people_shown_labels(hass, allowed),
        "people_shown_on_map_count": len(allowed),
        "allowed_domains": device_access["allowed_domains"],
        "allowed_area_ids": device_access["allowed_area_ids"],
        "allowed_area_labels": device_access["allowed_area_labels"],
        "allowed_entity_ids": device_access["allowed_entity_ids"],
        "allowed_entity_labels": device_access["allowed_entity_labels"],
        "is_indefinite_lifetime": slot.get("is_indefinite_lifetime", True) is not False,
        "expires_at": slot.get("expires_at"),
        "invitation_expired": _guest_slot_is_expired(now_ts, slot) if slot else False,
        "primary_location_device": primary,
        "primary_location_manual_required": manual_required,
        "devices": _push_devices_for_username(hass, username),
        "qr": {
            "configured": bool(str(slot.get("qr_pin_verifier") or "").strip()),
            "max_uses": int(slot.get("qr_max_uses") or 0),
            "uses_remaining": int(slot.get("qr_uses_remaining") or 0),
            "expires_at": slot.get("qr_expires_at"),
            "is_expired": _qr_invite_expired(now_ts, slot),
            "is_exhausted": _qr_uses_exhausted(slot),
            "pending_use": _qr_has_pending_uses(slot),
        },
        "invited_by": str(slot.get("invited_by") or ""),
        "updated_at": slot.get("updated_at"),
        # Owners and co-owners always may; a member by their own switch.
        "voice_allowed": role in ("owner", "co_owner")
        or fperm.allowed_for_entry(
            slot or row_entry, storage_key or username, fperm.PERMISSION_VOICE
        ),
        "feature_permissions": fperm.normalize_feature_permissions(
            (slot or row_entry).get("feature_permissions")
        ),
    }


def _iter_admin_invite_slots(data: dict, hass, owner_person_ids: set[str]) -> list[dict]:
    now_ts = time.time()
    out: list[dict] = []
    usernames = sorted(
        [
            k
            for k, entry in data.items()
            if isinstance(k, str)
            and fcfg.is_user_storage_key(k)
            and isinstance(entry, dict)
            and ors.is_user_invite_storage_row(k, entry)
        ]
    )
    for slot_username in usernames:
        entry = _get_user_entry(data, slot_username)
        person_id = ""
        if isinstance(entry, dict):
            stored = str(entry.get("person_entity_id") or "").strip().lower()
            if stored.startswith("person."):
                person_id = stored
        if not person_id.startswith("person."):
            person_id = _resolved_person_entity_id_for_storage_row(
                hass, data, slot_username, entry if isinstance(entry, dict) else None
            )
        if not person_id.startswith("person."):
            person_id = f"person.{_norm_username(slot_username)}"
        slot = _read_guest_settings_for_username(
            data, slot_username, person_id, hass=hass
        )
        slot_pid = str(slot.get("person_entity_id") or person_id).strip().lower()
        if slot_pid in owner_person_ids:
            continue
        if _guest_slot_is_expired(now_ts, slot):
            slot["revoked"] = True
        role = str(slot.get("user_type") or "guest")
        out.append(
            _enrich_person_admin_row(
                hass,
                data,
                person_entity_id=slot_pid,
                role=role,
                slot=slot,
            )
        )
    return out


def _integration_admin_settings_view(hass, data: dict) -> dict:
    from . import family_calendar as fcal
    from .config_flow import _lan_ssids_to_text, _usernames_to_text

    opts = _first_finest_options(hass)
    lan = nestfi.normalize_lan_ssids(opts.get(CONF_LAN_SSIDS) if opts else [])
    owners = _owner_usernames_from_data(data, hass)
    co_owners = _co_owner_usernames_from_data(data, hass)
    global_entry = _get_global_entry(data)
    related_entities_allowlist = _normalize_related_entity_ids(
        global_entry.get(CONF_RELATED_ENTITIES_ALLOWLIST)
    )
    related_manual_entity_ids = _normalize_related_entity_ids(
        global_entry.get(CONF_RELATED_MANUAL_ENTITY_IDS)
    )
    related_enabled_device_ids = _normalize_related_device_ids(
        global_entry.get(CONF_RELATED_ENABLED_DEVICE_IDS)
    )
    related_primary_entity_by_device_id = (
        _resolved_related_primary_entity_map(hass, global_entry)
    )
    related_automations_excludelist = _normalize_related_automation_ids(
        global_entry.get(CONF_RELATED_AUTOMATIONS_EXCLUDELIST)
    )
    helpers_visible_allowlist = _normalize_helper_entity_ids(
        global_entry.get(CONF_HELPERS_VISIBLE_ALLOWLIST)
    )
    home_label = str(opts.get(CONF_HOME_LABEL, "") if opts else "").strip()
    if not home_label:
        home_label = str(global_entry.get(CONF_HOME_LABEL, "") or "").strip()
    return {
        "home_label": home_label,
        "resident_location_sharing_enabled": _home_resident_location_sharing_enabled(
            hass, data
        ),
        "alarm_engine_enabled": bool(global_entry.get(CONF_ALARM_ENGINE_ENABLED)),
        "family_calendar_ha_entity": fcal.ha_entity_enabled(hass, opts or {}),
        "family_calendar_ha_editing": fcal.ha_editing_enabled(hass, opts or {}),
        "lan_ssids": lan,
        "lan_ssids_text": _lan_ssids_to_text(lan),
        "owner_usernames": owners,
        "owner_usernames_text": _usernames_to_text(owners),
        "co_owner_usernames": co_owners,
        "co_owner_usernames_text": _usernames_to_text(co_owners),
        "related_entities_allowlist": related_entities_allowlist,
        "related_manual_entity_ids": related_manual_entity_ids,
        "related_manual_entity_ids_text": _related_manual_entities_to_text(
            related_manual_entity_ids
        ),
        "related_enabled_device_ids": related_enabled_device_ids,
        "related_primary_entity_by_device_id": (
            related_primary_entity_by_device_id
        ),
        "related_automations_excludelist": related_automations_excludelist,
        "helpers_visible_allowlist": helpers_visible_allowlist,
    }


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/save_integration_admin_settings",
        vol.Required("username"): str,
        vol.Optional("home_label"): str,
        vol.Optional("resident_location_sharing_enabled"): bool,
        vol.Optional("alarm_engine_enabled"): bool,
        vol.Optional("family_calendar_ha_entity"): bool,
        vol.Optional("family_calendar_ha_editing"): bool,
        vol.Optional("lan_ssids_text"): str,
        vol.Optional("owner_usernames_text"): str,
        vol.Optional("co_owner_usernames_text"): str,
        vol.Optional("related_entities_allowlist"): [str],
        vol.Optional("related_manual_entity_ids_text"): str,
        vol.Optional("related_enabled_device_ids"): [str],
        vol.Optional("related_primary_entity_by_device_id"): dict,
        vol.Optional("related_automations_excludelist"): [str],
        vol.Optional("helpers_visible_allowlist"): [str],
    }
)
@websocket_api.async_response
async def ws_save_integration_admin_settings(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_qr_manager(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return

    from .config_flow import _parse_lan_ssids_text, _parse_usernames_text

    data = await _load_config_store(hass)
    options_updates: dict = {}
    global_entry = _get_global_entry(data)
    global_dirty = False

    if "home_label" in msg:
        home_label = str(msg["home_label"]).strip()
        if not home_label:
            connection.send_error(
                msg["id"],
                "invalid_label",
                "Enter a default name for the home.",
            )
            return
        if len(home_label) > 64:
            connection.send_error(
                msg["id"],
                "invalid_label",
                "The default home name can be at most 64 characters.",
            )
            return
        options_updates[CONF_HOME_LABEL] = home_label
        global_entry[CONF_HOME_LABEL] = home_label
        global_dirty = True
        sync_ha_location_name = home_label
    else:
        sync_ha_location_name = ""

    if "resident_location_sharing_enabled" in msg:
        enabled = bool(msg["resident_location_sharing_enabled"])
        options_updates[CONF_RESIDENT_LOCATION_SHARING_ENABLED] = enabled
        global_entry[CONF_RESIDENT_LOCATION_SHARING_ENABLED] = enabled
        global_dirty = True

    alarm_engine_turned_on = False
    if "alarm_engine_enabled" in msg:
        enabled = bool(msg["alarm_engine_enabled"])
        alarm_engine_turned_on = enabled and not bool(
            global_entry.get(CONF_ALARM_ENGINE_ENABLED)
        )
        if alarm_engine_turned_on:
            from . import alarm_engine as falarm

            if await hass.async_add_executor_job(
                falarm.foreign_alarmo_present, falarm.installed_dir(hass)
            ):
                connection.send_error(
                    msg["id"],
                    "alarmo_installed",
                    "Alarmo is already installed in this Home Assistant. Finest's "
                    "alarm system is built on Alarmo and would replace it and take "
                    "over its setup. Keep using your Alarmo, or remove it first.",
                )
                return
        global_entry[CONF_ALARM_ENGINE_ENABLED] = enabled
        global_dirty = True

    if "family_calendar_ha_entity" in msg or "family_calendar_ha_editing" in msg:
        # Entry options, so the options listener adds or removes
        # calendar.finest_family live (calendar.py). Editing needs the entity.
        from . import family_calendar as fcal

        current = _first_finest_options(hass) or {}
        show = bool(
            msg.get("family_calendar_ha_entity", fcal.ha_entity_enabled(hass, current))
        )
        editing = bool(
            msg.get("family_calendar_ha_editing", fcal.ha_editing_enabled(hass, current))
        )
        options_updates[fcal.CONF_HA_ENTITY] = show
        options_updates[fcal.CONF_HA_EDITING] = show and editing

    if "lan_ssids_text" in msg:
        lan_ssids = _parse_lan_ssids_text(msg["lan_ssids_text"])
        options_updates[CONF_LAN_SSIDS] = lan_ssids

    owner_roles_notify_usernames: set[str] = set()
    if "owner_usernames_text" in msg:
        old_owners = _owner_usernames_from_data(data, hass=hass)
        owners = _parse_usernames_text(msg["owner_usernames_text"])
        owners = _normalize_usernames(
            [
                _preferred_storage_key_for_username_identifier(data, hass, u)
                or _norm_username(u)
                for u in owners
                if _norm_username(u)
            ]
        )
        owners = await _same_people_as_stored(hass, data, owners, old_owners)
        if not owners and old_owners:
            # A home always keeps an owner once it has one; everything that
            # brings people in stops without one.
            connection.send_error(
                msg["id"],
                OWNER_REQUIRED_CODE,
                "A home needs an owner. Keep the owner under Owner.",
            )
            return
        if len(owners) > 1:
            # One owner (the owner's rule, 2026-11-29); co-owners are under them.
            connection.send_error(msg["id"], ONE_OWNER_CODE, ONE_OWNER_MESSAGE)
            return
        if owners and not old_owners and not _require_ha_admin(connection):
            # A home with co-owners and no owner: the check below only guards
            # an owner that exists, so a co-owner could name themselves (SEC-54).
            connection.send_error(
                msg["id"],
                "ha_admin_required",
                "Only a Home Assistant administrator can choose this home's first owner.",
            )
            return
        if (
            old_owners
            and set(owners) != set(old_owners)
            and not await _session_is_main_owner(
                hass, data, getattr(connection, "user", None)
            )
        ):
            # A co-owner may run the home but not choose who owns it
            # (WS-INIT-B-3): they could have replaced the owner. A home with
            # no owner yet is set up by a Home Assistant administrator (the
            # only caller the gate admits then).
            connection.send_error(
                msg["id"],
                "forbidden",
                "Only the owner can change who owns this home.",
            )
            return
        if old_owners and set(owners) != set(old_owners):
            # Once a home has its owner, a settings save cannot change it.
            connection.send_error(msg["id"], OWNER_EXISTS_CODE, OWNER_EXISTS_MESSAGE)
            return
        owner_roles_notify_usernames = set(old_owners) | set(owners)
        for removed in set(old_owners) - set(owners):
            entry = _get_user_entry(data, removed)
            if isinstance(entry, dict):
                ors.persist_resident_slot_fields(entry)
                data[_norm_username(removed)] = entry
            # Finest's residents group follows from the rows when they are
            # saved (_persist_config_store). A group.owners is the
            # household's own, so Finest leaves it alone.
        for uname in owners:
            entry = _get_user_entry(data, uname)
            if not isinstance(entry, dict):
                data[_norm_username(uname)] = _new_finest_user_storage_row(
                    privileged=True
                )
            else:
                ors.persist_resident_slot_fields(entry)
                data[_norm_username(uname)] = entry
        options_updates[CONF_OWNER_USERNAMES] = owners
        global_entry[CONF_OWNER_USERNAMES] = owners
        global_dirty = True

    if "co_owner_usernames_text" in msg:
        co_owners = _parse_usernames_text(msg["co_owner_usernames_text"])
        co_owners = _normalize_usernames(
            [
                _preferred_storage_key_for_username_identifier(data, hass, u)
                or _norm_username(u)
                for u in co_owners
                if _norm_username(u)
            ]
        )
        # The owner is never also a co-owner.
        owner_now = list(
            owners
            if "owner_usernames_text" in msg
            else _owner_usernames_from_data(data, hass=hass)
        )
        old_co_owners = _co_owner_usernames_from_data(data, hass=hass)
        # The same person under the name the panel shows them by counts as
        # the stored one, and the owner under another name is still the owner.
        co_owners = await _same_people_as_stored(
            hass, data, co_owners, [*owner_now, *old_co_owners]
        )
        co_owners = [u for u in co_owners if u not in set(owner_now)]
        if set(co_owners) != set(old_co_owners) and not await _session_is_main_owner(
            hass, data, getattr(connection, "user", None)
        ):
            connection.send_error(
                msg["id"],
                "forbidden",
                "Only the owner can change who the co-owners are.",
            )
            return
        for uname in co_owners:
            entry = _get_user_entry(data, uname)
            if not isinstance(entry, dict):
                data[_norm_username(uname)] = _new_finest_user_storage_row(
                    privileged=True
                )
            else:
                ors.persist_resident_slot_fields(entry)
                data[_norm_username(uname)] = entry
        options_updates[CONF_CO_OWNER_USERNAMES] = co_owners
        global_entry[CONF_CO_OWNER_USERNAMES] = co_owners
        global_dirty = True

    if "related_entities_allowlist" in msg:
        allowlist = _normalize_related_entity_ids(msg["related_entities_allowlist"])
        global_entry[CONF_RELATED_ENTITIES_ALLOWLIST] = allowlist
        global_dirty = True

    if "related_manual_entity_ids_text" in msg:
        manual_ids = _parse_related_manual_entities_text(
            msg["related_manual_entity_ids_text"]
        )
        global_entry[CONF_RELATED_MANUAL_ENTITY_IDS] = manual_ids
        global_dirty = True

    if "related_enabled_device_ids" in msg:
        enabled_device_ids = _normalize_related_device_ids(
            msg["related_enabled_device_ids"]
        )
        global_entry[CONF_RELATED_ENABLED_DEVICE_IDS] = enabled_device_ids
        global_dirty = True

    if "related_primary_entity_by_device_id" in msg:
        candidate_entry = dict(global_entry)
        candidate_entry[CONF_RELATED_PRIMARY_ENTITY_BY_DEVICE_ID] = (
            rdc.normalize_primary_entity_map(
                msg["related_primary_entity_by_device_id"]
            )
        )
        global_entry[CONF_RELATED_PRIMARY_ENTITY_BY_DEVICE_ID] = (
            _resolved_related_primary_entity_map(hass, candidate_entry)
        )
        global_dirty = True

    if "related_automations_excludelist" in msg:
        excludelist = _normalize_related_automation_ids(
            msg["related_automations_excludelist"]
        )
        global_entry[CONF_RELATED_AUTOMATIONS_EXCLUDELIST] = excludelist
        global_dirty = True

    if "helpers_visible_allowlist" in msg:
        helpers_allowlist = _normalize_helper_entity_ids(msg["helpers_visible_allowlist"])
        global_entry[CONF_HELPERS_VISIBLE_ALLOWLIST] = helpers_allowlist
        global_dirty = True

    if not options_updates and not global_dirty:
        connection.send_error(
            msg["id"],
            "no_changes",
            "There were no changes to save.",
        )
        return

    if options_updates:
        _update_options_fields(hass, options_updates)
    if global_dirty:
        global_entry["updated_at"] = time.time()
        data["__global__"] = global_entry
        await _persist_config_store(hass, data)
        hass.bus.async_fire(
            "finest_app_dashboard_config_updated",
            {"storage_key": "__global__"},
        )

    if owner_roles_notify_usernames:
        # Owners and co-owners stay in system-users (member_access).
        await _reconcile_member_ha_groups(hass, "owners changed")
    for uname in owner_roles_notify_usernames:
        person_id = _person_entity_id_for_username(hass, data, uname)
        if not person_id.startswith("person."):
            person_id = f"person.{_norm_username(uname)}"
        await _notify_invite_permissions_state_change(
            hass,
            person_id,
            uname,
            owner_roles_changed=True,
        )

    if sync_ha_location_name:
        await _sync_ha_core_location_name(hass, sync_ha_location_name)

    if alarm_engine_turned_on:
        # Start the plant/provision cycle now, like the add-on installs do,
        # instead of waiting for the next boot. It may restart HA (see
        # alarm_engine), so it runs after the settings are persisted.
        from . import alarm_engine as falarm

        hass.async_create_task(falarm.async_setup_alarm_engine(hass))

    data = await _load_config_store(hass)
    connection.send_result(
        msg["id"],
        {
            "status": "success",
            "integration": _integration_admin_settings_view(hass, data),
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/list_people_admin_dashboard",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_list_people_admin_dashboard(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_qr_manager(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return
    data = await _load_config_store(hass)
    global_entry = _get_global_entry(data)
    owner_person_ids_list = await _person_ids_for_usernames(
        hass, data, _owner_usernames_from_data(data, hass=hass)
    )
    co_owner_person_ids_list = await _person_ids_for_usernames(
        hass, data, _co_owner_usernames_from_data(data, hass=hass)
    )
    owner_person_ids = set(owner_person_ids_list)
    co_owner_person_ids = set(co_owner_person_ids_list)

    owners = [
        _enrich_person_admin_row(hass, data, person_entity_id=pid, role="owner")
        for pid in owner_person_ids_list
    ]
    co_owners = [
        _enrich_person_admin_row(hass, data, person_entity_id=pid, role="co_owner")
        for pid in co_owner_person_ids_list
    ]
    invitations = _iter_admin_invite_slots(
        data, hass, owner_person_ids | co_owner_person_ids
    )
    await _annotate_admin_rows_with_ha_group(hass, [*owners, *co_owners, *invitations])
    try:
        automation_notification_mutes = await _admin_automation_notification_mutes(
            hass, data
        )
    except Exception:
        _LOGGER.exception(
            "Finest: could not load which automation notifications people "
            "turned off"
        )
        automation_notification_mutes = {
            "users": [],
            "by_automation": [],
            "total_mutes": 0,
        }

    connection.send_result(
        msg["id"],
        {
            "home": {
                "label": str(global_entry.get("home_label") or "").strip(),
                "resident_location_sharing_enabled": _home_resident_location_sharing_enabled(
                    hass, data
                ),
            },
            "dashboard_template": _household_dashboard_template_from_global(global_entry),
            "dashboard_template_updated_at": _dashboard_template_last_updated(global_entry),
            "integration": {
                **_integration_admin_settings_view(hass, data),
                "alarmo_installed_separately": await _alarmo_installed_separately(hass),
            },
            "push_notification_devices": _admin_push_devices_with_quota(hass),
            "automation_notification_mutes": automation_notification_mutes,
            # Whether this panel user may change what a member may do (voice):
            # only owners and co-owners; another Home Assistant administrator
            # sees the switch but cannot save it.
            "viewer_is_owner": (
                await _authorize_owner_or_error(hass, connection, msg, username)
            )[1]
            is None,
            "owners": owners,
            "co_owners": co_owners,
            "invitations": invitations,
            # Set while Home Assistant refuses Finest's per-person groups and
            # limited members are read-only instead (member_access).
            "member_groups_problem": fmember.groups_problem(hass),
            # Who can be chosen under Who runs this home when the home has no
            # owner yet (the same people the config flow offers).
            "owner_candidates": await _owner_candidates_for_panel(hass),
            # The doors the panel's "These doors" offers: each doorbell, by
            # its ringing sensor, which is what a member's device list holds.
            "doors": [
                {"entity_id": instance.ringing_entity_id, "name": instance.name}
                for instance in fsysauto.doorbell_instances(hass).values()
                if instance.ringing_entity_id
            ],
        },
    )


async def _annotate_admin_rows_with_ha_group(hass, rows: list[dict]) -> None:
    """``ha_group`` on each People row: ``finest`` (their own group; Home
    Assistant enforces their limits), ``read_only`` (the fail-safe, or set by
    hand), ``users``, ``admin`` (only the app limits them) or ``none``; and
    ``ha_group_name``, the group's name in Home Assistant ("Finest: Jelena")."""
    try:
        users = await hass.auth.async_get_users()
    except Exception:  # noqa: BLE001 - the page still loads without it
        return
    by_id = {str(getattr(u, "id", "") or ""): u for u in users or []}
    by_login: dict[str, object] = {}
    for u in users or []:
        for cred in getattr(u, "credentials", None) or []:
            login = (getattr(cred, "data", None) or {}).get("username")
            if isinstance(login, str) and login.strip():
                by_login.setdefault(_norm_username(login), u)
    for row in rows:
        if not isinstance(row, dict):
            continue
        user = by_login.get(_norm_username(row.get("username") or ""))
        if user is None:
            state = hass.states.get(str(row.get("person_entity_id") or ""))
            uid = str(((state.attributes or {}) if state else {}).get("user_id") or "")
            user = by_id.get(uid)
        row["ha_group"] = fmember.ha_group_label(user)
        if user is not None:
            row["ha_group_name"] = fmember.ha_group_name(user)


async def _owner_candidates_for_panel(hass) -> list[dict]:
    try:
        return await async_owner_candidates(hass)
    except Exception:  # noqa: BLE001 - the rest of the page still loads
        _LOGGER.exception("Finest: could not list who can own this home")
        return []


async def _alarmo_installed_separately(hass) -> bool:
    """For the panel's alarm switch: an Alarmo Finest did not install."""
    from . import alarm_engine as falarm

    try:
        return await hass.async_add_executor_job(
            falarm.foreign_alarmo_present, falarm.installed_dir(hass)
        )
    except Exception:  # noqa: BLE001 - a panel hint, never a failed load
        return False


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/list_people_access",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_list_people_access(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_qr_manager(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return
    data = await _load_config_store(hass)
    owner_person_ids = {p.strip().lower() for p in _main_owner_person_ids(data, hass=hass)}
    out = []
    now_ts = time.time()
    usernames = sorted(
        [
            k
            for k, entry in data.items()
            if isinstance(k, str)
            and fcfg.is_user_storage_key(k)
            and isinstance(entry, dict)
            and ors.is_user_invite_storage_row(k, entry)
        ]
    )
    for slot_username in usernames:
        entry = _get_user_entry(data, slot_username)
        person_id = await _async_resolved_person_entity_id_for_storage_row(
            hass, data, slot_username, entry if isinstance(entry, dict) else None
        )
        if not person_id.startswith("person."):
            person_id = f"person.{_norm_username(slot_username)}"
        slot = _read_guest_settings_for_username(
            data, slot_username, person_id, hass=hass
        )
        slot_pid = str(slot.get("person_entity_id") or person_id).strip().lower()
        # Defensive: never expose owners as invite slots, even if a malformed
        # row accidentally carries guest/resident user_type.
        if slot_pid in owner_person_ids:
            continue
        # Of the stored row, before the line below makes it look ended.
        revision = _access_revision(slot)
        if _guest_slot_is_expired(now_ts, slot):
            slot["revoked"] = True
        out.append({**slot, "access_revision": revision})
    connection.send_result(msg["id"], {"guest_slots": out})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/list_configured_person_entity_ids",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_list_configured_person_entity_ids(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return

    data = await _load_config_store(hass)
    ids = _finest_configured_person_entity_ids(hass, data)
    connection.send_result(msg["id"], {"person_entity_ids": ids})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/create_or_prepare_guest_invite",
        vol.Required("username"): str,
        vol.Optional("display_name"): str,
        vol.Optional("invite_username"): str,
        vol.Optional("invite_kind"): str,
        # Opt in to attaching the slot to a Home Assistant login that already
        # exists, instead of answering ``username_in_use``.
        vol.Optional("link_existing_ha_user"): bool,
        # With link_existing_ha_user: also rename the linked login and its
        # person to display_name. Off unless the owner ticks it.
        vol.Optional("rename_linked_ha_user"): bool,
        vol.Optional("local_access_only"): bool,
        vol.Optional(_PEOPLE_SHOWN_KEY): [str],
        vol.Optional("permissions_mode"): str,
        vol.Optional("allowed_domains"): [str],
        vol.Optional("allowed_entity_ids"): [str],
        vol.Optional("allowed_area_ids"): [str],
        vol.Optional("is_indefinite_lifetime"): bool,
        vol.Optional("lifetime_unit"): str,
        vol.Optional("lifetime_value"): int,
        vol.Optional(_VIEW_OTHERS_KEY): bool,
        vol.Optional("show_resident_list"): bool,
        vol.Optional("show_guest_list"): bool,
        # Member feature permissions to start with (permissions.py keys, e.g.
        # the family calendar's calendar.view / calendar.edit). Owner-only,
        # like ws_permissions; gated on CAPABILITY_INVITE_FEATURE_PERMISSIONS.
        vol.Optional("feature_permissions"): {str: bool},
    }
)
@websocket_api.async_response
async def ws_create_or_prepare_invite(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_qr_manager(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return
    if "feature_permissions" in msg:
        # The QR-manager gate also admits a Home Assistant admin who is not an
        # owner; changing what a member may do is the owner's call
        # (ws_permissions uses the same gate).
        _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
        if code:
            connection.send_error(msg["id"], code, err)
            return
    data = await _load_config_store(hass)
    if _send_owner_required_if_ownerless(hass, connection, msg, data):
        return
    incoming_kind = str(msg.get("invite_kind", "guest") or "guest").strip().lower()
    if incoming_kind not in ("guest", "resident", "owner", "co_owner"):
        incoming_kind = "guest"
    role_kind = incoming_kind if incoming_kind in ("owner", "co_owner") else None
    if role_kind and not await _session_is_main_owner(
        hass, data, getattr(connection, "user", None)
    ):
        # Co-owners run the home, not its ownership (WS-INIT-B-3).
        connection.send_error(
            msg["id"],
            "forbidden",
            "Only the owner can invite an owner or co-owner.",
        )
        return
    # Owner/co-owner invites provision like residents; role lists carry privilege.
    invite_kind = "resident" if role_kind else incoming_kind
    requested_username_raw = str(msg.get("invite_username", "") or "").strip()
    raw_candidate = requested_username_raw or str(msg.get("display_name", "") or "")
    requested_username = _normalize_invite_username(raw_candidate)
    if not requested_username:
        connection.send_error(
            msg["id"],
            "invalid_invite_username",
            "A username can only contain letters, numbers, underscores, hyphens and dots.",
        )
        return
    if role_kind:
        role_code, role_message = _invite_role_refusal(
            data, hass, requested_username, role_kind
        )
        if role_code:
            connection.send_error(msg["id"], role_code, role_message)
            return
    requested_login_exists = True
    try:
        await _get_ha_user_for_username(hass, requested_username)
    except Exception:  # noqa: BLE001 - no such login: a new one is made
        requested_login_exists = False
        # Home Assistant makes a person's id from the slug of its name
        # (ana.maria -> person.ana_maria, марко -> person.marko), so a new
        # login, its row and its person all use that slug. Using the raw name
        # failed every invite with ".", "-" or a non-ASCII letter as
        # guest_person_create_failed. The display name keeps the name as typed.
        from homeassistant.util import slugify  # noqa: PLC0415

        requested_username = _norm_username(slugify(requested_username)) or requested_username
    if _login_collides_with_owner_login(data, hass, requested_username) and not (
        # The owner giving the app to a login of their own that already exists.
        requested_login_exists
        and await _session_is_main_owner(hass, data, getattr(connection, "user", None))
    ):
        connection.send_error(
            msg["id"],
            "username_in_use",
            f"Username '{requested_username}' is too close to the login of "
            "this home's owner or a co-owner. Choose another username.",
        )
        return
    slot_storage_key = requested_username
    person_id = f"person.{slot_storage_key}"
    slot = _normalize_guest_slot(person_id, None)
    if role_kind:
        # Privileged household roles: full device access, no invite expiry by default.
        slot["user_type"] = "resident"
        slot["permissions_mode"] = "all"
        slot["is_indefinite_lifetime"] = True
        if "local_access_only" not in msg:
            slot["local_access_only"] = False
        slot["show_resident_list"] = True
        slot["show_guest_list"] = True
    # If the requested login already maps to an existing invite slot person,
    # reuse that slot instead of creating a duplicate keyed by display name.
    requested_user = None
    try:
        requested_user = await _get_ha_user_for_username(hass, requested_username)
        requested_person_id = await _resolve_person_entity_for_session_user(hass, requested_user)
    except Exception:
        requested_person_id = ""
    reused_existing_slot = False
    if requested_person_id and requested_person_id.startswith("person."):
        existing_key = _find_slot_storage_key_by_person_entity_id(data, requested_person_id)
        if existing_key:
            slot_storage_key = existing_key
            person_id = requested_person_id
            slot = _read_guest_settings_for_username(data, slot_storage_key, person_id)
            reused_existing_slot = True
            _LOGGER.debug(
                "Invite slot create_or_prepare: reusing existing slot=%s for requested_username=%s",
                person_id,
                requested_username,
            )
    if not reused_existing_slot:
        # person.<name> may already be someone else's: the owner's person when
        # their login differs from it (login filip.p, person.filip). The new
        # row stored that person id, and the invitee resolved as the owner in
        # every owner-gated command (LEADS-INTEGRATION-6).
        person_state = hass.states.get(person_id)
        person_user_id = str(
            ((person_state.attributes or {}) if person_state else {}).get("user_id") or ""
        ).strip()
        other_row = _find_slot_storage_key_by_person_entity_id(data, person_id)
        requested_user_id = str(getattr(requested_user, "id", "") or "")
        if (person_user_id and person_user_id != requested_user_id) or (
            other_row and _norm_username(other_row) != _norm_username(slot_storage_key)
        ):
            connection.send_error(
                msg["id"],
                "person_in_use",
                f"{person_id} already belongs to someone in this home. Choose "
                "another username.",
            )
            return
    left_over = _get_user_entry(data, slot_storage_key)
    if (
        not reused_existing_slot
        and requested_user is None
        and isinstance(left_over, dict)
        and left_over.get("revoked")
    ):
        # Somebody whose access ended and whose login is gone, as a restored
        # backup brings back: nothing signs in with this row. The new invite
        # takes it over, without the old passkeys.
        pkauth.clear_passkeys(left_over)
        pkauth.set_enrollment_tickets(left_over, [])
    elif (
        not reused_existing_slot
        and left_over is not None
        and slot_storage_key == requested_username
    ):
        connection.send_error(
            msg["id"],
            "username_in_use",
            f"Username '{slot_storage_key}' is already in use.",
        )
        return
    if requested_user is not None and not reused_existing_slot:
        # An existing HA login owns this username and no invite slot maps to it.
        # Adopting it is a real intent ("give my own account the app", "re-attach
        # a user a failed delete left behind") but it is never the default: the
        # caller has to say so, because silently binding an invite to an account
        # somebody else set up would hand out household access on a name
        # collision.
        if bool(msg.get("link_existing_ha_user", False)):
            block_code, block_msg = _ha_user_slot_block_reason(
                requested_user, invite_kind, getattr(connection, "user", None)
            )
            if block_code:
                connection.send_error(msg["id"], block_code, block_msg)
                return
            payload, err_code, err_message = await _adopt_ha_user_into_slot(
                hass,
                data,
                msg,
                requested_user,
                ha_username=requested_username,
                actor_username=username,
                actor_user=getattr(connection, "user", None),
                invite_kind=invite_kind,
                role_kind=role_kind,
            )
            if err_code:
                connection.send_error(msg["id"], err_code, err_message)
                return
            # The adopted login may already hold an open calendar
            # subscription or a voice status (an HA admin with no slot passes
            # the checks).
            _notify_feature_permissions_changed(hass, msg, requested_username)
            connection.send_result(msg["id"], payload)
            return
        connection.send_error(
            msg["id"],
            "username_in_use",
            f"Username '{requested_username}' is already in use. You can link "
            "the invitation to that existing login instead.",
        )
        return
    if not reused_existing_slot and not role_kind and "local_access_only" not in msg:
        # "Only at home" defaults: on for guests, off for residents (owners
        # and co-owners are off above).
        slot["local_access_only"] = invite_kind == "guest"
    if not reused_existing_slot and not role_kind and "permissions_mode" not in msg:
        # "Everything" defaults: residents control every device, a guest
        # starts limited (nothing until the owner chooses). Owners and
        # co-owners are "all" above. Stored rows without the field stay "all".
        slot["permissions_mode"] = "scoped" if invite_kind == "guest" else "all"
    for key in (
        "display_name",
        "local_access_only",
        "permissions_mode",
        "allowed_domains",
        "allowed_entity_ids",
        "allowed_area_ids",
        "is_indefinite_lifetime",
        "lifetime_unit",
        "lifetime_value",
        "show_resident_list",
        "show_guest_list",
    ):
        if key in msg:
            slot[key] = msg[key]
    if "invite_kind" in msg:
        raw_kind = str(msg.get("invite_kind") or "").strip().lower()
        if raw_kind in ("owner", "co_owner"):
            slot["user_type"] = "resident"
        elif raw_kind in ("guest", "resident"):
            slot["user_type"] = raw_kind
        else:
            slot["user_type"] = invite_kind
    elif role_kind:
        slot["user_type"] = "resident"
    else:
        slot["user_type"] = invite_kind
    if str(slot.get("user_type") or invite_kind or "guest").strip().lower() == "guest":
        _apply_people_shown_from_msg(slot, msg)
    slot["invited_by"] = str(username).strip()
    inviter_pid = await _resolve_person_entity_for_session_user(
        hass, getattr(connection, "user", None)
    )
    if inviter_pid:
        slot["invited_by_person_entity_id"] = inviter_pid
    invite_kind = str(slot.get("user_type", invite_kind) or invite_kind).strip().lower()
    slot["username"] = slot_storage_key
    view_default = None
    if _VIEW_OTHERS_KEY not in msg:
        ut = str(slot.get("user_type", invite_kind) or "guest").strip().lower()
        view_default = ut == "resident"
    _apply_view_others_from_msg(slot, msg, default_if_missing=view_default)
    _apply_invite_feature_permissions(slot, msg)
    slot = _normalize_guest_slot(person_id, slot, data=data, hass=hass)
    if _slot_is_resident(slot):
        slot["is_indefinite_lifetime"] = True
    slot["expires_at"] = _expiry_for_slot(time.time(), slot)
    slot["revoked"] = False
    slot["updated_at"] = time.time()
    display_name = str(slot.get("display_name", "") or "").strip()
    if display_name:
        if _invite_display_name_in_use(data, display_name, exclude_person_entity_id=person_id):
            connection.send_error(
                msg["id"],
                "duplicate_display_name",
                f"A user named '{display_name}' already exists.",
            )
            return
    auth_username = slot.get("username") or _derived_slot_username(person_id) or slot_storage_key
    guest_user, create_err, created_now = await _ensure_guest_user_exists(
        hass,
        auth_username,
        str(slot.get("display_name", "") or auth_username),
        bool(slot.get("local_access_only", True)),
        allow_existing=False,
    )
    if create_err:
        connection.send_error(
            msg["id"],
            "guest_user_create_failed",
            f"Could not create the guest's Home Assistant user for {person_id}: "
            f"{create_err}",
        )
        return
    try:
        verified_user = await _get_ha_user_for_guest_slot(hass, person_id, auth_username)
    except Exception as e:
        connection.send_error(
            msg["id"],
            "guest_user_create_failed",
            f"Created the guest's Home Assistant user for {person_id}, but could "
            f"not find it afterwards: {e}",
        )
        return
    warnings = []
    ok_local, local_err = await _set_user_local_access_only(
        hass, verified_user, bool(slot.get("local_access_only", False))
    )
    if not ok_local:
        warnings.append(
            f"failed_to_update_local_access_only({local_err or 'unknown_error'})"
        )
    display_name = str(slot.get("display_name", "") or "").strip()
    if display_name:
        ok_name, name_err = await _set_user_name(hass, verified_user, display_name)
        if not ok_name:
            warnings.append(f"failed_to_update_user_name({name_err or 'unknown_error'})")
        ok_person_name, person_name_err = await _set_person_name(
            hass,
            person_id,
            display_name,
            user_id=str(getattr(verified_user, "id", "") or ""),
        )
        if not ok_person_name:
            warnings.append(
                f"failed_to_update_person_name({person_name_err or 'unknown_error'})"
            )
    ok_person, person_err = await _ensure_guest_person_entity(
        hass, person_id, slot_storage_key, verified_user
    )
    if not ok_person:
        if created_now:
            provider = await _get_local_provider(hass)
            if provider is not None:
                await _cleanup_failed_guest_creation(hass, provider, auth_username, verified_user)
        connection.send_error(
            msg["id"],
            "guest_person_create_failed",
            f"Could not create or link the person {person_id}: {person_err}",
        )
        return
    _materialize_invite_slot_row(data, slot_storage_key)
    if not _write_guest_settings_for_username(data, slot_storage_key, slot):
        connection.send_error(
            msg["id"],
            "storage_failed",
            "Could not save the invitation.",
        )
        return
    entry = _get_user_entry(data, slot_storage_key)
    if not isinstance(entry, dict):
        connection.send_error(
            msg["id"],
            "storage_failed",
            "Could not save the invitation.",
        )
        return
    entry["user_type"] = invite_kind
    if created_now or not entry.get("ha_login_origin"):
        # Finest made this login (or a slot it reuses never said otherwise).
        entry["ha_login_origin"] = "finest"
    data[_norm_username(slot_storage_key)] = entry
    if role_kind:
        _assign_invite_owner_role(
            hass, data, slot_storage_key, role=role_kind
        )
    await _persist_config_store(hass, data)
    ha_group_status = await _sync_member_ha_group(
        hass, data, slot_storage_key, user=verified_user
    )
    _notify_feature_permissions_changed(hass, msg, slot_storage_key)
    await _notify_invite_permissions_state_change(
        hass,
        person_id,
        auth_username,
        account_on_hold=bool(slot.get("account_on_hold", False)),
        owner_roles_changed=bool(role_kind),
    )
    connection.send_result(
        msg["id"],
        {
            "status": "success",
            "guest_slot": slot,
            "warnings": warnings,
            "role": role_kind or invite_kind,
            "ha_group": ha_group_status,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/upsert_person_access",
        vol.Required("username"): str,
        vol.Required("person_entity_id"): str,
        vol.Optional("display_name"): str,
        vol.Optional("invite_kind"): str,
        vol.Optional("local_access_only"): bool,
        vol.Optional(_PEOPLE_SHOWN_KEY): [str],
        vol.Optional("permissions_mode"): str,
        vol.Optional("allowed_domains"): [str],
        vol.Optional("allowed_entity_ids"): [str],
        vol.Optional("allowed_area_ids"): [str],
        vol.Optional("is_indefinite_lifetime"): bool,
        vol.Optional("lifetime_unit"): str,
        vol.Optional("lifetime_value"): int,
        vol.Optional(_VIEW_OTHERS_KEY): bool,
        vol.Optional("show_resident_list"): bool,
        vol.Optional("show_guest_list"): bool,
        vol.Optional("profile_only"): bool,
        # Member feature permissions to merge (permissions.py keys; the
        # panel's Change access sends voice). Owner-only, like the invite;
        # gated on CAPABILITY_VOICE_PERMISSION.
        vol.Optional("feature_permissions"): {str: bool},
        # Gated on CAPABILITY_ACCESS_REVISION. ``access_revision`` is the one
        # the form was opened on. ``extend_access`` says whether the owner set
        # an end date in this save: without it the lifetime fields are ignored.
        vol.Optional("access_revision"): str,
        vol.Optional("extend_access"): bool,
    }
)
@websocket_api.async_response
async def ws_upsert_person_access(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_qr_manager(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return
    if "feature_permissions" in msg:
        # Same rule as the invite: the QR-manager gate admits a Home Assistant
        # admin who is not an owner; what a member may do is the owner's call.
        _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
        if code:
            connection.send_error(msg["id"], code, err)
            return
    person_id = str(msg["person_entity_id"]).strip().lower()
    if not person_id.startswith("person."):
        connection.send_error(msg["id"], "invalid_person", "Choose a person.")
        return
    data = await _load_config_store(hass)
    actor_user = getattr(connection, "user", None)
    if bool(msg.get("profile_only", False)):
        if actor_user is None:
            connection.send_error(
                msg["id"],
                "user_not_found",
                "You are not signed in.",
            )
            return
        if not await _person_id_is_session_self(
            hass, data, actor_user, person_id
        ):
            connection.send_error(
                msg["id"],
                "forbidden",
                "Profile edits are only allowed for your own owner account.",
            )
            return
        if not _session_is_configured_owner_or_co_owner(
            data, actor_user, hass=hass
        ):
            connection.send_error(
                msg["id"],
                "forbidden",
                "Only owners can edit their display name.",
            )
            return
        await _apply_owner_profile_display_name(
            hass,
            data,
            # `store` was never defined here: every owner profile edit raised
            # NameError (the app sends profile_only).
            hass.data.get(DOMAIN, {}).get("config_store"),
            connection,
            msg,
            person_id=person_id,
            actor_user=actor_user,
        )
        return
    actor_person_id = await _resolve_person_entity_for_session_user(hass, actor_user)
    # Judged by the row this lands on, not by the id as sent: person.<owner
    # login> is an alias of the owner's row whatever their person is (SEC-50).
    target_is_owner, target_is_co_owner = _target_owner_roles(hass, data, person_id)
    if target_is_owner and (
        not actor_person_id
        or actor_person_id.lower() != person_id.lower()
        or not await _session_is_main_owner(hass, data, actor_user)
    ):
        connection.send_error(
            msg["id"],
            "forbidden",
            "Owners cannot change another owner's permissions.",
        )
        return
    if target_is_co_owner:
        if not await _session_is_main_owner(hass, data, actor_user):
            connection.send_error(
                msg["id"],
                "forbidden",
                "Only the owner can edit co-owner permissions.",
            )
            return
    # Prefer persisted slot key for this person when present.
    slot_storage_key = _find_slot_storage_key_by_person_entity_id(data, person_id)
    if not slot_storage_key:
        slot_storage_key = _derived_slot_username(person_id)
    # Changing someone already in still works; giving a new person access waits
    # for the home's owner, like every other way in.
    if not isinstance(
        data.get(_norm_username(slot_storage_key)), dict
    ) and _send_owner_required_if_ownerless(hass, connection, msg, data):
        return
    is_new_row = not isinstance(data.get(_norm_username(slot_storage_key)), dict)
    # "Only at home" and an end date reach the Home Assistant login itself, and
    # an expired one is switched off a week later (SEC-52, SEC-75).
    code, err = await _ha_admin_target_refusal(
        hass, connection, person_id, slot_storage_key
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    slot = _read_guest_settings_for_username(data, slot_storage_key, person_id, hass=hass)
    if (
        not is_new_row
        and "access_revision" in msg
        and msg["access_revision"] != _access_revision(slot)
    ):
        connection.send_error(
            msg["id"],
            "access_changed",
            "This person's access was changed meanwhile. Open it again to see "
            "how it is now, then make your change.",
        )
        return
    stored_expires_at = slot.get("expires_at")
    stored_lifetime = tuple(slot.get(key) for key in _LIFETIME_KEYS)
    stored_expired = _guest_slot_is_expired(time.time(), slot) or (
        slot.get("hold_reason") == "invitation_expired"
    )
    current_user_type = str(slot.get("user_type", "guest") or "guest").strip().lower()
    if is_new_row and "local_access_only" not in msg:
        # A new row here is always a guest: "Only at home" starts on.
        slot["local_access_only"] = current_user_type == "guest"
    for key in (
        "display_name",
        "local_access_only",
        "permissions_mode",
        "allowed_domains",
        "allowed_entity_ids",
        "allowed_area_ids",
        "show_resident_list",
        "show_guest_list",
    ):
        if key in msg:
            slot[key] = msg[key]
    # Whose stay is it? Taking a room away from a seven-day guest on day six
    # gave them seven more days, and renaming one whose stay was over let them
    # back in (SEC-83). An app from before ``extend_access`` always sends the
    # lifetime: the same one again is no change, except for a stay that is
    # over, where it cannot be told from its "Extend access".
    sent_lifetime = any(key in msg for key in _LIFETIME_KEYS)
    same_lifetime = (
        tuple(msg.get(key, was) for key, was in zip(_LIFETIME_KEYS, stored_lifetime))
        == stored_lifetime
    )
    extends = is_new_row or (
        sent_lifetime
        and msg.get("extend_access", stored_expired or not same_lifetime)
    )
    if extends:
        for key in _LIFETIME_KEYS:
            if key in msg:
                slot[key] = msg[key]
    if current_user_type == "guest":
        _apply_people_shown_from_msg(slot, msg)
    _apply_view_others_from_msg(slot, msg)
    _apply_invite_feature_permissions(slot, msg)
    if "invite_kind" in msg:
        requested_user_type = str(msg.get("invite_kind", "") or "").strip().lower()
        if requested_user_type and requested_user_type != current_user_type:
            connection.send_error(
                msg["id"],
                "user_type_locked",
                "User type can only be set when creating an invitation.",
            )
            return
    slot = _normalize_guest_slot(person_id, slot, data=data, hass=hass)
    if _slot_is_resident(slot):
        slot["is_indefinite_lifetime"] = True
    new_expires_at = (
        _expiry_for_slot(time.time(), slot)
        if extends or _slot_is_resident(slot)
        else stored_expires_at
    )
    slot["expires_at"] = new_expires_at
    slot["updated_at"] = time.time()
    # When an owner extends an expired invitation, clear the expiry hold state.
    was_expiry_hold = (extends or _slot_is_resident(slot)) and (
        slot.get("hold_reason") == "invitation_expired"
    )
    now_ts_upsert = time.time()
    new_exp_float = float(new_expires_at) if new_expires_at is not None else None
    access_newly_restored = was_expiry_hold and (
        new_expires_at is None or (new_exp_float is not None and new_exp_float > now_ts_upsert)
    )
    # Somebody whose access an owner ended stays ended: saving a name marked
    # them active while their login was off.
    if is_new_row or access_newly_restored:
        slot["revoked"] = False
    if access_newly_restored:
        slot["hold_reason"] = ""
        slot["expiry_hold_started_at"] = 0.0
        slot["account_on_hold"] = False
    slot = _normalize_guest_slot(person_id, slot, data=data, hass=hass)
    display_name = str(slot.get("display_name", "") or "").strip()
    invite_kind = str(slot.get("user_type", "guest") or "guest").strip().lower()
    if display_name:
        if _invite_display_name_in_use(data, display_name, exclude_person_entity_id=person_id):
            connection.send_error(
                msg["id"],
                "duplicate_display_name",
                f"A user named '{display_name}' already exists.",
            )
            return

    auth_username = slot.get("username") or slot_storage_key
    warnings = []
    user = None
    # Change access renames only a login Finest made. One it was given (an
    # existing Home Assistant login linked to the app) keeps the name its
    # owner chose; Finest shows its own display name either way.
    _origin_entry = _get_user_entry(data, slot_storage_key)
    _origin_user = None
    try:
        _origin_user = await _get_ha_user_for_guest_slot(hass, person_id, auth_username)
    except Exception:  # noqa: BLE001 - a missing login is created below as Finest's
        _origin_user = None
    rename_in_ha = (
        fhachanges.login_origin(
            _origin_entry if isinstance(_origin_entry, dict) else None, _origin_user
        )
        == "finest"
    )
    _LOGGER.debug(
        "Guest slot upsert: slot=%s username=%s local_access_only=%s permissions_mode=%s",
        person_id,
        auth_username,
        bool(slot.get("local_access_only", False)),
        slot.get("permissions_mode"),
    )
    if auth_username:
        user = None
        try:
            user = await _get_ha_user_for_guest_slot(hass, person_id, auth_username)
            _LOGGER.debug(
                "Guest slot upsert: resolved user for slot=%s username=%s (%s)",
                person_id,
                auth_username,
                _describe_user_for_log(user),
            )
        except Exception:
            invite_kind = str(slot.get("user_type", "guest") or "guest").strip().lower()
            if invite_kind in ("guest", "resident"):
                user, create_err, _created_now = await _ensure_guest_user_exists(
                    hass,
                    auth_username,
                    str(slot.get("display_name", "") or auth_username),
                    bool(slot.get("local_access_only", False)),
                )
                if user is None:
                    warnings.append(f"guest_user_not_found({create_err or 'unknown_error'})")
                    _LOGGER.error(
                        "Finest: could not find or create the Home Assistant "
                        "user for %s (%s) (details: %s)",
                        person_id,
                        auth_username,
                        create_err,
                    )
                else:
                    _LOGGER.debug(
                        "Guest slot upsert: created/resolved user for slot=%s username=%s (%s)",
                        person_id,
                        auth_username,
                        _describe_user_for_log(user),
                    )
            else:
                warnings.append("person_user_not_found")
        if user is not None:
            ok_local, local_err = await _set_user_local_access_only(
                hass, user, bool(slot.get("local_access_only", False))
            )
            if not ok_local:
                warnings.append(
                    f"failed_to_update_local_access_only({local_err or 'unknown_error'})"
                )
                _LOGGER.warning(
                    "Finest: could not change home-network-only sign-in for %s "
                    "(%s): %s",
                    person_id,
                    auth_username,
                    local_err,
                )
            else:
                _LOGGER.debug(
                    "Guest slot upsert: applied local_only=%s slot=%s username=%s",
                    bool(slot.get("local_access_only", False)),
                    person_id,
                    auth_username,
                )
            if display_name and rename_in_ha:
                ok_name, name_err = await _set_user_name(hass, user, display_name)
                if not ok_name:
                    warnings.append(f"failed_to_update_user_name({name_err or 'unknown_error'})")

    if display_name and rename_in_ha:
        linked_user_id = str(getattr(user, "id", "") or "") if user is not None else None
        ok_person_name, person_name_err = await _set_person_name(
            hass,
            person_id,
            display_name,
            user_id=linked_user_id,
        )
        if not ok_person_name:
            warnings.append(
                f"failed_to_update_person_name({person_name_err or 'unknown_error'})"
            )

    if access_newly_restored and user is not None:
        await _set_user_enabled(hass, user, True)

    _materialize_invite_slot_row(data, slot_storage_key)
    if not _write_guest_settings_for_username(data, slot_storage_key, slot):
        connection.send_error(
            msg["id"],
            "storage_failed",
            "Could not save the invitation.",
        )
        return
    entry = _get_user_entry(data, slot_storage_key)
    if not isinstance(entry, dict):
        connection.send_error(
            msg["id"],
            "storage_failed",
            "Could not save the invitation.",
        )
        return
    entry["user_type"] = str(slot.get("user_type", "guest") or "guest").strip().lower()
    data[_norm_username(slot_storage_key)] = entry
    await _persist_config_store(hass, data)
    ha_group_status = await _sync_member_ha_group(
        hass, data, slot_storage_key, user=user
    )
    _notify_feature_permissions_changed(hass, msg, slot_storage_key)
    await _notify_invite_permissions_state_change(
        hass, person_id, auth_username,
        access_restored=access_newly_restored,
    )
    connection.send_result(
        msg["id"],
        {
            "status": "success",
            "guest_slot": {
                **slot,
                # Of the row as it is read back, which is what the next save meets.
                "access_revision": _access_revision(
                    _read_guest_settings_for_username(
                        data, slot_storage_key, person_id, hass=hass
                    )
                ),
            },
            "warnings": warnings,
            "ha_group": ha_group_status,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/set_person_picture",
        vol.Required("username"): str,
        vol.Required("person_entity_id"): str,
        vol.Optional("picture"): str,
        vol.Optional("clear"): bool,
    }
)
@websocket_api.async_response
async def ws_set_person_picture(hass, connection, msg):
    username = msg["username"]
    person_id = str(msg["person_entity_id"]).strip().lower()
    if not person_id.startswith("person."):
        connection.send_error(msg["id"], "invalid_person", "Choose a person.")
        return

    ws_user = getattr(connection, "user", None)
    if ws_user is None:
        connection.send_error(
            msg["id"], "user_not_found", "You are not signed in.",
        )
        return

    data = await _load_config_store(hass)
    person_norm = person_id.strip().lower()
    is_self = await _person_id_is_session_self(hass, data, ws_user, person_id)

    if is_self:
        if not await _session_may_set_own_profile_picture(hass, data, ws_user, username):
            connection.send_error(
                msg["id"],
                "forbidden",
                "Profile photo can only be updated for your own account.",
            )
            return
    else:
        _, code, err = await _authorize_qr_manager(hass, connection, msg, username)
        if code:
            connection.send_error(msg["id"], code, err)
            return
        target_is_owner, target_is_co_owner = _target_owner_roles(hass, data, person_id)
        if target_is_owner or target_is_co_owner:
            if target_is_owner:
                connection.send_error(
                    msg["id"],
                    "forbidden",
                    "Owners cannot edit other owner profile photos.",
                )
                return
            if not await _session_is_main_owner(hass, data, ws_user):
                connection.send_error(
                    msg["id"],
                    "forbidden",
                    "Only the owner can edit co-owner profile photos.",
                )
                return

    clear = bool(msg.get("clear", False))
    picture = None if clear else _normalize_person_picture_path(msg.get("picture"))
    if not clear and not picture:
        connection.send_error(
            msg["id"],
            "invalid_picture",
            "Choose a picture.",
        )
        return

    ok, err_msg = await _set_person_picture(hass, person_id, picture)
    if not ok:
        connection.send_error(
            msg["id"],
            "picture_update_failed",
            err_msg or "Could not update the picture.",
        )
        return

    connection.send_result(
        msg["id"],
        {
            "status": "success",
            "person_entity_id": person_norm,
            "picture": picture or "",
        },
    )


# QR codes carry the home's local and remote address. Either is enough: a
# code with only the local one works on the home Wi-Fi (the panel says so via
# ``home_wifi_only``). Only a home with neither is refused.
HOME_ENDPOINTS_UNRESOLVED_TEXT = (
    "Home Assistant has no address to put in the code. Set its local address "
    "under Settings, System, Network."
)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/generate_invite_qr",
        vol.Required("username"): str,
        vol.Required("person_entity_id"): str,
        vol.Optional("regenerate"): bool,
    }
)
@websocket_api.async_response
async def ws_generate_invite_qr(hass, connection, msg):
    step = "start"
    try:
        username = msg["username"]
        _, code, err = await _authorize_qr_manager(hass, connection, msg, username)
        if code:
            connection.send_error(msg["id"], code, err)
            return
        person_id = str(msg["person_entity_id"]).strip().lower()
        if not person_id.startswith("person."):
            connection.send_error(msg["id"], "invalid_person", "Choose a person.")
            return

        step = "load_slot"
        data = await _load_config_store(hass)
        if _send_owner_required_if_ownerless(hass, connection, msg, data):
            return
        code, err = await _authorize_owner_target_or_error(
            hass, data, connection, person_id=person_id
        )
        if code:
            connection.send_error(msg["id"], code, err)
            return
        local_url, remote_url, url_meta = _resolve_qr_urls(hass)
        if not local_url and not remote_url:
            connection.send_error(
                msg["id"],
                "home_endpoints_unresolved",
                HOME_ENDPOINTS_UNRESOLVED_TEXT,
            )
            return
        _LOGGER.debug(
            "Guest QR: start owner=%s slot=%s effective_local=%s effective_remote=%s meta=%s",
            username,
            person_id,
            bool(local_url),
            bool(remote_url),
            url_meta,
        )
        # By person, as every other command finds it. Using the person's name
        # made a second row for a linked login called something else, and the
        # code could never sign them in, or signed them in as the member whose
        # login that name is (SEC-74).
        slot_storage_key = _find_slot_storage_key_by_person_entity_id(
            data, person_id, hass=hass
        ) or _derived_slot_username(person_id)
        slot = _read_guest_settings_for_username(data, slot_storage_key, person_id)
        if slot.get("revoked") or _guest_slot_is_expired(time.time(), slot):
            connection.send_error(
                msg["id"],
                "access_ended",
                "This person's access has ended. Give it back first.",
            )
            return
        auth_username = slot.get("username") or slot_storage_key
        if not auth_username:
            connection.send_error(msg["id"], "invalid_slot_username", "Could not work out a username for this invitation.")
            return
        _LOGGER.debug(
            "Guest QR: loaded slot=%s username=%s display_name=%s local_access_only=%s",
            person_id,
            auth_username,
            slot.get("display_name"),
            bool(slot.get("local_access_only", False)),
        )

        step = "provider"
        provider = await _get_local_provider(hass)
        if not provider:
            connection.send_error(msg["id"], "provider_not_found", "Home Assistant's username and password sign-in is not available.")
            return

        step = "resolve_user"
        try:
            user = await _get_ha_user_for_guest_slot(hass, person_id, auth_username)
            _LOGGER.debug(
                "Guest QR: resolved existing user slot=%s username=%s (%s)",
                person_id,
                auth_username,
                _describe_user_for_log(user),
            )
        except Exception as e:
            connection.send_error(msg["id"], "user_not_found", str(e))
            return
        refusal_code, refusal_msg = _admin_login_refusal(
            user, getattr(connection, "user", None)
        )
        if refusal_code:
            connection.send_error(msg["id"], refusal_code, refusal_msg)
            return
        if _ha_user_is_privileged(user) and not isinstance(
            _get_user_entry(data, slot_storage_key), dict
        ):
            # An administrator's login gets a slot through the adopt path
            # (link_existing_ha_user on an invite), never a guest row made up
            # here.
            connection.send_error(
                msg["id"],
                "slot_not_found",
                f"There is no invitation for {person_id}.",
            )
            return

        step = "ensure_person"
        ok_person, person_err = await _ensure_guest_person_entity(hass, person_id, slot_storage_key, user)
        if not ok_person:
            connection.send_error(
                msg["id"],
                "guest_person_create_failed",
                f"Could not create or link the person {person_id}: {person_err}",
            )
            return

        step = "ensure_local_user"
        # Ensure HA local credentials exist for HA UI / token minting, but do not
        # rotate passwords into the QR (passkey enrollment tickets only).
        temp_password = _guest_invite_password()
        creds, cred_err = await _ensure_local_credentials_for_username(
            provider, auth_username, temp_password
        )
        if creds is None:
            _LOGGER.error(
                "Finest: could not set up a password sign-in for %s (%s) "
                "(details: %s)",
                person_id,
                auth_username,
                cred_err,
            )
            connection.send_error(
                msg["id"],
                "password_change_failed",
                cred_err or f"Could not set up sign-in for {auth_username}.",
            )
            return
        _LOGGER.debug(
            "Guest QR: local credentials ready slot=%s username=%s (%s)",
            person_id,
            auth_username,
            _describe_credentials_for_log(creds),
        )

        step = "save_slot"
        slot["username"] = auth_username
        # A code is for another phone, not another stay: the end date the owner
        # set stands.
        if slot.get("expires_at") is None:
            slot["expires_at"] = _expiry_for_slot(time.time(), slot)
        slot["updated_at"] = time.time()
        _materialize_invite_slot_row(data, slot_storage_key)
        if not _write_guest_settings_for_username(data, slot_storage_key, slot):
            connection.send_error(
                msg["id"],
                "storage_failed",
                "Could not save the invitation.",
            )
            return
        user_entry = _get_user_entry(data, slot_storage_key)
        if not isinstance(user_entry, dict):
            connection.send_error(
                msg["id"],
                "storage_failed",
                "Could not save the invitation.",
            )
            return
        user_entry["user_type"] = str(slot.get("user_type", "guest") or "guest").strip().lower()
        user_entry["updated_at"] = time.time()
        data[_norm_username(slot_storage_key)] = user_entry
        await _persist_config_store(hass, data)

        step = "qr_security"
        # Fixed invite QR policy: single use, 15-minute validity (not client-configurable).
        qr_max_uses = qr_payload.INVITE_QR_MAX_USES
        pin = qr_payload.generate_invite_pin()
        now_ts = time.time()
        slot["qr_max_uses"] = qr_max_uses
        slot["qr_uses_remaining"] = qr_max_uses
        slot["qr_expires_at"] = qr_payload.compute_qr_expires_at(now_ts, slot)
        salt_b64 = qr_payload.new_pin_salt()
        salt_bytes = base64.b64decode(salt_b64.encode("ascii"))
        slot["qr_pin_salt"] = salt_b64
        slot["qr_pin_verifier"] = qr_payload.hash_pin(pin, salt_bytes)
        if not _write_guest_settings_for_username(data, slot_storage_key, slot):
            connection.send_error(
                msg["id"],
                "storage_failed",
                "Could not save the QR code settings.",
            )
            return
        # Mint passkey enrollment ticket on the user entry (not password-in-QR).
        user_entry = _get_user_entry(data, slot_storage_key)
        enrollment_token = pkauth.mint_enrollment_ticket(
            user_entry,
            uses=qr_max_uses,
            valid_seconds=qr_payload.INVITE_QR_VALID_SECONDS,
            now=now_ts,
        )
        data[_norm_username(slot_storage_key)] = user_entry
        await _persist_config_store(hass, data)

        step = "emit_and_reply"
        payload = qr_payload.build_invite_qr_payload(
            local_url, remote_url, auth_username, enrollment_token, pin
        )
        qr_text = qr_payload.payload_to_qr_text(payload)
        qr_png_base64 = qr_payload.encode_qr_png_base64(qr_text)
        connection.send_result(
            msg["id"],
            {
                "status": "success",
                "guest_slot": slot,
                "qr_payload": payload,
                "qr_text": qr_text,
                "qr_png_base64": qr_png_base64,
                "qr_pin": qr_payload.format_invite_pin(pin),
                "qr_expires_at": slot.get("qr_expires_at"),
                "qr_max_uses": qr_max_uses,
                "home_wifi_only": not remote_url,
            },
        )
        # Non-destructive by default: existing passkeys/sessions stay valid.
        # Use finest_app/reset_passkey_access to kick devices.
    except Exception as e:
        _LOGGER.exception("Finest: could not create the invitation QR code (%s)", step)
        connection.send_error(
            msg["id"],
            "qr_flow_failed",
            f"Could not create the invitation QR code ({step}): {e}",
        )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/device_statement",
        vol.Required("username"): str,
        vol.Required("install_id"): str,
    }
)
@websocket_api.async_response
async def ws_device_statement(hass, connection, msg):
    """A statement the app presents to the account service to become a device
    of this home (POST /api/v1/devices). Signed by the home key; the member is
    the signed-in HA username, never a value the client chooses.

    ``install_mode`` tells the app what to send with it: the phone's own name
    only for a Finest installation (``appliance``), only its model for an own
    home. The account service keeps names for appliances only either way."""
    username = str(msg.get("username") or "").strip()
    ws_user = getattr(connection, "user", None)
    if ws_user is None or not await _ws_session_claims_username(hass, ws_user, username):
        connection.send_error(msg["id"], "forbidden", "This request is for a different account than the one signed in.")
        return
    install_id = str(msg.get("install_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", install_id):
        connection.send_error(msg["id"], "invalid_install_id", "This device's ID is not valid.")
        return
    identity = await fhomeid.async_load(hass)
    if not fhomeid.is_registered(identity):
        connection.send_error(
            msg["id"],
            "home_not_registered",
            "This home is not connected to Finest yet. "
            "Finest keeps trying automatically.",
        )
        return
    connection.send_result(
        msg["id"],
        {
            "statement": fhomeid.device_statement(
                identity,
                install_id,
                _norm_username(username),
                await fhomeid.async_instance_id(hass),
            ),
            "home_id": fhomeid.home_id(identity),
            "api_url": fhomeid.api_url(identity),
            "install_mode": finstall.mode(hass),
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/link_statement",
        vol.Optional("username"): str,
    }
)
@websocket_api.async_response
async def ws_link_statement(hass, connection, msg):
    """The owner's claim on this home (POST /api/v1/homes/link), issued to an
    owner session after the owner QR sign-in. Ten minutes, like every statement.

    Not for a co-owner: the account service moves the home to the account that
    presents it, and its phones follow that account's plan (the owner,
    2026-12-13; SEC-66 keeps the connection code from them for the same reason)."""
    if not await fstatscloud._caller_runs_the_home(hass, connection):
        connection.send_error(
            msg["id"],
            "not_owner",
            "Only the home's owner can connect it to a Finest account.",
        )
        return
    identity = await fhomeid.async_load(hass)
    if not fhomeid.is_registered(identity):
        connection.send_error(
            msg["id"],
            "home_not_registered",
            "This home is not connected to Finest yet. "
            "Finest keeps trying automatically.",
        )
        return
    connection.send_result(
        msg["id"],
        {
            "statement": fhomeid.link_statement(
                identity, await fhomeid.async_instance_id(hass)
            ),
            "home_id": fhomeid.home_id(identity),
            "api_url": fhomeid.api_url(identity),
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/get_home_identity",
        vol.Optional("username"): str,
    }
)
@websocket_api.async_response
async def ws_get_home_identity(hass, connection, msg):
    """Registration state for the panel: never the private key."""
    username = str(msg.get("username") or "").strip()
    _, code, err = await _authorize_qr_manager(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return
    await fhomeid.async_load(hass)
    connection.send_result(
        msg["id"],
        {**fhomeid.state(hass), "install_mode": finstall.mode(hass), "relay": frelay.home_status(hass)},
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/generate_owner_qr",
        vol.Optional("username"): str,
        vol.Optional("target_username"): str,
    }
)
@websocket_api.async_response
async def ws_generate_owner_qr(hass, connection, msg):
    username = str(msg.get("username") or "").strip()
    _, code, err = await _authorize_qr_manager(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return
    data = await _load_config_store(hass)
    if _send_owner_required_if_ownerless(hass, connection, msg, data):
        return

    local_url, remote_url, url_meta = _resolve_qr_urls(hass)
    if not local_url and not remote_url:
        connection.send_error(
            msg["id"],
            "home_endpoints_unresolved",
            HOME_ENDPOINTS_UNRESOLVED_TEXT,
        )
        return

    owner_usernames = _owner_usernames_from_data(data, hass=hass)
    co_owner_usernames = _co_owner_usernames_from_data(data, hass=hass)
    allowed = {_norm_username(u) for u in (*owner_usernames, *co_owner_usernames) if u}

    target = _norm_username(str(msg.get("target_username") or "").strip())
    if not target:
        ws_user = getattr(connection, "user", None)
        if ws_user is not None:
            for cand in sorted(await _session_own_names(hass, ws_user)):
                nc = _norm_username(cand)
                if nc in allowed:
                    target = nc
                    break
        if not target and owner_usernames:
            target = _norm_username(owner_usernames[0])

    if not target:
        connection.send_error(msg["id"], OWNER_REQUIRED_CODE, OWNER_REQUIRED_MESSAGE)
        return
    # Only someone already chosen as owner or co-owner gets an owner QR; the
    # QR never makes anyone an owner.
    if target not in allowed:
        connection.send_error(
            msg["id"],
            "invalid_target",
            f"{target} is not an owner or co-owner of this home.",
        )
        return
    code, err = await _authorize_owner_target_or_error(
        hass, data, connection, target_username=target
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return

    provider = await _get_local_provider(hass)
    if not provider:
        connection.send_error(msg["id"], "provider_not_found", "Home Assistant's username and password sign-in is not available.")
        return

    try:
        user = await _get_ha_user_for_username(hass, target)
    except Exception as e:
        connection.send_error(msg["id"], "user_not_found", str(e))
        return
    refusal_code, refusal_msg = _admin_login_refusal(user, getattr(connection, "user", None))
    if refusal_code:
        connection.send_error(msg["id"], refusal_code, refusal_msg)
        return

    # Ensure HA local credentials exist without rotating into the QR.
    bootstrap_password = _guest_invite_password()
    creds, cred_err = await _ensure_local_credentials_for_username(
        provider, target, bootstrap_password
    )
    if creds is None:
        connection.send_error(
            msg["id"],
            "password_change_failed",
            cred_err or f"Could not set up sign-in for {target}.",
        )
        return

    storage_key = _norm_username(target)
    if not isinstance(data.get(storage_key), dict):
        data[storage_key] = _new_finest_user_storage_row(privileged=True)
    user_entry = data[storage_key]
    ors.persist_resident_slot_fields(user_entry)
    user_entry["updated_at"] = time.time()
    enrollment_token = pkauth.mint_enrollment_ticket(
        user_entry,
        uses=1,
        valid_seconds=qr_payload.INVITE_QR_VALID_SECONDS,
    )
    data[storage_key] = user_entry
    await _persist_config_store(hass, data)

    pin = qr_payload.generate_invite_pin()
    payload = qr_payload.build_invite_qr_payload(
        local_url, remote_url, target, enrollment_token, pin
    )
    qr_text = qr_payload.payload_to_qr_text(payload)
    try:
        qr_png_base64 = qr_payload.encode_qr_png_base64(qr_text)
    except Exception as e:
        _LOGGER.exception("Finest: could not create the QR code image for %s", target)
        connection.send_error(
            msg["id"],
            "qr_encode_failed",
            f"Could not create the QR code image. (details: {e})",
        )
        return

    connection.send_result(
        msg["id"],
        {
            "status": "success",
            "qr_payload": payload,
            "qr_text": qr_text,
            "qr_png_base64": qr_png_base64,
            "qr_pin": qr_payload.format_invite_pin(pin),
            "username": target,
            "local_url": local_url,
            "remote_url": remote_url,
            "home_wifi_only": not remote_url,
            "resolution": url_meta,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/generate_self_device_qr",
        vol.Optional("username"): str,
    }
)
@websocket_api.async_response
async def ws_generate_self_device_qr(hass, connection, msg):
    """Mint a one-time enrollment QR so the signed-in user can log in another device.

    Any Finest account may call this for themselves only (not QR-manager gated).
    """
    ws_user = getattr(connection, "user", None)
    data = await _load_config_store(hass)
    if _send_owner_required_if_ownerless(hass, connection, msg, data):
        return
    own_names = await _session_own_names(hass, ws_user)
    target, code, err = authz.resolve_self_device_qr_target(
        ws_user,
        storage_data=data if isinstance(data, dict) else {},
        spoofed_username=str(msg.get("username") or "").strip(),
        norm_username=_norm_username,
        user_login_candidates=lambda _user, _claimed: own_names,
        resolve_storage_key=_resolve_storage_key_from_candidates,
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return

    local_url, remote_url, url_meta = _resolve_qr_urls(hass)
    if not local_url and not remote_url:
        connection.send_error(
            msg["id"],
            "home_endpoints_unresolved",
            HOME_ENDPOINTS_UNRESOLVED_TEXT,
        )
        return

    provider = await _get_local_provider(hass)
    if not provider:
        connection.send_error(msg["id"], "provider_not_found", "Home Assistant's username and password sign-in is not available.")
        return

    try:
        await _get_ha_user_for_username(hass, target)
    except Exception as e:
        connection.send_error(msg["id"], "user_not_found", str(e))
        return

    user_entry = data[target]
    # Do NOT call persist_resident_slot_fields here — that would promote guests
    # to resident with permissions_mode=all when they tap Add Device.
    # Policy first: a revoked or paused member gets no local sign-in row
    # created on their behalf (SEC-16; the credential step below is a side
    # effect that used to run before this check).
    policy = _passkey_policy_error(hass, data, target, user_entry)
    if policy:
        connection.send_error(
            msg["id"],
            policy,
            _PASSKEY_POLICY_TEXT.get(
                policy, "A sign-in QR code cannot be created for this account right now."
            ),
        )
        return

    bootstrap_password = _guest_invite_password()
    creds, cred_err = await _ensure_local_credentials_for_username(
        provider, target, bootstrap_password
    )
    if creds is None:
        connection.send_error(
            msg["id"],
            "password_change_failed",
            cred_err or f"Could not set up sign-in for {target}.",
        )
        return

    user_entry["updated_at"] = time.time()
    enrollment_token = pkauth.mint_enrollment_ticket(
        user_entry,
        uses=1,
        valid_seconds=qr_payload.INVITE_QR_VALID_SECONDS,
        replace_existing=True,
    )
    data[target] = user_entry
    await _persist_config_store(hass, data)

    pin = qr_payload.generate_invite_pin()
    payload = qr_payload.build_invite_qr_payload(
        local_url, remote_url, target, enrollment_token, pin
    )
    qr_text = qr_payload.payload_to_qr_text(payload)
    try:
        qr_png_base64 = qr_payload.encode_qr_png_base64(qr_text)
    except Exception as e:
        _LOGGER.exception("Finest: could not create the QR code image for %s", target)
        connection.send_error(
            msg["id"],
            "qr_encode_failed",
            f"Could not create the QR code image. (details: {e})",
        )
        return

    connection.send_result(
        msg["id"],
        {
            "status": "success",
            "qr_payload": payload,
            "qr_text": qr_text,
            "qr_png_base64": qr_png_base64,
            "qr_pin": qr_payload.format_invite_pin(pin),
            "username": target,
            "local_url": local_url,
            "remote_url": remote_url,
            "home_wifi_only": not remote_url,
            "resolution": url_meta,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/get_home_endpoints",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_get_home_endpoints(hass, connection, msg):
    user = getattr(connection, "user", None)
    if user is None:
        connection.send_error(msg["id"], "user_not_found", "You are not signed in.")
        return
    ha_int, ha_ext = _ha_core_urls(hass)
    eff_local, eff_remote, meta = _resolve_qr_urls(hass)
    # Finest Remote's switch on an own home, so the app can tell "on, not
    # connected yet" from "off" in one answer (remote_tunnel/__init__.py).
    remote_switch = fremote.finest_remote_enabled(hass)
    if remote_switch is not None:
        meta = {**meta, "finest_remote_enabled": remote_switch}
    nest = _nestfi_access_snapshot(hass)
    lan_ssids = await _effective_lan_ssids(hass)
    data = await _load_config_store(hass)
    global_entry = _get_global_entry(data)
    related_entities_allowlist = _merged_related_entities_allowlist(
        global_entry, hass
    )
    related_enabled_device_ids = _normalize_related_device_ids(
        global_entry.get(CONF_RELATED_ENABLED_DEVICE_IDS)
    )
    related_primary_entity_by_device_id = (
        _resolved_related_primary_entity_map(hass, global_entry)
    )
    related_automations_excludelist = _normalize_related_automation_ids(
        global_entry.get(CONF_RELATED_AUTOMATIONS_EXCLUDELIST)
    )
    helpers_visible_allowlist = _normalize_helper_entity_ids(
        global_entry.get(CONF_HELPERS_VISIBLE_ALLOWLIST)
    )
    connection.send_result(
        msg["id"],
        {
            "ha_core": {"internal_url": ha_int, "external_url": ha_ext},
            "effective": {"local_url": eff_local, "remote_url": eff_remote},
            "resolution": meta,
            "nestfi": nest,
            "lan_ssids": lan_ssids,
            "related_entities_allowlist": related_entities_allowlist,
            "related_enabled_device_ids": related_enabled_device_ids,
            "related_primary_entity_by_device_id": (
                related_primary_entity_by_device_id
            ),
            "related_automations_excludelist": related_automations_excludelist,
            "helpers_visible_allowlist": helpers_visible_allowlist,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/set_lan_ssids",
        vol.Required("username"): str,
        vol.Required("lan_ssids"): [str],
    }
)
@websocket_api.async_response
async def ws_set_lan_ssids(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return
    lan_ssids = nestfi.normalize_lan_ssids(msg.get("lan_ssids"))
    entry = _first_finest_config_entry(hass)
    if entry is not None:
        try:
            options = dict(entry.options)
            options[CONF_LAN_SSIDS] = lan_ssids
            hass.config_entries.async_update_entry(entry, options=options)
        except Exception as e:
            connection.send_error(
                msg["id"],
                "save_failed",
                f"Could not save the Finest integration options. (details: {e})",
            )
            return
    connection.send_result(msg["id"], {"status": "success", "lan_ssids": lan_ssids})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/set_person_access_hold_state",
        vol.Required("username"): str,
        vol.Required("person_entity_id"): str,
        vol.Required("account_on_hold"): bool,
    }
)
@websocket_api.async_response
async def ws_set_invite_slot_hold_state(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return
    person_id = str(msg["person_entity_id"]).strip().lower()
    if not person_id.startswith("person."):
        connection.send_error(msg["id"], "invalid_person", "Choose a person.")
        return
    account_on_hold = bool(msg["account_on_hold"])
    data = await _load_config_store(hass)
    code, err = await _authorize_co_owner_access_management_or_error(
        hass, data, connection, msg, username, person_id
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    slot_storage_key = _ensure_co_owner_access_slot(data, person_id, hass=hass)
    if not slot_storage_key:
        slot_storage_key = _find_slot_storage_key_by_person_entity_id(data, person_id)
    if not slot_storage_key:
        connection.send_error(msg["id"], "slot_not_found", f"There is no invitation for {person_id}.")
        return
    slot = _read_guest_settings_for_username(data, slot_storage_key, person_id)
    auth_username = slot.get("username") or slot_storage_key
    code, err = await _ha_admin_target_refusal(hass, connection, person_id, auth_username)
    if code:
        connection.send_error(msg["id"], code, err)
        return
    slot["account_on_hold"] = account_on_hold
    slot["updated_at"] = time.time()
    if not _write_guest_settings_for_username(data, slot_storage_key, slot):
        connection.send_error(
            msg["id"],
            "storage_failed",
            "This invitation's details are missing or damaged.",
        )
        return
    if account_on_hold:
        _forget_unused_sign_in_codes(data, slot_storage_key)
    await _persist_config_store(hass, data)
    # Paused: Home Assistant's own check does not read the hold, so the member
    # goes to Read Only and Finest's sessions end (VARIANTS-4); the login, and
    # its other sessions, stay. Resumed: back to the group their access calls for.
    await _sync_member_ha_group(hass, data, slot_storage_key)
    await _notify_invite_permissions_state_change(
        hass, person_id, auth_username, account_on_hold=account_on_hold
    )
    if account_on_hold:
        try:
            paused_user = await _get_ha_user_for_guest_slot(hass, person_id, auth_username)
        except Exception:  # noqa: BLE001 - no login: nothing to sign out
            paused_user = None
        if paused_user is not None:
            await _revoke_user_refresh_tokens(hass, paused_user, finest_only=True)
    connection.send_result(
        msg["id"],
        {
            "status": "success",
            "person_entity_id": person_id,
            "account_on_hold": account_on_hold,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/revoke_person_access",
        vol.Required("username"): str,
        vol.Required("person_entity_id"): str,
    }
)
@websocket_api.async_response
async def ws_revoke_invite_access(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return
    person_id = str(msg["person_entity_id"]).strip().lower()
    if not person_id.startswith("person."):
        connection.send_error(msg["id"], "invalid_person", "Choose a person.")
        return
    data = await _load_config_store(hass)
    code, err = await _authorize_co_owner_access_management_or_error(
        hass, data, connection, msg, username, person_id
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    slot_storage_key = _ensure_co_owner_access_slot(data, person_id, hass=hass)
    if not slot_storage_key:
        slot_storage_key = _find_slot_storage_key_by_person_entity_id(data, person_id)
    if not slot_storage_key:
        connection.send_error(msg["id"], "slot_not_found", f"There is no invitation for {person_id}.")
        return
    slot = _read_guest_settings_for_username(data, slot_storage_key, person_id)
    auth_username = slot.get("username") or slot_storage_key
    code, err = await _ha_admin_target_refusal(hass, connection, person_id, auth_username)
    if code:
        connection.send_error(msg["id"], code, err)
        return
    warnings = []
    # Persist revoked state and notify guest first so client can enter hold mode
    # and pause reconnect attempts before HA auth state changes.
    slot["revoked"] = True
    slot["account_on_hold"] = True
    slot["updated_at"] = time.time()
    if not _write_guest_settings_for_username(data, slot_storage_key, slot):
        connection.send_error(
            msg["id"],
            "storage_failed",
            "This invitation's details are missing or damaged.",
        )
        return
    _forget_unused_sign_in_codes(data, slot_storage_key)
    await _persist_config_store(hass, data)
    await _notify_and_await_sign_out(
        hass, person_id, auth_username, account_on_hold=True
    )

    async def _rollback_revoke_state(error_code: str, error_message: str):
        slot["revoked"] = False
        slot["account_on_hold"] = False
        slot["updated_at"] = time.time()
        if not _write_guest_settings_for_username(data, slot_storage_key, slot):
            _LOGGER.error(
                "Finest: could not restore the invitation for %r after the "
                "change failed",
                slot_storage_key,
            )
        await _persist_config_store(hass, data)
        await _notify_invite_permissions_state_change(
            hass, person_id, auth_username, account_on_hold=False
        )
        connection.send_error(msg["id"], error_code, error_message)

    if auth_username:
        try:
            user = await _get_ha_user_for_guest_slot(hass, person_id, auth_username)
            ok_tokens, token_err = await _revoke_user_refresh_tokens(hass, user)
            if not ok_tokens:
                await _rollback_revoke_state(
                    "revoke_failed",
                    f"Could not sign {auth_username} out: {token_err or 'unknown error'}",
                )
                return
            ok_disable, disable_err = await _set_user_enabled(hass, user, False)
            if not ok_disable:
                await _rollback_revoke_state(
                    "revoke_failed",
                    f"Could not deactivate {auth_username}: {disable_err or 'unknown error'}",
                )
                return
        except Exception as e:
            await _rollback_revoke_state(
                "revoke_failed",
                f"Could not find the Home Assistant user {auth_username}: {str(e)}",
            )
            return
        # What outlives the login (VARIANTS-2): the phone's webhook, and the
        # group Home Assistant checks without looking at is_active.
        await _remove_user_mobile_app_entries(hass, user)
        await _sync_member_ha_group(hass, data, slot_storage_key, user=user)
        await _purge_push_tokens_for_username(hass, auth_username)
    connection.send_result(
        msg["id"], {"status": "success", "guest_slot": slot, "warnings": warnings}
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/restore_person_access",
        vol.Required("username"): str,
        vol.Required("person_entity_id"): str,
    }
)
@websocket_api.async_response
async def ws_renew_invite_access(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return
    person_id = str(msg["person_entity_id"]).strip().lower()
    if not person_id.startswith("person."):
        connection.send_error(msg["id"], "invalid_person", "Choose a person.")
        return
    data = await _load_config_store(hass)
    code, err = await _authorize_co_owner_access_management_or_error(
        hass, data, connection, msg, username, person_id
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    slot_storage_key = _ensure_co_owner_access_slot(data, person_id, hass=hass)
    if not slot_storage_key:
        slot_storage_key = _find_slot_storage_key_by_person_entity_id(data, person_id)
    if not slot_storage_key:
        connection.send_error(msg["id"], "slot_not_found", f"There is no invitation for {person_id}.")
        return
    slot = _read_guest_settings_for_username(data, slot_storage_key, person_id)
    if _guest_slot_is_expired(time.time(), slot):
        # It answered success and changed nothing: their time was still up.
        connection.send_error(
            msg["id"],
            "invitation_expired",
            "Their time is up. Set a new end date to let them back in.",
        )
        return
    auth_username = slot.get("username") or slot_storage_key
    code, err = await _ha_admin_target_refusal(hass, connection, person_id, auth_username)
    if code:
        connection.send_error(msg["id"], code, err)
        return
    warnings = []
    if not auth_username:
        connection.send_error(
            msg["id"],
            "renew_failed",
            f"The invitation for {person_id} has no username.",
        )
        return
    try:
        user = await _get_ha_user_for_guest_slot(hass, person_id, auth_username)
    except Exception as e:
        connection.send_error(
            msg["id"],
            "renew_failed",
            f"Could not find the Home Assistant user {auth_username}: {str(e)}",
        )
        return

    ok_enable, enable_err = await _set_user_enabled(hass, user, True)
    if not ok_enable:
        connection.send_error(
            msg["id"],
            "renew_failed",
            f"Could not reactivate {auth_username}: {enable_err or 'unknown error'}",
        )
        return
    ok_local, local_err = await _set_user_local_access_only(
        hass, user, bool(slot.get("local_access_only", False))
    )
    if not ok_local:
        warnings.append(
            f"failed_to_update_local_access_only({local_err or 'unknown_error'})"
        )
    slot["revoked"] = False
    slot["account_on_hold"] = False
    slot["updated_at"] = time.time()
    if not _write_guest_settings_for_username(data, slot_storage_key, slot):
        connection.send_error(
            msg["id"],
            "storage_failed",
            "This invitation's details are missing or damaged.",
        )
        return
    await _persist_config_store(hass, data)
    await _sync_member_ha_group(hass, data, slot_storage_key, user=user)
    await _clear_user_session_mailbox(hass, auth_username)
    await _notify_invite_permissions_state_change(
        hass,
        person_id,
        auth_username,
        account_on_hold=False,
        access_restored=True,
    )
    # Owner-mediated refresh-token minting for renewed slots is not implemented; apps re-auth via forge/login.
    connection.send_result(
        msg["id"], {"status": "success", "guest_slot": slot, "warnings": warnings}
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/pull_user_session_signals",
        vol.Required("username"): str,
        vol.Optional("device_id", default=""): str,
    }
)
@websocket_api.async_response
async def ws_pull_user_session_signals(hass, connection, msg):
    ws_user = getattr(connection, "user", None)
    if ws_user is None:
        connection.send_error(msg["id"], "unauthorized", "")
        return
    username = str(msg.get("username") or "").strip()
    if not await _ws_session_claims_username(hass, ws_user, username):
        connection.send_error(msg["id"], "forbidden", "")
        return
    device_id = str(msg.get("device_id", "") or "").strip()
    signals = await _read_user_session_mailbox(hass, _norm_username(username))
    if device_id and signals:
        await _ack_user_session_signal_device(hass, username, device_id)
    connection.send_result(msg["id"], {"signals": signals})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/ack_access_invalidation",
        vol.Required("invalidation_id"): str,
    }
)
@websocket_api.async_response
async def ws_ack_access_invalidation(hass, connection, msg):
    ws_user = getattr(connection, "user", None)
    if ws_user is None:
        connection.send_error(msg["id"], "unauthorized", "")
        return
    inv_id = str(msg.get("invalidation_id") or "").strip()
    waits = hass.data.get(DOMAIN, {}).get("invalidation_waits") or {}
    rec = waits.get(inv_id)
    if not rec:
        connection.send_result(msg["id"], {"status": "ok", "matched": False})
        return
    target = str(rec.get("username") or "")
    if not await _invalidation_ack_matches_user(hass, target, ws_user):
        connection.send_error(
            msg["id"], "forbidden", "This sign-out belongs to a different account."
        )
        return
    rec["event"].set()
    connection.send_result(msg["id"], {"status": "ok", "matched": True})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/clear_invite_qr",
        vol.Required("username"): str,
        vol.Required("person_entity_id"): str,
    }
)
@websocket_api.async_response
async def ws_clear_invite_qr(hass, connection, msg):
    """Drop invite QR metadata only; keep the HA user, person entity, and slot."""
    username = msg["username"]
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return
    person_id = str(msg["person_entity_id"]).strip().lower()
    if not person_id.startswith("person."):
        connection.send_error(msg["id"], "invalid_person", "Choose a person.")
        return
    data = await _load_config_store(hass)
    code, err = await _authorize_owner_target_or_error(
        hass, data, connection, person_id=person_id
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    slot_storage_key = _find_slot_storage_key_by_person_entity_id(data, person_id)
    if not slot_storage_key:
        connection.send_error(msg["id"], "slot_not_found", f"There is no invitation for {person_id}.")
        return
    slot = _read_guest_settings_for_username(data, slot_storage_key, person_id)
    if not _slot_qr_security_active(slot):
        connection.send_error(
            msg["id"],
            "qr_not_configured",
            "This invitation has no active invite QR to clear.",
        )
        return

    _clear_slot_invite_qr_fields(slot)
    if not _write_guest_settings_for_username(data, slot_storage_key, slot):
        connection.send_error(
            msg["id"],
            "storage_failed",
            "Could not save the invitation.",
        )
        return
    # The QR's credential is the enrolment ticket on the row, not the slot's
    # qr_* fields: without this the cancelled code still enrolled a passkey
    # for the rest of its 15 minutes (auth-2).
    ticket_entry = _get_user_entry(data, slot_storage_key)
    if isinstance(ticket_entry, dict):
        pkauth.set_enrollment_tickets(ticket_entry, [])
        data[_norm_username(slot_storage_key)] = ticket_entry
    await _persist_config_store(hass, data)

    connection.send_result(
        msg["id"],
        {
            "status": "success",
            "guest_slot": slot,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/delete_person_access",
        vol.Required("username"): str,
        vol.Required("person_entity_id"): str,
    }
)
@websocket_api.async_response
async def ws_delete_person_access(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return
    person_id = str(msg["person_entity_id"]).strip().lower()
    if not person_id.startswith("person."):
        connection.send_error(msg["id"], "invalid_person", "Choose a person.")
        return
    data = await _load_config_store(hass)
    code, err = await _authorize_owner_target_or_error(
        hass, data, connection, person_id=person_id
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    slot_storage_key = _find_slot_storage_key_by_person_entity_id(data, person_id)
    if not slot_storage_key:
        connection.send_error(msg["id"], "slot_not_found", f"There is no invitation for {person_id}.")
        return
    prior = _read_guest_settings_for_username(data, slot_storage_key, person_id)
    auth_username = str(prior.get("username") or slot_storage_key or "").strip()
    notify_handle = auth_username or _derived_slot_username(person_id) or str(slot_storage_key or "").strip()
    if not notify_handle:
        connection.send_error(
            msg["id"],
            "slot_incomplete",
            "Could not find the username for this invitation, so the person could not be notified.",
        )
        return
    code, err = await _ha_admin_target_refusal(
        hass, connection, person_id, auth_username, notify_handle
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    await _notify_and_await_sign_out(
        hass, person_id, notify_handle, force_logout=True
    )

    warnings: list[str] = []
    user = None
    for uname_try in (auth_username, notify_handle):
        if not uname_try:
            continue
        try:
            user = await _get_ha_user_for_guest_slot(hass, person_id, str(uname_try).strip())
            break
        except Exception:
            continue
    if user is not None:
        await _revoke_user_refresh_tokens(hass, user)
        await _set_user_enabled(hass, user, False)
        ok_delete_user, delete_user_err = await _remove_user_best_effort(hass, user)
        if not ok_delete_user:
            connection.send_error(
                msg["id"],
                "delete_user_failed",
                delete_user_err or "Could not delete the linked Home Assistant user.",
            )
            return
    else:
        _LOGGER.warning(
            "Finest: removed access for %s. There was no Home Assistant user "
            "to remove",
            person_id,
        )

    await _purge_push_tokens_for_username(hass, auth_username or notify_handle)

    ok_person_delete, person_delete_err = await _delete_guest_person_entity(hass, person_id)
    if not ok_person_delete:
        warnings.append(f"failed_to_delete_person_entity({person_delete_err or 'unknown_error'})")

    residents_grp = _group_person_ids(hass, FINEST_RESIDENTS_GROUP)
    if person_id in residents_grp:
        next_residents = [x for x in residents_grp if x != person_id]
        ok_res_grp, res_grp_err = await _set_group_person_ids(
            hass, FINEST_RESIDENTS_GROUP, next_residents
        )
        if not ok_res_grp:
            warnings.append(
                f"failed_to_update_{FINEST_RESIDENTS_GROUP}({res_grp_err or 'unknown_error'})"
            )

    # Their role goes with them: left on the list, the next guest given this
    # name was a co-owner (INTA-9).
    _remove_co_owner_in_data(
        data, person_id=person_id, storage_key=slot_storage_key, hass=hass
    )
    if slot_storage_key and _norm_username(slot_storage_key) in data:
        del data[_norm_username(slot_storage_key)]
    await _persist_config_store(hass, data)
    if slot_storage_key:
        await fmember.async_remove_member_group(hass, slot_storage_key)
    connection.send_result(
        msg["id"],
        {"status": "success", "warnings": warnings},
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/get_owner_roles",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_get_owner_roles(hass, connection, msg):
    username = msg["username"]
    ws_user = getattr(connection, "user", None)
    data = await _load_config_store(hass)
    co_owners = _co_owner_person_ids_from_data(data, hass=hass)
    main_owners = _main_owner_person_ids(data, hass=hass)
    owner_usernames = _owner_usernames_from_data(data, hass=hass)
    co_owner_usernames = _co_owner_usernames_from_data(data, hass=hass)
    is_owner_for_session = False
    # If configured by username but person mapping is delayed/non-canonical, include
    # the signed-in person so crown/owner UI still reflects configured ownership:
    # as the owner only when the session is the owner and no owner person was
    # found (a home has one), as a co-owner when the session is a co-owner.
    if ws_user is not None:
        session_candidates = _session_identity_candidates(ws_user)
        if _username_matches_configured_owner_lists(
            session_candidates,
            owner_usernames,
            co_owner_usernames,
        ):
            is_owner_for_session = True
            actor_person = await _resolve_person_entity_for_session_user(hass, ws_user)
            if actor_person and actor_person.startswith("person."):
                actor_person = actor_person.strip().lower()
                if (
                    actor_person not in {p.strip().lower() for p in main_owners}
                    and actor_person not in {p.strip().lower() for p in co_owners}
                ):
                    if _username_matches_configured_owner_lists(
                        session_candidates, owner_usernames, []
                    ):
                        if not main_owners:
                            main_owners = [actor_person]
                    else:
                        co_owners = [*co_owners, actor_person]
    connection.send_result(
        msg["id"],
        {
            "main_owner_person_ids": main_owners,
            "co_owner_person_ids": co_owners,
            "owner_usernames": owner_usernames,
            "co_owner_usernames": co_owner_usernames,
            # One owner: the same as the first entries above, "" when none.
            "owner_username": owner_usernames[0] if owner_usernames else "",
            "owner_person_id": main_owners[0] if main_owners else "",
            "is_owner_for_session": is_owner_for_session,
            # The ``debug_*`` copies of the owner lists (config entry options and
            # the global row separately) are gone: nothing in the app read them,
            # and every member could see them (SEC-15).
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/set_person_owner_state",
        vol.Required("username"): str,
        vol.Required("person_entity_id"): str,
        vol.Required("is_owner"): bool,
    }
)
@websocket_api.async_response
async def ws_set_person_owner_state(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return

    ws_user = getattr(connection, "user", None)
    data = await _load_config_store(hass)
    if not await _session_is_main_owner(hass, data, ws_user):
        connection.send_error(
            msg["id"],
            "forbidden",
            "Only the owner can change co-owner membership.",
        )
        return

    person_id = str(msg["person_entity_id"]).strip().lower()
    if not person_id.startswith("person."):
        connection.send_error(msg["id"], "invalid_person", "Choose a person.")
        return

    promote_co_owner = bool(msg["is_owner"])
    main_owners = {p.strip().lower() for p in _main_owner_person_ids(data, hass=hass)}
    if person_id in main_owners:
        connection.send_error(
            msg["id"],
            "forbidden",
            "The owner cannot be changed.",
        )
        return

    actor_person = await _resolve_person_entity_for_session_user(hass, ws_user)
    if not actor_person:
        actor_person = _find_guest_slot_person_id_for_session(
            hass, data, ws_user, actor_person or ""
        )
    if actor_person and actor_person.strip().lower() == person_id:
        connection.send_error(
            msg["id"],
            "forbidden",
            "You cannot change your own owner role here.",
        )
        return

    co_owners = _co_owner_person_ids_from_data(data, hass=hass)
    co_owner_ids = {p.strip().lower() for p in co_owners}

    if promote_co_owner:
        if _user_type_for_person_from_storage(data, person_id) == "guest":
            connection.send_error(
                msg["id"],
                "forbidden",
                "Guests cannot be made co-owners.",
            )
            return
        if person_id not in co_owner_ids:
            _add_co_owner_in_data(data, person_id, hass=hass)
            _ensure_co_owner_access_slot(data, person_id, hass=hass)
    else:
        if person_id not in co_owner_ids:
            connection.send_error(
                msg["id"],
                "not_co_owner",
                "This user is not a co-owner.",
            )
            return
        _remove_co_owner_in_data(
            data,
            person_id=person_id,
            storage_key=_find_slot_storage_key_by_person_entity_id(data, person_id, hass=hass),
            hass=hass,
        )

    await _persist_config_store(hass, data)
    hass.bus.async_fire(
        "finest_app_dashboard_config_updated",
        {"storage_key": "__global__"},
    )

    slot_storage_key = _find_slot_storage_key_by_person_entity_id(data, person_id)
    if slot_storage_key:
        # Owners and co-owners stay in system-users; a former co-owner's
        # group follows their access again.
        await _sync_member_ha_group(hass, data, slot_storage_key)
    prior_slot = (
        _read_guest_settings_for_username(data, slot_storage_key, person_id)
        if slot_storage_key
        else {}
    )
    notify_username = str(
        prior_slot.get("username") or slot_storage_key or _derived_slot_username(person_id) or ""
    ).strip()
    if notify_username:
        await _notify_invite_permissions_state_change(
            hass,
            person_id,
            notify_username,
        )

    connection.send_result(
        msg["id"],
        {
            "status": "success",
            "main_owner_person_ids": _main_owner_person_ids(data, hass=hass),
            "co_owner_person_ids": _co_owner_person_ids_from_data(data, hass=hass),
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/delete_resident_user",
        vol.Required("username"): str,
        vol.Required("person_entity_id"): str,
        vol.Required("confirm_name"): str,
    }
)
@websocket_api.async_response
async def ws_delete_resident_user(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return
    person_id = str(msg["person_entity_id"]).strip().lower()
    if not person_id.startswith("person."):
        connection.send_error(msg["id"], "invalid_person", "Choose a person.")
        return
    data = await _load_config_store(hass)
    main_owners = _main_owner_person_ids(data, hass=hass)
    if person_id in main_owners:
        connection.send_error(
            msg["id"],
            "forbidden",
            "Owners cannot be deleted here.",
        )
        return
    code, err = await _authorize_owner_target_or_error(
        hass, data, connection, person_id=person_id
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return

    expected_name = _person_friendly_name(hass, person_id)
    confirm_name = str(msg.get("confirm_name", "") or "").strip()
    if _norm_username(confirm_name) != _norm_username(expected_name):
        connection.send_error(
            msg["id"],
            "confirm_name_mismatch",
            f"Type '{expected_name}' exactly to confirm deletion.",
        )
        return

    target_user, user_err = await _resolve_ha_user_for_person_entity(hass, person_id)
    if target_user is None:
        connection.send_error(msg["id"], "user_not_found", user_err or "This user no longer exists.")
        return

    session_user = getattr(connection, "user", None)
    session_uid = str(getattr(session_user, "id", "") or "").strip()
    target_uid = str(getattr(target_user, "id", "") or "").strip()
    if session_uid and target_uid and session_uid == target_uid:
        connection.send_error(msg["id"], "forbidden", "You cannot delete your own account.")
        return
    if bool(getattr(target_user, "is_owner", False)) or bool(getattr(target_user, "is_admin", False)):
        connection.send_error(
            msg["id"],
            "forbidden",
            "Remove this user's owner or administrator role before deleting them.",
        )
        return
    warnings = []

    slot_storage_key = _find_slot_storage_key_by_person_entity_id(data, person_id)
    prior_slot = (
        _read_guest_settings_for_username(data, slot_storage_key, person_id)
        if slot_storage_key
        else {}
    )
    notify_username = str(
        prior_slot.get("username") or slot_storage_key or _derived_slot_username(person_id) or ""
    ).strip()
    _remove_co_owner_in_data(
        data, person_id=person_id, storage_key=slot_storage_key, hass=hass
    )
    await _persist_config_store(hass, data)

    notify_handle = (
        notify_username or _derived_slot_username(person_id) or str(slot_storage_key or "").strip()
    ).strip()
    if not notify_handle:
        connection.send_error(
            msg["id"],
            "slot_incomplete",
            "Could not find the username for this user, so their devices could not be signed out.",
        )
        return
    await _notify_and_await_sign_out(
        hass, person_id, notify_handle, force_logout=True
    )

    await _revoke_user_refresh_tokens(hass, target_user)
    await _set_user_enabled(hass, target_user, False)
    ok_delete_user, delete_user_err = await _remove_user_best_effort(hass, target_user)
    if not ok_delete_user:
        connection.send_error(
            msg["id"],
            "delete_user_failed",
            delete_user_err or "Could not delete the linked Home Assistant user.",
        )
        return

    await _purge_push_tokens_for_username(hass, notify_handle)

    ok_person_delete, person_delete_err = await _delete_guest_person_entity(hass, person_id)
    if not ok_person_delete:
        warnings.append(f"failed_to_delete_person_entity({person_delete_err or 'unknown_error'})")

    residents_grp = _group_person_ids(hass, FINEST_RESIDENTS_GROUP)
    if person_id in residents_grp:
        next_residents = [x for x in residents_grp if x != person_id]
        ok_res_grp, res_grp_err = await _set_group_person_ids(
            hass, FINEST_RESIDENTS_GROUP, next_residents
        )
        if not ok_res_grp:
            warnings.append(
                f"failed_to_update_{FINEST_RESIDENTS_GROUP}({res_grp_err or 'unknown_error'})"
            )

    data = await _load_config_store(hass)
    if slot_storage_key and _norm_username(slot_storage_key) in data:
        del data[_norm_username(slot_storage_key)]
        await _persist_config_store(hass, data)
    if slot_storage_key:
        await fmember.async_remove_member_group(hass, slot_storage_key)

    connection.send_result(
        msg["id"],
        {
            "status": "success",
            "person_entity_id": person_id,
            "deleted_user_id": target_uid,
            "warnings": warnings,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/purge_finest_user_slot",
        vol.Required("username"): str,
        vol.Required("confirm_slot_key"): str,
        vol.Optional("slot_key"): str,
        vol.Optional("person_entity_id"): str,
        # What to do with the Home Assistant account behind the row:
        #   "disable" (default) -- keep the account, switch it off
        #   "keep"              -- leave the account exactly as it is
        #   "delete"            -- remove the account too
        vol.Optional("ha_user_action"): vol.In(("disable", "keep", "delete")),
        vol.Optional("delete_person_entity"): bool,
    }
)
@websocket_api.async_response
async def ws_purge_finest_user_slot(hass, connection, msg):
    """Clear a Finest slot row even when its person or HA user is already gone.

    ``finest_app/delete_resident_user`` is the tidy path, and it refuses
    everything that is not a complete, well-linked account: it needs a
    ``person.*`` entity that carries a ``user_id``, a target that is neither
    admin nor owner, and a friendly name to type back. Each of those checks
    returns *before* the storage row is touched, so a row whose person was
    deleted by hand — or that never got one because provisioning failed part way
    — cannot be removed by any other command, and it keeps its passkeys. Passkeys
    on the row are the whole of what the login ceremony consults, so an
    unreachable row is a live credential.

    This works from the storage key down rather than from the person entity in,
    and removes whatever it finds. Everything is best effort and reported in
    ``warnings``; only an empty target (no row, no person, no user) is an error.

    The Finest row always goes and live sessions are always revoked. What happens
    to the Home Assistant account behind it is the caller's choice:

    - ``disable`` (default) — the account survives but is switched off. The right
      answer for "this person is leaving the household".
    - ``keep`` — the account is untouched. Use this when the row is what is
      broken and the same login is about to be re-attached with an invite's
      ``link_existing_ha_user``; ``disable`` would leave that new slot unable
      to log in until someone re-enabled the account by hand.
    - ``delete`` — the account goes too. Admin and owner accounts are never
      deleted, since that could strand the home; they are reported in
      ``warnings`` instead.
    """
    username = msg["username"]
    session_user, code, err = await _authorize_owner_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return

    data = await _load_config_store(hass)
    slot_key = _norm_username(str(msg.get("slot_key", "") or ""))
    person_id = str(msg.get("person_entity_id", "") or "").strip().lower()
    if person_id and not person_id.startswith("person."):
        connection.send_error(
            msg["id"], "invalid_person", "Choose a person."
        )
        return
    if not slot_key and person_id:
        slot_key = _find_slot_storage_key_by_person_entity_id(
            data, person_id, hass=hass
        ) or _norm_username(_derived_slot_username(person_id))
    if not slot_key:
        connection.send_error(
            msg["id"],
            "slot_not_found",
            "Choose the person to remove.",
        )
        return
    if not fcfg.is_user_storage_key(slot_key):
        # ``__global__`` and friends hold household-wide settings; a purge that
        # reached one would take the home's configuration with it.
        connection.send_error(
            msg["id"], "invalid_slot_key", f"'{slot_key}' is not a Finest user."
        )
        return
    # The storage key is the confirmation string: an orphaned row often has no
    # person entity left, so there is no friendly name to type back.
    if _norm_username(str(msg.get("confirm_slot_key", "") or "")) != slot_key:
        connection.send_error(
            msg["id"],
            "confirm_slot_key_mismatch",
            f"Type '{slot_key}' exactly to confirm the removal.",
        )
        return

    entry = _get_user_entry(data, slot_key)
    slot = _read_guest_settings_for_username(
        data, slot_key, person_id or f"person.{slot_key}", hass=hass
    )
    if not person_id:
        person_id = str(slot.get("person_entity_id") or f"person.{slot_key}")
    auth_username = _norm_username(slot.get("username") or slot_key) or slot_key

    if _find_slot_storage_key_for_session(hass, data, session_user) == slot_key:
        connection.send_error(
            msg["id"], "forbidden", "You cannot remove your own account."
        )
        return
    if person_id in _main_owner_person_ids(data, hass=hass) or slot_key in {
        _norm_username(u) for u in _owner_usernames_from_data(data, hass=hass)
    }:
        connection.send_error(
            msg["id"],
            "forbidden",
            "The owner cannot be removed.",
        )
        return
    code, err = await _authorize_owner_target_or_error(
        hass, data, connection, person_id=person_id, target_username=slot_key
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return

    warnings = []
    if not isinstance(entry, dict):
        warnings.append("storage_row_missing")

    # Resolve the HA account through every path that can name it. These used to
    # disagree — revoke resolved by slot username, delete by ``person.user_id``,
    # and the login minted by storage key — so a disable could land on one user
    # while the next login minted a token for another. Purge takes the union.
    users = {}
    for candidate in (auth_username, slot_key):
        if not candidate:
            continue
        try:
            found = await _get_ha_user_for_username(hass, candidate)
        except Exception:
            found = None
        if found is not None:
            users[str(getattr(found, "id", "") or candidate)] = found
    linked_user, _link_err = await _resolve_ha_user_for_person_entity(hass, person_id)
    if linked_user is not None:
        users[str(getattr(linked_user, "id", "") or person_id)] = linked_user
    session_uid = str(getattr(session_user, "id", "") or "").strip()
    if session_uid and session_uid in users:
        connection.send_error(
            msg["id"], "forbidden", "You cannot remove your own account."
        )
        return

    person_exists = hass.states.get(person_id) is not None
    if not isinstance(entry, dict) and not users and not person_exists:
        connection.send_error(
            msg["id"],
            "nothing_to_purge",
            f"No Finest user, person or Home Assistant user named '{slot_key}' "
            "was found.",
        )
        return

    device_ids = _active_device_ids_for_username(hass, auth_username)
    inv_id = secrets.token_hex(16)
    if device_ids:
        _register_invalidation_wait(hass, inv_id, auth_username)
    await _notify_invite_permissions_state_change(
        hass,
        person_id,
        auth_username,
        force_logout=True,
        invalidation_id=inv_id,
        ack_required=bool(device_ids),
    )
    if device_ids:
        # An orphaned row has no app to answer, so never block on the ack.
        await _wait_for_invalidation_ack(hass, inv_id)

    ha_user_action = str(msg.get("ha_user_action", "disable") or "disable").strip().lower()
    if ha_user_action not in ("disable", "keep", "delete"):
        ha_user_action = "disable"
    disabled_user_ids = []
    deleted_user_ids = []
    for uid, target_user in users.items():
        # Always, whatever happens to the account: the row that authorized
        # Finest's sessions is going away, so they go with it. A login that is
        # kept keeps its other sessions (browser, Home Assistant app, tokens);
        # one switched off or deleted loses them all, as the dialog says.
        privileged = bool(getattr(target_user, "is_owner", False)) or bool(
            getattr(target_user, "is_admin", False)
        )
        ok_tokens, token_err = await _revoke_user_refresh_tokens(
            hass, target_user, finest_only=ha_user_action == "keep" or privileged
        )
        if not ok_tokens:
            warnings.append(f"failed_to_revoke_tokens:{uid}({token_err or 'unknown'})")
        if ha_user_action == "keep":
            continue
        if privileged:
            # A Home Assistant administrator's or owner's login (an installer,
            # an own home's owner) is never switched off from here: only its
            # Finest sessions end (FIX-REVIEW-2-INTEGRATION-5).
            warnings.append(f"kept_privileged_ha_user:{uid}")
            continue
        ok_disable, disable_err = await _set_user_enabled(hass, target_user, False)
        if ok_disable:
            disabled_user_ids.append(uid)
        else:
            warnings.append(f"failed_to_disable_user:{uid}({disable_err or 'unknown'})")
        # A switched-off login keeps its Mobile App webhooks, and Home
        # Assistant's permission check does not read is_active (VARIANTS-2).
        await _remove_user_mobile_app_entries(hass, target_user)
        if not privileged and not bool(getattr(target_user, "system_generated", False)):
            try:
                await hass.auth.async_update_user(
                    target_user, group_ids=[fmember.GROUP_ID_READ_ONLY]
                )
            except Exception as err:  # noqa: BLE001
                warnings.append(f"failed_to_make_read_only:{uid}({err})")
        if ha_user_action != "delete":
            continue
        if privileged:
            # Deleting the box's own admin would strand the home.
            warnings.append(f"kept_privileged_ha_user:{uid}")
            continue
        ok_delete, delete_err = await _remove_user_best_effort(hass, target_user)
        if ok_delete:
            deleted_user_ids.append(uid)
        else:
            warnings.append(f"failed_to_delete_user:{uid}({delete_err or 'unknown'})")

    registration_ids = set()
    if isinstance(entry, dict):
        for name in {auth_username, slot_key}:
            reg_ids, _ = _registration_ids_for_user_installs(hass, entry, name)
            registration_ids |= reg_ids
        pkauth.clear_passkeys(entry)
        pkauth.set_enrollment_tickets(entry, [])
        _drop_all_dashboard_installs_keep_grids(entry)
    for name in {auth_username, slot_key}:
        await _purge_push_tokens_for_username(hass, name)
    await _async_remove_finest_mobile_apps_for_ids(
        hass, registration_ids, users=users.values()
    )

    _remove_co_owner_in_data(data, person_id=person_id, storage_key=slot_key, hass=hass)
    if slot_key in data:
        del data[slot_key]
    await _persist_config_store(hass, data)
    # Their Finest group goes too; a kept account still in it lands in Read
    # Only (never more access than the group gave).
    await fmember.async_remove_member_group(hass, slot_key)

    for group_entity_id in (FINEST_RESIDENTS_GROUP, FINEST_GUESTS_GROUP):
        members = _group_person_ids(hass, group_entity_id)
        if person_id not in members:
            continue
        ok_group, group_err = await _set_group_person_ids(
            hass, group_entity_id, [x for x in members if x != person_id]
        )
        if not ok_group:
            warnings.append(
                f"failed_to_update_{group_entity_id}({group_err or 'unknown_error'})"
            )

    person_deleted = False
    if bool(msg.get("delete_person_entity", False)) and person_exists:
        ok_person, person_err = await _delete_guest_person_entity(hass, person_id)
        person_deleted = bool(ok_person)
        if not ok_person:
            warnings.append(
                f"failed_to_delete_person_entity({person_err or 'unknown_error'})"
            )

    _LOGGER.warning(
        "Finest: removed %s (%s) and their access from this home",
        slot_key,
        auth_username,
    )
    _LOGGER.debug(
        "Finest slot purge: users=%s ha_user_action=%s deleted_users=%s "
        "person_deleted=%s warnings=%s",
        list(users),
        ha_user_action,
        deleted_user_ids,
        person_deleted,
        warnings,
    )
    connection.send_result(
        msg["id"],
        {
            "status": "success",
            "slot_key": slot_key,
            "person_entity_id": person_id,
            "row_removed": isinstance(entry, dict),
            "ha_user_action": ha_user_action,
            "affected_user_ids": list(users),
            "disabled_user_ids": disabled_user_ids,
            "deleted_user_ids": deleted_user_ids,
            "person_entity_deleted": person_deleted,
            "warnings": warnings,
        },
    )


def _ha_user_is_privileged(user) -> bool:
    """A Home Assistant administrator (or Home Assistant's own owner)."""
    return bool(getattr(user, "is_owner", False)) or bool(getattr(user, "is_admin", False))


HA_ADMIN_TARGET_TEXT = (
    "This Home Assistant login is an administrator. Only a Home Assistant "
    "administrator can give it Finest access."
)


def _admin_login_refusal(target_user, caller) -> tuple[str, str]:
    """Only a Home Assistant administrator may hand out an administrator's login.

    Adopting an admin login into a slot, or minting an invite or owner QR for
    one, ends in an enrollment ticket and then a Finest session *as that
    administrator*: a Finest owner or co-owner who is not an HA admin would
    hold the installer's admin session, breaking the appliance's seal
    (LEADS-INTEGRATION-1). On an own home the owner is the admin and passes.
    """
    if _ha_user_is_privileged(target_user) and not bool(getattr(caller, "is_admin", False)):
        return "ha_admin_required", HA_ADMIN_TARGET_TEXT
    return "", ""


def _forget_unused_sign_in_codes(data: dict, storage_key: str) -> None:
    """Drop a member's sign-in QR codes that nobody has used yet (SEC-72).

    Pausing or ending access left a QR valid for the rest of its fifteen
    minutes. It could not sign anyone in while the pause held, but giving
    access back inside that time made it work again, for whoever had it.
    Access given back comes with a new code.
    """
    entry = _get_user_entry(data, storage_key)
    if isinstance(entry, dict) and pkauth.normalize_enrollment_tickets(entry):
        pkauth.set_enrollment_tickets(entry, [])


async def _ha_admin_target_refusal(hass, connection, person_id: str, *usernames: str) -> tuple[str, str]:
    """Only a Home Assistant administrator ends an administrator's login (SEC-52).

    Revoking, restoring or deleting a person's access disables, enables or
    removes their Home Assistant user. An administrator's login can sit in a
    Finest row (SEC-31 lets an administrator adopt one), and a Finest owner or
    co-owner who is not an administrator could then switch off or delete the
    installer's account. ``purge_finest_user_slot`` and ``delete_resident_user``
    already kept such users; these three did not.
    """
    caller = getattr(connection, "user", None)
    for name in usernames:
        name = str(name or "").strip()
        if not name:
            continue
        user = await fmember._ha_user_for_slot(hass, person_id, name)
        if _admin_login_refusal(user, caller)[0]:
            return (
                "ha_admin_required",
                "This Home Assistant login is an administrator. Only a Home "
                "Assistant administrator can change its access.",
            )
    return "", ""


def _ha_user_slot_block_reason(ha_user, invite_kind: str, caller=None) -> tuple[str, str]:
    """Why this Home Assistant login may not take a Finest slot of this kind."""
    if bool(getattr(ha_user, "system_generated", False)):
        return (
            "forbidden",
            "Accounts created by Home Assistant itself cannot be added to Finest.",
        )
    privileged = _ha_user_is_privileged(ha_user)
    if privileged and invite_kind == "guest":
        # Guest scoping is a Finest-side filter; it does not constrain an HA
        # admin, so a guest slot over an admin login reads as a limit that is not
        # one.
        return (
            "forbidden",
            "This Home Assistant login is an administrator. Add it as a resident "
            "or co-owner, or remove its administrator role first.",
        )
    return _admin_login_refusal(ha_user, caller)


def _notify_feature_permissions_changed(hass, msg: dict, storage_key: str) -> None:
    """After an invite or Change access that carried ``feature_permissions``:
    open calendar subscriptions re-check ``calendar.view``, and every app asks
    for its voice status again when ``voice`` was among them."""
    sent = msg.get("feature_permissions")
    if not isinstance(sent, dict):
        return
    hass.bus.async_fire(
        fws_calendar.EVENT_MEMBER_PERMISSIONS_UPDATED, {"username": storage_key}
    )
    if fperm.PERMISSION_VOICE in sent:
        from .ws_voice import notify_member_voice_changed  # noqa: PLC0415

        notify_member_voice_changed(hass)


def _apply_invite_feature_permissions(slot: dict, msg: dict) -> None:
    """Merge an invite's ``feature_permissions`` over the slot's own (a
    reused slot keeps what the owner set before). Unknown keys and non-bool
    values are dropped by ``normalize_feature_permissions``; the caller has
    already passed the owner gate."""
    if "feature_permissions" not in msg:
        return
    from . import permissions as fperm  # noqa: PLC0415

    merged = fperm.normalize_feature_permissions(slot.get("feature_permissions"))
    merged.update(fperm.normalize_feature_permissions(msg.get("feature_permissions")))
    slot["feature_permissions"] = merged


async def _adopt_ha_user_into_slot(
    hass,
    data: dict,
    msg: dict,
    ha_user,
    *,
    ha_username: str,
    actor_username: str,
    actor_user,
    invite_kind: str,
    role_kind: str | None,
) -> tuple[dict | None, str, str]:
    """Attach a Finest slot row to a Home Assistant login that already exists.

    Returns ``(payload, error_code, error_message)``; exactly one side is filled.

    The row is keyed by the HA login name, because that key is what the login
    ceremony resolves back to an HA user: the slot's ``username`` is derived at
    read time and never persisted (``_write_guest_settings_for_username`` pops
    it). Keying a row any other way splits the identity the rest of this area
    depends on.

    Called by the invite flow's ``link_existing_ha_user``.
    """
    slot_key = _norm_username(ha_username)
    if not fcfg.is_user_storage_key(slot_key):
        return None, "invalid_ha_username", f"'{slot_key}' cannot be used as a username."

    linked_person_id = ""
    try:
        linked_person_id = await _resolve_person_entity_for_session_user(hass, ha_user)
    except Exception:
        linked_person_id = ""
    person_id = str(linked_person_id or f"person.{slot_key}").strip().lower()

    existing_key = _find_slot_storage_key_by_person_entity_id(data, person_id, hass=hass)
    if existing_key and _norm_username(existing_key) != slot_key:
        return (
            None,
            "slot_exists",
            f"{person_id} already has the Finest slot '{existing_key}'.",
        )

    warnings = []
    existing_entry = _get_user_entry(data, slot_key)
    reused_existing_row = isinstance(existing_entry, dict)
    if reused_existing_row:
        slot = _read_guest_settings_for_username(data, slot_key, person_id, hass=hass)
    else:
        slot = _normalize_guest_slot(person_id, None, data=data, hass=hass)
    slot["person_entity_id"] = person_id
    if role_kind:
        slot["user_type"] = "resident"
        slot["permissions_mode"] = "all"
        slot["is_indefinite_lifetime"] = True
        slot["show_resident_list"] = True
        slot["show_guest_list"] = True
        if "local_access_only" not in msg:
            slot["local_access_only"] = False
    elif not reused_existing_row and "local_access_only" not in msg:
        # Same defaults as a new invite: on for guests, off for residents.
        slot["local_access_only"] = invite_kind == "guest"
    for key in (
        "display_name",
        "local_access_only",
        "permissions_mode",
        "allowed_domains",
        "allowed_entity_ids",
        "allowed_area_ids",
        "is_indefinite_lifetime",
        "lifetime_unit",
        "lifetime_value",
        "show_resident_list",
        "show_guest_list",
    ):
        if key in msg:
            slot[key] = msg[key]
    slot["user_type"] = invite_kind
    if invite_kind == "guest":
        _apply_people_shown_from_msg(slot, msg)
    view_default = None
    if _VIEW_OTHERS_KEY not in msg:
        view_default = invite_kind == "resident"
    _apply_view_others_from_msg(slot, msg, default_if_missing=view_default)
    slot["invited_by"] = str(actor_username).strip()
    inviter_pid = await _resolve_person_entity_for_session_user(hass, actor_user)
    if inviter_pid:
        slot["invited_by_person_entity_id"] = inviter_pid
    if not str(slot.get("display_name", "") or "").strip():
        slot["display_name"] = (
            str(getattr(ha_user, "name", "") or "").strip() or ha_username
        )
    _apply_invite_feature_permissions(slot, msg)
    slot = _normalize_guest_slot(person_id, slot, data=data, hass=hass)
    if _slot_is_resident(slot):
        slot["is_indefinite_lifetime"] = True
    slot["expires_at"] = _expiry_for_slot(time.time(), slot)
    slot["revoked"] = False
    slot["account_on_hold"] = False
    slot["hold_reason"] = ""
    slot["updated_at"] = time.time()

    display_name = str(slot.get("display_name", "") or "").strip()
    if display_name and _invite_display_name_in_use(
        data, display_name, exclude_person_entity_id=person_id
    ):
        return (
            None,
            "duplicate_display_name",
            f"A user named '{display_name}' already exists.",
        )

    ok_person, person_err = await _ensure_guest_person_entity(
        hass, person_id, slot_key, ha_user
    )
    if not ok_person:
        return (
            None,
            "person_link_failed",
            f"Could not create or link {person_id}: {person_err}",
        )
    # A linked login keeps its own name in Home Assistant unless the owner
    # ticked "Also rename them to …" (``rename_linked_ha_user``); Finest shows
    # its display name in the app either way.
    if display_name and bool(msg.get("rename_linked_ha_user", False)):
        ok_name, name_err = await _set_user_name(hass, ha_user, display_name)
        if not ok_name:
            warnings.append(f"failed_to_update_user_name({name_err or 'unknown_error'})")
        ok_person_name, person_name_err = await _set_person_name(
            hass,
            person_id,
            display_name,
            user_id=str(getattr(ha_user, "id", "") or ""),
        )
        if not ok_person_name:
            warnings.append(
                f"failed_to_update_person_name({person_name_err or 'unknown_error'})"
            )

    _materialize_invite_slot_row(data, slot_key)
    if not _write_guest_settings_for_username(data, slot_key, slot):
        return None, "storage_failed", "Could not save the invitation."
    entry = _get_user_entry(data, slot_key)
    if not isinstance(entry, dict):
        return None, "storage_failed", "Could not save the invitation."
    entry["user_type"] = invite_kind
    # Finest did not make this login: it is never renamed by Change access,
    # and "What Finest changed" lists it as linked, not created.
    entry["ha_login_origin"] = "linked"
    data[slot_key] = entry
    if role_kind:
        _assign_invite_owner_role(hass, data, slot_key, role=role_kind)
    await _persist_config_store(hass, data)
    # A Home Assistant administrator keeps their groups (member_access):
    # only the app limits them, and the panel says so.
    ha_group_status = await _sync_member_ha_group(hass, data, slot_key, user=ha_user)
    await _clear_user_session_mailbox(hass, slot_key)
    await _notify_invite_permissions_state_change(
        hass,
        person_id,
        slot_key,
        account_on_hold=False,
        owner_roles_changed=bool(role_kind),
    )

    if not bool(getattr(ha_user, "is_active", True)):
        # The slot is valid, but login mints an HA token and HA refuses one for a
        # disabled account, so say so rather than let it fail at the ceremony.
        warnings.append("ha_user_disabled")
    if bool(getattr(ha_user, "is_owner", False)) or bool(
        getattr(ha_user, "is_admin", False)
    ):
        warnings.append("ha_user_is_admin")
    _LOGGER.info(
        "Finest: linked %s to an existing Home Assistant user (person %s)",
        slot_key,
        person_id,
    )
    _LOGGER.debug(
        "Finest slot attached: kind=%s reused_row=%s warnings=%s",
        role_kind or invite_kind,
        reused_existing_row,
        warnings,
    )
    return (
        {
            "status": "success",
            "slot_key": slot_key,
            "person_entity_id": person_id,
            "guest_slot": slot,
            "role": role_kind or invite_kind,
            "reused_existing_row": reused_existing_row,
            "linked_existing_ha_user": True,
            "next_step": "generate_invite_qr",
            "warnings": warnings,
            "ha_group": ha_group_status,
        },
        "",
        "",
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/get_person_access_profile",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_get_person_access_profile(hass, connection, msg):
    """Return the persisted invite/resident slot for this websocket session.

    When an owner deletes a user or deletes a slot row, storage no longer matches
    the session and this command returns ``found: false``. The mobile client treats
    a later ``found: false`` (after a successful ``found: true`` in the same session)
    or a ``force_logout`` bus event as **revoked** so the UI can show Account Revoked
    instead of widening entity scope.
    """
    try:
        username = _norm_username(msg["username"])
        session_user = getattr(connection, "user", None)
        data = await _load_config_store(hass)
        slot_storage_key, matched_person_id = await _resolve_session_slot_person(
            hass, data, session_user
        )
        if not matched_person_id:
            connection.send_result(
                msg["id"],
                {"found": False, "profile": None},
            )
            return
        matched = _read_guest_settings_for_username(
            data, slot_storage_key, matched_person_id, hass=hass
        )
        # Apply expiry enforcement on first post-expiry profile fetch.
        # This catches guests who were connected when their invitation expired.
        expired_applied = await _apply_expiry_if_needed(
            hass, data, matched_person_id, matched
        )
        if expired_applied:
            connection.send_result(
                msg["id"],
                {"found": False, "profile": None},
            )
            return
        matched = _read_guest_settings_for_username(
            data, slot_storage_key, matched_person_id, hass=hass
        )
        matched["person_entity_id"] = matched_person_id
        matched["resident_location_history_by_person"] = _resident_location_history_merged_map(
            data, hass=hass
        )
        matched["resident_live_location_by_person"] = _resident_live_location_merged_map(
            data, hass=hass
        )
        ibe = str(matched.get("invited_by_person_entity_id") or "").strip()
        if not ibe:
            ibe = await _best_effort_inviter_person_entity_id(
                hass, str(matched.get("invited_by") or "")
            )
        if ibe:
            matched["invited_by_person_entity_id"] = ibe
        connection.send_result(
            msg["id"],
            {
                "found": True,
                "person_entity_id": matched_person_id,
                "profile": matched,
            },
        )
    except Exception as err:
        _LOGGER.exception(
            "Finest: could not load the access settings for %s: %s",
            msg.get("username"),
            err,
        )
        connection.send_result(
            msg["id"],
            {"found": False, "profile": None},
        )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/get_resident_location_sharing_for_residents",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_get_resident_location_sharing_for_residents(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    data = await _load_config_store(hass)
    home_enabled = _home_resident_location_sharing_enabled(hass, data)
    merged_map = _resident_location_history_merged_map(data, hass=hass)
    ws_user = getattr(connection, "user", None)
    actor_person_id = await _resolve_person_entity_for_session_user(hass, ws_user)
    if actor_person_id and actor_person_id.startswith("person."):
        pl = actor_person_id.strip().lower()
        if pl not in merged_map:
            merged_map[pl] = _map_resident_location_history_get(
                merged_map, pl, False, hass=hass, data=data
            )
    if code:
        # Non-owners only need their own toggle for settings UI.
        matched_person_id = _find_guest_slot_person_id_for_session(
            hass, data, ws_user
        )
        pid_key = (
            matched_person_id.strip().lower()
            if matched_person_id
            else (actor_person_id.strip().lower() if actor_person_id else "")
        )
        if not pid_key.startswith("person."):
            connection.send_error(msg["id"], code, err)
            return
        self_enabled = _map_resident_location_history_get(
            merged_map, pid_key, False, hass=hass, data=data
        )
        connection.send_result(
            msg["id"],
            {
                "resident_location_sharing_enabled": home_enabled,
                "by_person": {pid_key: self_enabled},
            },
        )
        return
    connection.send_result(
        msg["id"],
        {
            "resident_location_sharing_enabled": home_enabled,
            "by_person": merged_map,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/set_resident_location_sharing_for_residents",
        vol.Required("username"): str,
        vol.Required("person_entity_id"): str,
        vol.Required("enabled"): bool,
    }
)
@websocket_api.async_response
async def ws_set_resident_location_sharing_for_residents(hass, connection, msg):
    username = _norm_username(msg["username"])
    person_id = str(msg["person_entity_id"] or "").strip()
    if not person_id.startswith("person."):
        connection.send_error(msg["id"], "invalid_person", "Choose a person.")
        return
    enabled = bool(msg.get("enabled"))
    data = await _load_config_store(hass)
    ws_user = getattr(connection, "user", None)
    is_self = await _person_id_is_session_self(
        hass, data, ws_user, person_id
    )
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code and not is_self:
        connection.send_error(
            msg["id"],
            code,
            "Only owners can change Location Sharing for Residents.",
        )
        return
    storage_row_key = ""
    slot_key = _find_slot_storage_key_by_person_entity_id(data, person_id, hass=hass)
    slot_entry = _get_user_entry(data, slot_key) if slot_key else None
    is_slot_entry = bool(
        slot_key
        and isinstance(slot_entry, dict)
        and (
            _entry_user_type(slot_entry) in ("guest", "resident")
            or _is_guest_username(slot_key)
        )
    )
    if is_slot_entry:
        storage_row_key = slot_key
        slot = _read_guest_settings_for_username(data, slot_key, person_id, hass=hass)
        slot[_SHARE_SELF_KEY] = enabled
        if not _write_guest_settings_for_username(data, slot_key, slot):
            connection.send_error(
                msg["id"],
                "storage_failed",
                "This invitation's details are missing or damaged.",
            )
            return
    else:
        if is_self:
            row_key = _find_slot_storage_key_for_session(
                hass, data, ws_user
            )
            if not row_key:
                row_key = _resolve_storage_key_from_candidates(
                    data,
                    await _session_own_names(hass, ws_user),
                )
            if not row_key:
                row_key = _find_slot_storage_key_by_person_entity_id(
                    data, person_id, hass=hass
                )
            if not row_key:
                connection.send_error(
                    msg["id"],
                    "invalid_user",
                    "Could not find your Finest account details.",
                )
                return
        else:
            row_key = _norm_username(person_id.split(".", 1)[1])
        entry = data.get(row_key)
        if not isinstance(entry, dict):
            connection.send_error(
                msg["id"],
                "no_user_config",
                "This person has not set up Finest yet. They need to open the Finest app once (or accept their invitation) before this can be changed.",
            )
            return
        entry[_SHARE_SELF_KEY] = enabled
        entry["updated_at"] = time.time()
        data[row_key] = entry
        storage_row_key = row_key
    await _persist_config_store(hass, data)
    # The person whose row changed. ``username`` is the caller's to write: naming
    # somebody else sent their phones a silent push each time, until the relay
    # refused that phone everything, alarms included (SEC-77).
    await _notify_invite_permissions_state_change(
        hass,
        person_id.strip(),
        storage_row_key,
    )
    by_person = _resident_location_history_merged_map(data, hass=hass)
    if not storage_row_key:
        storage_row_key = _find_slot_storage_key_by_person_entity_id(
            data, person_id, hass=hass
        )
    alias_ids = {person_id.strip().lower()}
    if storage_row_key:
        entry = _get_user_entry(data, storage_row_key)
        alias_ids.update(
            _person_entity_id_aliases_for_storage_row(
                hass,
                data,
                storage_row_key,
                entry if isinstance(entry, dict) else None,
            )
        )
    for alias in alias_ids:
        by_person[alias] = enabled
    if code:
        # Not an owner: their own answer, as the read command gives.
        by_person = {alias: enabled for alias in alias_ids}
    connection.send_result(
        msg["id"],
        {
            "status": "success",
            "by_person": by_person,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/get_resident_live_location_sharing_for_residents",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_get_resident_live_location_sharing_for_residents(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    data = await _load_config_store(hass)
    home_enabled = _home_resident_location_sharing_enabled(hass, data)
    merged_map = _resident_live_location_merged_map(data, hass=hass)
    ws_user = getattr(connection, "user", None)
    actor_person_id = await _resolve_person_entity_for_session_user(hass, ws_user)
    if code:
        matched_person_id = _find_guest_slot_person_id_for_session(
            hass, data, ws_user
        )
        pid_key = (
            matched_person_id.strip().lower()
            if matched_person_id
            else (actor_person_id.strip().lower() if actor_person_id else "")
        )
        if not pid_key.startswith("person."):
            connection.send_error(msg["id"], code, err)
            return
        self_enabled = _map_resident_live_location_get(
            merged_map, pid_key, False, hass=hass, data=data
        )
        connection.send_result(
            msg["id"],
            {
                "resident_location_sharing_enabled": home_enabled,
                "by_person": {pid_key: self_enabled},
            },
        )
        return
    connection.send_result(
        msg["id"],
        {
            "resident_location_sharing_enabled": home_enabled,
            "by_person": merged_map,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/set_resident_live_location_sharing_for_residents",
        vol.Required("username"): str,
        vol.Required("person_entity_id"): str,
        vol.Required("enabled"): bool,
    }
)
@websocket_api.async_response
async def ws_set_resident_live_location_sharing_for_residents(hass, connection, msg):
    username = _norm_username(msg["username"])
    person_id = str(msg["person_entity_id"] or "").strip()
    if not person_id.startswith("person."):
        connection.send_error(msg["id"], "invalid_person", "Choose a person.")
        return
    enabled = bool(msg.get("enabled"))
    data = await _load_config_store(hass)
    ws_user = getattr(connection, "user", None)
    is_self = await _person_id_is_session_self(
        hass, data, ws_user, person_id
    )
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code and not is_self:
        connection.send_error(
            msg["id"],
            code,
            "Only owners can change Location Sharing for Residents.",
        )
        return
    storage_row_key = ""
    slot_key = _find_slot_storage_key_by_person_entity_id(data, person_id, hass=hass)
    if slot_key:
        storage_row_key = slot_key
        slot = _read_guest_settings_for_username(data, slot_key, person_id, hass=hass)
        slot[_SHARE_SELF_LIVE_KEY] = enabled
        if not _write_guest_settings_for_username(data, slot_key, slot):
            connection.send_error(
                msg["id"],
                "storage_failed",
                "This invitation's details are missing or damaged.",
            )
            return
    else:
        if is_self:
            row_key = _find_slot_storage_key_for_session(
                hass, data, ws_user
            )
            if not row_key:
                row_key = _resolve_storage_key_from_candidates(
                    data,
                    await _session_own_names(hass, ws_user),
                )
            if not row_key:
                row_key = _find_slot_storage_key_by_person_entity_id(
                    data, person_id, hass=hass
                )
            if not row_key:
                connection.send_error(
                    msg["id"],
                    "invalid_user",
                    "Could not find your Finest account details.",
                )
                return
        else:
            row_key = _norm_username(person_id.split(".", 1)[1])
        entry = data.get(row_key)
        if not isinstance(entry, dict):
            connection.send_error(
                msg["id"],
                "no_user_config",
                "This person has not set up Finest yet. They need to open the Finest app once (or accept their invitation) before this can be changed.",
            )
            return
        entry[_SHARE_SELF_LIVE_KEY] = enabled
        entry["updated_at"] = time.time()
        data[row_key] = entry
        storage_row_key = row_key
    await _persist_config_store(hass, data)
    # The person whose row changed. ``username`` is the caller's to write: naming
    # somebody else sent their phones a silent push each time, until the relay
    # refused that phone everything, alarms included (SEC-77).
    await _notify_invite_permissions_state_change(
        hass,
        person_id.strip(),
        storage_row_key,
    )
    by_person = _resident_live_location_merged_map(data, hass=hass)
    if not storage_row_key:
        storage_row_key = _find_slot_storage_key_by_person_entity_id(
            data, person_id, hass=hass
        )
    alias_ids = {person_id.strip().lower()}
    if storage_row_key:
        entry = _get_user_entry(data, storage_row_key)
        alias_ids.update(
            _person_entity_id_aliases_for_storage_row(
                hass,
                data,
                storage_row_key,
                entry if isinstance(entry, dict) else None,
            )
        )
    for alias in alias_ids:
        by_person[alias] = enabled
    if code:
        # Not an owner: their own answer, as the read command gives.
        by_person = {alias: enabled for alias in alias_ids}
    connection.send_result(
        msg["id"],
        {
            "status": "success",
            "by_person": by_person,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/set_resident_location_sharing_home",
        vol.Required("username"): str,
        vol.Required("enabled"): bool,
    }
)
@websocket_api.async_response
async def ws_set_resident_location_sharing_home(hass, connection, msg):
    username = msg["username"]
    _, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return

    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code:
        connection.send_error(msg["id"], code, err)
        return

    enabled = bool(msg.get("enabled"))
    data = await _load_config_store(hass)
    global_entry = _get_global_entry(data)
    global_entry[CONF_RESIDENT_LOCATION_SHARING_ENABLED] = enabled
    global_entry["updated_at"] = time.time()
    data["__global__"] = global_entry
    await _persist_config_store(hass, data)
    _update_options_fields(hass, {CONF_RESIDENT_LOCATION_SHARING_ENABLED: enabled})
    hass.bus.async_fire(
        "finest_app_dashboard_config_updated",
        {"storage_key": "__global__"},
    )
    connection.send_result(
        msg["id"],
        {
            "status": "success",
            "resident_location_sharing_enabled": enabled,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/get_primary_location_device",
        vol.Required("username"): str,
        # people_primary_locations: a non-owner also gets the primaries of the
        # people their map may show (location_visibility.py). Owners already
        # get everyone's.
        vol.Optional("include_visible_people", default=False): bool,
    }
)
@websocket_api.async_response
async def ws_get_primary_location_device(hass, connection, msg):
    username = msg["username"]
    data = await _load_config_store(hass)
    _, code, err = await _authorize_owner_or_error(hass, connection, msg, username)
    if code:
        ws_user = getattr(connection, "user", None)
        actor_person_id = await _resolve_person_entity_for_session_user(hass, ws_user)
        matched_person_id = _find_guest_slot_person_id_for_session(
            hass, data, ws_user, actor_person=actor_person_id or ""
        )
        pid_key = (
            matched_person_id.strip().lower()
            if matched_person_id
            else (actor_person_id.strip().lower() if actor_person_id else "")
        )
        if not pid_key.startswith("person."):
            connection.send_error(msg["id"], code, err)
            return
        manual_full = _primary_location_manual_required_merged_map(data, hass=hass)
        primaries = _primary_location_device_merged_map(data, hass=hass)
        if msg.get("include_visible_people"):
            by_person = _visible_people_primaries_for_member(
                hass, data, pid_key, primaries
            )
        else:
            by_person = {pid_key: primaries.get(pid_key, "")}
        connection.send_result(
            msg["id"],
            {
                "by_person": by_person,
                # Which by_person key is the caller: with include_visible_people
                # there are several, and the slot person can differ from the
                # id the app resolved for itself.
                "self_person_entity_id": pid_key,
                "primary_manual_required_by_person": {
                    pid_key: bool(manual_full.get(pid_key, False)),
                },
            },
        )
        return
    connection.send_result(
        msg["id"],
        {
            "by_person": _primary_location_device_merged_map(data, hass=hass),
            "primary_manual_required_by_person": _primary_location_manual_required_merged_map(
                data, hass=hass
            ),
        },
    )


def _visible_people_primaries_for_member(
    hass, data: dict, member_person_id: str, primaries: dict[str, str]
) -> dict[str, str]:
    """A non-owner's own primary plus those of the people their map may show."""
    live_map = _resident_live_location_merged_map(data, hass=hass)
    live_enabled = {
        pid: _map_resident_live_location_get(live_map, pid, False, hass=hass, data=data)
        for pid in primaries
    }
    caller_is_guest = False
    people_shown: list = []
    slot_key = _find_slot_storage_key_by_person_entity_id(
        data, member_person_id, hass=hass
    )
    entry = _get_user_entry(data, slot_key) if slot_key else None
    if isinstance(entry, dict) and ors.is_user_invite_storage_row(slot_key, entry):
        caller_is_guest = ors.infer_slot_user_type(slot_key, entry) == "guest"
        slot = _read_guest_settings_for_username(
            data, slot_key, member_person_id, hass=hass
        )
        raw_shown = slot.get(_PEOPLE_SHOWN_KEY)
        people_shown = raw_shown if isinstance(raw_shown, list) else []
    return flocvis.visible_people_primary_map(
        caller_person_id=member_person_id,
        primaries=primaries,
        live_sharing_enabled=live_enabled,
        home_sharing_enabled=_home_resident_location_sharing_enabled(hass, data),
        caller_is_guest=caller_is_guest,
        people_shown_on_map=people_shown,
    )


def _session_is_owner_like(hass, data: dict, ws_user, actor_person: str) -> bool:
    """Same owner/co-owner rules as [_authorize_owner_or_error]."""
    if ws_user is None:
        return False
    if bool(getattr(ws_user, "is_owner", False)) or bool(getattr(ws_user, "is_admin", False)):
        return True
    owner_person_ids = _main_owner_person_ids(data, hass=hass)
    co_owners = _co_owner_person_ids_from_data(data, hass=hass)
    if actor_person and _person_id_in_co_owner_list(actor_person, owner_person_ids):
        return True
    if fmember.session_is_held_co_owner(hass, data, ws_user):
        return False
    if actor_person and _person_id_in_co_owner_list(actor_person, co_owners):
        return True
    return _username_matches_configured_owner_lists(
        _session_identity_candidates(ws_user),
        _owner_usernames_from_data(data, hass=hass),
        _co_owner_usernames_from_data(data, hass=hass),
    )


def _resolve_invite_slot_storage_key_for_primary(
    data: dict,
    person_id: str,
    actor_person: str,
    session_slot_person: str,
) -> str:
    """Guest/resident invite slot key, or empty when this user is HA-native only."""
    slot_key = _find_slot_storage_key_by_person_entity_id(data, person_id)
    if not slot_key and actor_person:
        slot_key = _find_slot_storage_key_by_person_entity_id(data, actor_person)
    if not slot_key and session_slot_person:
        slot_key = _norm_username(session_slot_person.split(".", 1)[1])
    if not slot_key:
        return ""
    entry = _get_user_entry(data, slot_key)
    if not isinstance(entry, dict):
        return ""
    if ors.is_user_invite_storage_row(slot_key, entry):
        return slot_key
    return ""


def _resolve_existing_finest_user_storage_key(data: dict, ws_user, username: str) -> str:
    """Resolve a config-store key only when a row already exists (no implicit create)."""
    cands = _user_login_candidates(ws_user, username)
    preferred_norm = _norm_username(username)
    ordered: list[str] = []
    if preferred_norm:
        ordered.extend(sorted(_username_variants(preferred_norm)))
    ordered.extend(sorted(cands))
    seen: set[str] = set()
    for cand in ordered:
        cn = _norm_username(cand)
        if not cn or cn in seen:
            continue
        seen.add(cn)
        if isinstance(data.get(cn), dict):
            return cn
    return ""


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/set_primary_location_device",
        vol.Required("username"): str,
        vol.Required("person_entity_id"): str,
        vol.Required("device_tracker_entity_id"): str,
        vol.Optional("mark_primary_location_device_manual_required", default=False): bool,
    }
)
@websocket_api.async_response
async def ws_set_primary_location_device(hass, connection, msg):
    username = _norm_username(msg["username"])
    person_id = str(msg["person_entity_id"] or "").strip()
    if not person_id.startswith("person."):
        connection.send_error(msg["id"], "invalid_person", "Choose a person.")
        return
    mark_manual = bool(msg.get("mark_primary_location_device_manual_required", False))
    tracker_id = str(msg["device_tracker_entity_id"] or "").strip().lower()
    if tracker_id and not (
        tracker_id.startswith("device_tracker.") or tracker_id.startswith("sensor.")
    ):
        connection.send_error(
            msg["id"],
            "invalid_tracker",
            "Choose a location tracker or sensor.",
        )
        return
    data = await _load_config_store(hass)
    ws_user = getattr(connection, "user", None)
    actor_person = await _resolve_person_entity_for_session_user(hass, ws_user)
    session_slot_person = _find_guest_slot_person_id_for_session(
        hass, data, ws_user, actor_person=actor_person or ""
    )
    # Only the session's own person ids belong here. `person_id` is the request
    # target, so including it made this test compare the target against itself and
    # accept unconditionally.
    allowed_person_ids = {
        p.strip().lower()
        for p in (actor_person, session_slot_person)
        if isinstance(p, str) and p.strip().startswith("person.")
    }
    actor_is_owner_like = _session_is_owner_like(hass, data, ws_user, actor_person or "")
    if not actor_is_owner_like and person_id.lower() not in allowed_person_ids:
        connection.send_error(
            msg["id"],
            "forbidden",
            "You can only change your own main location device.",
        )
        return
    slot_key = _resolve_invite_slot_storage_key_for_primary(
        data,
        person_id,
        actor_person or "",
        session_slot_person or "",
    )
    # Non-owners may only address their own row, so the requested username is
    # honoured for owners and ignored otherwise.
    target_key = slot_key or _resolve_existing_finest_user_storage_key(
        data, ws_user, username if actor_is_owner_like else ""
    )
    entry = data.get(target_key) if target_key else None
    if not isinstance(entry, dict):
        _LOGGER.warning(
            "Finest: could not change the main location device for %s, because "
            "their Finest profile is not set up yet",
            person_id,
        )
        _LOGGER.debug(
            "Finest set_primary_location_device: no existing profile row "
            "(username=%r person_id=%r actor_person=%r session_slot_person=%r "
            "owner_like=%s ha_is_owner=%s allowed_person_ids=%s row_key=%r slot_key=%r)",
            username,
            person_id,
            actor_person,
            session_slot_person,
            actor_is_owner_like,
            bool(getattr(ws_user, "is_owner", False)) if ws_user else False,
            sorted(allowed_person_ids),
            target_key,
            slot_key,
        )
        connection.send_error(
            msg["id"],
            "no_user_config" if not slot_key else "no_slot",
            (
                "This Finest profile is not set up yet. Open the Finest app home "
                "screen once (or accept your invitation), then try again."
            ),
        )
        return
    _set_entry_primary_location_device(entry, tracker_id, mark_manual=mark_manual)
    entry["updated_at"] = time.time()
    data[target_key] = entry
    if slot_key:
        slot_person_id = session_slot_person or person_id
        slot = _read_guest_settings_for_username(data, slot_key, slot_person_id)
        if not _write_guest_settings_for_username(data, slot_key, slot):
            connection.send_error(
                msg["id"],
                "storage_failed",
                "This invitation's details are missing or damaged.",
            )
            return
    await _persist_config_store(hass, data)
    # The row that changed, not the name in the request (SEC-77).
    await _notify_invite_permissions_state_change(
        hass,
        person_id.strip(),
        target_key,
    )
    by_person = _primary_location_device_merged_map(data, hass=hass)
    manual = _primary_location_manual_required_merged_map(data, hass=hass)
    if not actor_is_owner_like:
        own = allowed_person_ids | {person_id.lower()}
        by_person = {pid: value for pid, value in by_person.items() if pid in own}
        manual = {pid: value for pid, value in manual.items() if pid in own}
    connection.send_result(
        msg["id"],
        {
            "status": "success",
            "by_person": by_person,
            "primary_manual_required_by_person": manual,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/get_config",
        vol.Required("username"): str,
        vol.Required("device_id"): str,
    }
)
@websocket_api.async_response
async def ws_get_config(hass, connection, msg):
    username = msg["username"]
    ws_user, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    cands = await _session_own_names(hass, ws_user)

    data = await _load_config_store(hass)
    global_entry = _get_global_entry(data)
    resolved_key, resolved_person = await _resolve_session_slot_person(
        hass, data, ws_user
    )
    if resolved_person.startswith("person."):
        deduped, deduped_key = _dedupe_storage_rows_for_person(
            data,
            resolved_person,
            hass=hass,
            preferred_keep_key=_norm_username(username) or resolved_key,
        )
        if deduped:
            await _persist_config_store(hass, data)
        if deduped_key:
            resolved_key = deduped_key
    storage_key = _resolve_storage_key_from_candidates(
        data, cands, preferred=username
    )
    if resolved_key:
        storage_key = resolved_key
    if not storage_key:
        connection.send_error(
            msg["id"], "invalid_user", "Could not find your Finest account details."
        )
        return

    privileged = _username_is_configured_owner_or_co_owner(data, hass, storage_key)
    storage_dirty = _ensure_privileged_storage_row(data, storage_key, hass=hass)
    entry = data.get(storage_key)
    is_new_row = False
    if privileged:
        is_new_row = entry is None
        if is_new_row:
            data[storage_key] = _new_finest_user_storage_row(privileged=True)
            storage_dirty = True
    elif not _is_provisioned_invite_row(
        storage_key, entry if isinstance(entry, dict) else None
    ):
        connection.send_error(msg["id"], *_no_invite_error(hass, data))
        return
    if storage_dirty:
        await _persist_config_store(hass, data)
        entry = data[storage_key]

    if is_new_row:
        new_dev_id = str(msg.get("device_id", "") or "").strip()
        if new_dev_id:
            merged0 = _load_merged_config(entry)
            if _ensure_dashboard_sync_group_on_device_slot(merged0, new_dev_id):
                _normalize_config_tab_entities(merged0)
                _store_merged_config(entry, merged0)
                data[storage_key] = entry
                await _persist_config_store(hass, data)
            template = _household_dashboard_template_from_global(global_entry)
            if dts.household_template_has_layout(template):
                filtered = _filter_household_template_for_user_entry(
                    template,
                    entry,
                    unrestricted=privileged,
                    hass=hass,
                )
                if _apply_household_template_to_device_slot(
                    merged0,
                    device_id=new_dev_id,
                    template_payload=filtered,
                ):
                    _normalize_config_tab_entities(merged0)
                    _store_merged_config(entry, merged0)
                    data[storage_key] = entry
                    await _persist_config_store(hass, data)
        cfg0 = fds.build_client_config_view(
            fds.normalize_main_config(entry.get("config")),
            fds.layout_per_device(entry),
            new_dev_id,
        )
        push_info = _push_device_display_info_for_login(hass, ws_user, username)
        push_labels = _push_device_labels_for_login(hass, ws_user, username)
        registration_labels = _mobile_app_tracker_labels_by_registration(hass)
        connection.send_result(
            msg["id"],
            {
                "hasExisting": False,
                "config": cfg0,
                "dashboard_revision": _dashboard_revision(entry, new_dev_id),
                "peerDevices": [],
                "accountPushDevices": _push_devices_for_login(
                    hass, ws_user, username
                ),
                "debugDashboardSlots": _per_device_dashboard_slots_meta(
                    cfg0,
                    new_dev_id,
                    push_labels=push_labels,
                    push_info=push_info,
                    registration_labels=registration_labels,
                    sync_groups=(_dashboard_layout_root(entry).get("syncGroups") or {}),
                ),
            },
        )
        return

    if _scrub_primary_location_device_from_user_config(entry):
        data[storage_key] = entry
        await _persist_config_store(hass, data)

    active_push = _active_push_device_ids_for_username(hass, username)
    if _prune_stale_per_device_slots(entry, active_push):
        data[storage_key] = entry
        await _persist_config_store(hass, data)

    merged = _load_merged_config(entry)
    dev_id = str(msg.get("device_id", "") or "").strip()
    await scene_bootstrap.async_bootstrap_default_scenes(hass)
    sync_group_assigned = False

    if dev_id:
        pd = merged.get("perDevice")
        if not isinstance(pd, dict):
            pd = {}
            merged["perDevice"] = pd
        slot = pd.get(dev_id)
        if not isinstance(slot, dict):
            slot = {}
            pd[dev_id] = slot
        if "hapticsEnabled" not in slot:
            le = merged.get("hapticsEnabled")
            if isinstance(le, bool):
                slot["hapticsEnabled"] = le
        if "notificationsEnabled" not in slot:
            le = merged.get("notificationsEnabled")
            if isinstance(le, bool):
                slot["notificationsEnabled"] = le
        sync_group_assigned = _ensure_dashboard_sync_group_on_device_slot(
            merged, dev_id
        )

    reconcile_dirty = _reconcile_shared_dashboard_storage(merged)
    _normalize_config_tab_entities(merged)
    push_info = _push_device_display_info_for_login(hass, ws_user, username)
    push_labels = _push_device_labels_for_login(hass, ws_user, username)
    registration_labels = _mobile_app_tracker_labels_by_registration(hass)
    if reconcile_dirty or sync_group_assigned:
        _store_merged_config(entry, merged)
    ha_meta_dirty = _backfill_per_device_ha_metadata(
        entry, merged, push_info, registration_labels
    )
    if reconcile_dirty or sync_group_assigned or ha_meta_dirty:
        data[storage_key] = entry
        await _persist_config_store(hass, data)

    dbg_meta = _per_device_dashboard_slots_meta(
        merged,
        dev_id,
        push_labels=push_labels,
        push_info=push_info,
        registration_labels=registration_labels,
        sync_groups=(_dashboard_layout_root(entry).get("syncGroups") or {}),
    )
    peers = _hydrate_peer_devices_view(
        merged,
        merged.get("perDevice"),
        dev_id,
        push_labels=push_labels,
        push_info=push_info,
        registration_labels=registration_labels,
        sync_groups=(_dashboard_layout_root(entry).get("syncGroups") or {}),
    )
    connection.send_result(
        msg["id"],
        {
            "hasExisting": True,
            "config": merged,
            "dashboard_revision": _dashboard_revision(entry, dev_id),
            "peerDevices": peers,
            "accountPushDevices": _push_devices_for_login(hass, ws_user, username),
            "debugDashboardSlots": dbg_meta,
        },
    )


#: What one save_config may hold. Unbounded, a member grew their files without
#: limit (a slot per made-up device id, any key), and every Finest command and
#: the sign-in views re-read every row (LEADS-INTEGRATION-5). Far above what
#: the app writes.
SAVE_CONFIG_MAX_DEVICE_ID = 128
SAVE_CONFIG_MAX_BYTES = 512 * 1024
SAVE_CONFIG_MAX_DEVICE_SLOTS = 40
#: The whole row after the merge: each save is bounded, but unknown top-level
#: keys are kept, so a row grew by up to SAVE_CONFIG_MAX_BYTES per save
#: (FIX-REVIEW-2-INTEGRATION-7).
SAVE_CONFIG_MAX_ROW_BYTES = 8 * SAVE_CONFIG_MAX_BYTES


def _save_config_row_too_large(merged_cfg: dict) -> bool:
    try:
        return len(json.dumps(merged_cfg, default=str)) > SAVE_CONFIG_MAX_ROW_BYTES
    except (TypeError, ValueError):
        return True


def _save_config_limit_error(config, device_id: str, merged_cfg: dict) -> str:
    if len(device_id) > SAVE_CONFIG_MAX_DEVICE_ID:
        return "The device id is too long."
    try:
        size = len(json.dumps(config, default=str))
    except (TypeError, ValueError):
        return "The settings could not be read."
    if size > SAVE_CONFIG_MAX_BYTES:
        return "These settings are too large to save."
    per_device = merged_cfg.get("perDevice") if isinstance(merged_cfg, dict) else None
    if (
        isinstance(per_device, dict)
        and device_id not in per_device
        and len(per_device) >= SAVE_CONFIG_MAX_DEVICE_SLOTS
    ):
        return "Too many devices are saved for this account."
    return ""


def _dashboard_slot_write_error(entry, device_id: str, *other_ids: str, room: bool = True) -> str:
    """The save_config limits, for every other command that writes a
    dashboard slot (SEC-63).

    SEC-42 bounded ``save_config`` and nothing else. Syncing from a peer,
    leaving a sync group, the debug slots, restoring a backup and applying the
    household template each took a device id of any length and made a slot
    for it, so a member still grew their row without limit, a copy of a
    layout at a time. ``room=False`` for a command that only takes away.
    """
    for candidate in (device_id, *other_ids):
        if len(str(candidate or "")) > SAVE_CONFIG_MAX_DEVICE_ID:
            return "The device id is too long."
    if not isinstance(entry, dict):
        return ""
    try:
        per_device = _load_merged_config(entry).get("perDevice")
    except Exception:  # noqa: BLE001 - a row that cannot be read is not written to
        return "The settings could not be read."
    if (
        isinstance(per_device, dict)
        and device_id not in per_device
        and len(per_device) >= SAVE_CONFIG_MAX_DEVICE_SLOTS
    ):
        return "Too many devices are saved for this account."
    if room:
        try:
            held = len(
                json.dumps([entry.get("config"), _dashboard_layout_root(entry)], default=str)
            )
        except (TypeError, ValueError):
            return "The settings could not be read."
        if held > SAVE_CONFIG_MAX_ROW_BYTES:
            return "These settings are too large to save."
    return ""


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/save_config",
        vol.Required("username"): str,
        vol.Required("device_id"): str,
        vol.Required("config"): dict,
        # The ``dashboard_revision`` the layout in this save was changed from.
        # Gated on CAPABILITY_DASHBOARD_REVISION.
        vol.Optional("base_dashboard_revision"): str,
    }
)
@websocket_api.async_response
async def ws_save_config(hass, connection, msg):
    username = msg["username"]
    config = msg["config"]
    ws_user, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    cands = await _session_own_names(hass, ws_user)

    data = await _load_config_store(hass)
    resolved_key, resolved_person = await _resolve_session_slot_person(
        hass, data, ws_user
    )
    if resolved_person.startswith("person."):
        deduped, deduped_key = _dedupe_storage_rows_for_person(
            data,
            resolved_person,
            hass=hass,
            preferred_keep_key=_norm_username(username) or resolved_key,
        )
        if deduped:
            await _persist_config_store(hass, data)
        if deduped_key:
            resolved_key = deduped_key
    storage_key = _resolve_storage_key_from_candidates(
        data, cands, preferred=username
    )
    if resolved_key:
        storage_key = resolved_key
    if not storage_key:
        connection.send_error(
            msg["id"], "invalid_user", "Could not find your Finest account details."
        )
        return

    privileged = _username_is_configured_owner_or_co_owner(data, hass, storage_key)
    _ensure_privileged_storage_row(data, storage_key, hass=hass)
    entry = data.get(storage_key)
    if privileged:
        if entry is None:
            entry = _new_finest_user_storage_row(privileged=True)
            data[storage_key] = entry
    elif not _is_provisioned_invite_row(
        storage_key, entry if isinstance(entry, dict) else None
    ):
        connection.send_error(msg["id"], *_no_invite_error(hass, data))
        return

    if not isinstance(config, dict):
        config = {}
    _strip_primary_location_device_from_incoming_config(config)
    device_id = str(msg.get("device_id", "") or "").strip()
    # An empty device_id used to fall through to a branch that merged the whole
    # incoming ``perDevice`` map, so one client could rewrite every other
    # install's dashboard layout in a single call. No legitimate caller sends
    # one: the app resolves it from ``ensureDeviceId()`` before every save.
    if not device_id:
        connection.send_error(
            msg["id"], "invalid_device", "The device is missing."
        )
        return
    layout_changed_elsewhere = (
        "base_dashboard_revision" in msg
        and msg["base_dashboard_revision"] != _dashboard_revision(entry, device_id)
    )
    merged_cfg = _load_merged_config(entry)
    limit_error = _save_config_limit_error(config, device_id, merged_cfg)
    if limit_error:
        connection.send_error(msg["id"], "too_large", limit_error)
        return
    saved_haptics = merged_cfg.get("hapticsEnabled")
    saved_notifications = merged_cfg.get("notificationsEnabled")
    incoming_full = dict(config)
    # Who a row belongs to is never part of its dashboard config.
    for identity_key in ("username", "person_entity_id", "user_type"):
        incoming_full.pop(identity_key, None)
    incoming_pd = incoming_full.pop("perDevice", None)
    layout_from_top = _extract_dashboard_layout_from_top_level(incoming_full)
    incoming_inc_slot = (
        incoming_pd.get(device_id) if isinstance(incoming_pd, dict) and device_id else None
    )
    incoming_touched_layout = _incoming_payload_touched_layout(
        incoming_inc_slot if isinstance(incoming_inc_slot, dict) else None,
        layout_from_top,
    )

    old_pd = (
        copy.deepcopy(merged_cfg.get("perDevice"))
        if isinstance(merged_cfg.get("perDevice"), dict)
        else {}
    )
    merged_cfg.update(incoming_full)
    merged_pd = fcfg.merge_per_device_slot(
        old_pd, incoming_pd, layout_from_top, device_id
    )
    merged_cfg["perDevice"] = merged_pd
    if _save_config_row_too_large(merged_cfg):
        connection.send_error(
            msg["id"], "too_large", "These settings are too large to save."
        )
        return

    if device_id:
        slot = merged_cfg["perDevice"].setdefault(device_id, {})
        if not isinstance(slot, dict):
            slot = {}
            merged_cfg["perDevice"][device_id] = slot
        if "hapticsEnabled" not in slot:
            v = saved_haptics
            if isinstance(v, bool):
                slot["hapticsEnabled"] = v
        if "notificationsEnabled" not in slot:
            v = saved_notifications
            if isinstance(v, bool):
                slot["notificationsEnabled"] = v

    layout_stale_reverted = False
    if device_id and incoming_touched_layout:
        if layout_changed_elsewhere:
            # The same layout as the stored one is this device's own save again,
            # whose answer never reached it. Compared the way it is stored.
            sent = {"perDevice": {device_id: copy.deepcopy(merged_cfg["perDevice"][device_id])}}
            _normalize_config_tab_entities(sent)
            layout_changed_elsewhere = _layout_revision(
                sent["perDevice"], device_id
            ) != _dashboard_revision(entry, device_id)
        if layout_changed_elsewhere:
            _keep_stored_layout(entry, merged_cfg, device_id)
            layout_stale_reverted = True
        elif "base_dashboard_revision" not in msg:
            layout_stale_reverted = _resolve_stale_sync_group_layout_save(
                entry, merged_cfg, device_id
            )
        slot = merged_cfg["perDevice"].get(device_id)
        if (
            isinstance(slot, dict)
            and not layout_stale_reverted
            and _bundle_has_layout(_layout_bundle_from_device(merged_cfg["perDevice"], device_id))
            and _layout_updated_at_from_slot(slot) <= 0
        ):
            slot["dashboardLayoutUpdatedAt"] = time.time()
            merged_cfg["perDevice"][device_id] = slot

    if device_id and incoming_touched_layout and not layout_stale_reverted:
        bundle = _layout_bundle_from_device(merged_cfg["perDevice"], device_id)
        if _bundle_has_layout(bundle):
            _persist_layout_bundle_to_sync_group(entry, merged_cfg, device_id, bundle)

    _reconcile_shared_dashboard_storage(merged_cfg)
    _normalize_config_tab_entities(merged_cfg)
    if "hiddenEntityPhotoIds" in merged_cfg:
        raw_hidden = merged_cfg.get("hiddenEntityPhotoIds")
        if isinstance(raw_hidden, list):
            seen_hidden: set[str] = set()
            normalized_hidden: list[str] = []
            for item in raw_hidden:
                eid = feps.normalize_entity_photo_entity_id(item)
                if eid and eid not in seen_hidden:
                    seen_hidden.add(eid)
                    normalized_hidden.append(eid)
            merged_cfg["hiddenEntityPhotoIds"] = normalized_hidden
        else:
            merged_cfg["hiddenEntityPhotoIds"] = []

    incoming_display_name = str(merged_cfg.get("display_name") or "").strip()
    if incoming_display_name:
        merged_cfg.pop("display_name", None)

    _backfill_per_device_ha_metadata(
        entry,
        merged_cfg,
        _push_device_display_info_for_login(hass, ws_user, username),
        _mobile_app_tracker_labels_by_registration(hass),
    )
    _store_merged_config(entry, merged_cfg)
    if incoming_display_name:
        # Only an owner or co-owner renames themselves here, and never to a
        # name another person has (LEADS-INTEGRATION-4): a member who took
        # another's name took over their scenes, and the People list showed
        # two of them. Members' renames are the owner's (Change access).
        _, rename_code, _rename_err = await _authorize_owner_or_error(
            hass, connection, msg, username
        )
        if rename_code or _invite_display_name_in_use(
            data, incoming_display_name, exclude_person_entity_id=f"person.{storage_key}"
        ):
            incoming_display_name = ""
    if incoming_display_name:
        prior_slot_name = str(entry.get("display_name") or "").strip()
        if prior_slot_name != incoming_display_name:
            entry["display_name"] = incoming_display_name
            entry["updated_at"] = time.time()
    data[storage_key] = entry

    await _persist_config_store(hass, data)
    if incoming_display_name:
        person_id = f"person.{storage_key}"
        await _set_person_name(
            hass,
            person_id,
            incoming_display_name,
            user_id=str(getattr(ws_user, "id", "") or ""),
        )
    hass.bus.async_fire(
        "finest_app_dashboard_config_updated",
        {"storage_key": storage_key},
    )
    result: dict = {
        "status": "success",
        "dashboard_revision": _dashboard_revision(entry, device_id),
    }
    if layout_stale_reverted:
        result["layoutStaleRejected"] = True
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/sync_dashboard_layout_from_peer",
        vol.Required("username"): str,
        vol.Required("device_id"): str,
        vol.Optional("source_device_id", default=""): str,
        vol.Optional("source_sync_group_id", default=""): str,
    }
)
@websocket_api.async_response
async def ws_sync_dashboard_layout_from_peer(hass, connection, msg):
    username = msg["username"]
    ws_user, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    cands = await _session_own_names(hass, ws_user)

    device_id = str(msg.get("device_id", "") or "").strip()
    source_id = str(msg.get("source_device_id", "") or "").strip()
    source_gid = str(msg.get("source_sync_group_id", "") or "").strip()
    if not device_id:
        connection.send_error(
            msg["id"], "invalid_devices", "The device is missing."
        )
        return
    if source_gid:
        if source_id and source_id == device_id:
            connection.send_error(
                msg["id"],
                "invalid_devices",
                "Choose a different device to sync from.",
            )
            return
    elif not source_id or device_id == source_id:
        connection.send_error(
            msg["id"],
            "invalid_devices",
            "Choose a device to sync from.",
        )
        return

    data = await _load_config_store(hass)
    storage_key = _resolve_storage_key_from_candidates(
        data, cands, preferred=username
    )
    if not storage_key:
        connection.send_error(
            msg["id"], "invalid_user", "Could not find your Finest account details."
        )
        return

    entry = data.get(storage_key)
    if not isinstance(entry, dict):
        connection.send_error(msg["id"], "not_found", "This account is not set up in Finest yet.")
        return

    limit_error = _dashboard_slot_write_error(entry, device_id, source_id)
    if limit_error:
        connection.send_error(msg["id"], "too_large", limit_error)
        return

    merged_cfg = _load_merged_config(entry)
    pd = merged_cfg.get("perDevice")
    if not isinstance(pd, dict):
        pd = {}
        merged_cfg["perDevice"] = pd

    old_joiner_gid = ""
    _pre_slot = pd.get(device_id)
    if isinstance(_pre_slot, dict):
        old_joiner_gid = str(_pre_slot.get("dashboardSyncGroupId") or "").strip()

    if source_gid:
        joined = _join_dashboard_sync_group_by_id(
            entry, merged_cfg, source_gid, device_id
        )
    else:
        joined = _join_dashboard_sync_group_from_peer(
            entry, merged_cfg, source_id, device_id
        )
    if not joined:
        connection.send_error(
            msg["id"],
            "source_missing",
            "Source device has no saved layout to sync.",
        )
        return

    _reconcile_shared_dashboard_storage(merged_cfg)
    _normalize_config_tab_entities(merged_cfg)
    _store_merged_config(entry, merged_cfg)
    if old_joiner_gid:
        _maybe_dissolve_empty_dashboard_sync_group(entry, old_joiner_gid)
    data[storage_key] = entry

    await _persist_config_store(hass, data)
    hass.bus.async_fire(
        "finest_app_dashboard_config_updated",
        {"storage_key": storage_key},
    )
    connection.send_result(msg["id"], {"status": "success"})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/delete_dashboard_device_layout",
        vol.Required("username"): str,
        vol.Required("device_id"): str,
        vol.Required("target_device_id"): str,
    }
)
@websocket_api.async_response
async def ws_delete_dashboard_device_layout(hass, connection, msg):
    username = msg["username"]
    ws_user, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    cands = await _session_own_names(hass, ws_user)

    target_id = str(msg.get("target_device_id", "") or "").strip()
    if not target_id:
        connection.send_error(
            msg["id"], "invalid_target", "No device was selected."
        )
        return

    caller_id = str(msg.get("device_id", "") or "").strip()
    if caller_id and target_id == caller_id:
        connection.send_error(
            msg["id"],
            "layout_in_use",
            "You cannot remove the layout of the device you are using.",
        )
        return

    data = await _load_config_store(hass)
    storage_key = _resolve_storage_key_from_candidates(
        data, cands, preferred=username
    )
    if not storage_key:
        connection.send_error(
            msg["id"], "invalid_user", "Could not find your Finest account details."
        )
        return

    entry = data.get(storage_key)
    if not isinstance(entry, dict):
        connection.send_error(msg["id"], "not_found", "This account is not set up in Finest yet.")
        return

    changed = _remove_dashboard_per_device_install(entry, target_id)

    if changed:
        data[storage_key] = entry
        await _persist_config_store(hass, data)
        hass.bus.async_fire(
            "finest_app_dashboard_config_updated",
            {"storage_key": storage_key},
        )
    connection.send_result(msg["id"], {"status": "success"})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/unlink_dashboard_layout_sync",
        vol.Required("username"): str,
        vol.Required("device_id"): str,
        vol.Optional("for_session_end"): bool,
        vol.Optional("immediate_full_cleanup"): bool,
    }
)
@websocket_api.async_response
async def ws_unlink_dashboard_layout_sync(hass, connection, msg):
    """Layout sync membership changes.

    Default (in-app Leave): new solo ``dashboardSyncGroupId`` when the group had 2+
    members; ``solo_sync_group`` error when alone.

    ``for_session_end`` (soft logout): prune installs whose push-disconnect grace
    expired; does **not** remove this device from its sync group.

    ``immediate_full_cleanup`` (clear-cache / wipe logout): remove this device's
    ``perDevice`` row (leave sync + debug listings), then prune.
    """
    username = msg["username"]
    ws_user, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    cands = await _session_own_names(hass, ws_user)

    device_id = str(msg.get("device_id", "") or "").strip()
    if not device_id:
        connection.send_error(
            msg["id"], "invalid_device", "The device is missing."
        )
        return

    data = await _load_config_store(hass)
    storage_key = _resolve_storage_key_from_candidates(
        data, cands, preferred=username
    )
    if not storage_key:
        connection.send_error(
            msg["id"], "invalid_user", "Could not find your Finest account details."
        )
        return

    entry = data.get(storage_key)
    if not isinstance(entry, dict):
        connection.send_error(msg["id"], "not_found", "This account is not set up in Finest yet.")
        return

    limit_error = _dashboard_slot_write_error(entry, device_id, room=False)
    if limit_error:
        connection.send_error(msg["id"], "too_large", limit_error)
        return

    for_session_end = bool(msg.get("for_session_end", False))
    immediate_full = bool(msg.get("immediate_full_cleanup", False))
    changed = False

    if immediate_full:
        if _remove_dashboard_per_device_install(entry, device_id):
            changed = True
        active = _active_push_device_ids_for_username(hass, username)
        if _prune_stale_per_device_slots(entry, active):
            changed = True
    elif for_session_end:
        active = _active_push_device_ids_for_username(hass, username)
        if _prune_stale_per_device_slots(entry, active):
            changed = True
    else:
        err = _apply_dashboard_layout_sync_user_leave_group(entry, device_id)
        if err == "not_found":
            connection.send_error(msg["id"], "not_found", "This account is not set up in Finest yet.")
            return
        if err == "solo_sync_group":
            connection.send_error(
                msg["id"],
                "solo_sync_group",
                "This is the only device syncing this layout. Sync another device first.",
            )
            return
        changed = True

    if changed:
        data[storage_key] = entry
        await _persist_config_store(hass, data)
        hass.bus.async_fire(
            "finest_app_dashboard_config_updated",
            {"storage_key": storage_key},
        )
    connection.send_result(msg["id"], {"status": "success"})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/save_debug_dashboard_slot",
        vol.Required("username"): str,
        vol.Required("device_id"): str,
        vol.Optional("label"): str,
    }
)
@websocket_api.async_response
async def ws_save_debug_dashboard_slot(hass, connection, msg):
    """Persist this device's effective dashboard into its perDevice slot (+ debug timestamp)."""
    username = msg["username"]
    ws_user, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    cands = await _session_own_names(hass, ws_user)

    device_id = str(msg.get("device_id", "") or "").strip()
    if not device_id:
        connection.send_error(
            msg["id"], "invalid_device", "The device is missing."
        )
        return

    label = str(msg.get("label") or "").strip()

    data = await _load_config_store(hass)
    storage_key = _resolve_storage_key_from_candidates(
        data, cands, preferred=username
    )
    if not storage_key:
        connection.send_error(
            msg["id"], "invalid_user", "Could not find your Finest account details."
        )
        return

    entry = data.get(storage_key)
    if not isinstance(entry, dict):
        connection.send_error(msg["id"], "not_found", "This account is not set up in Finest yet.")
        return

    limit_error = _dashboard_slot_write_error(entry, device_id)
    if limit_error:
        connection.send_error(msg["id"], "too_large", limit_error)
        return

    merged = _load_merged_config(entry)
    pd = merged.setdefault("perDevice", {})
    if not isinstance(pd.get(device_id), dict):
        pd[device_id] = {}

    pd_m = merged.get("perDevice")
    if not isinstance(pd_m, dict):
        pd_m = {}
    snap = _effective_layout_snapshot_for_device(merged, pd_m, device_id)
    if not _bundle_has_layout(snap):
        connection.send_error(
            msg["id"],
            "no_layout",
            "Nothing to save.",
        )
        return

    if not _apply_debug_layout_snapshot_to_device(merged, pd_m, device_id, snap):
        connection.send_error(
            msg["id"],
            "save_failed",
            "Could not save the layout.",
        )
        return
    slot_fin = pd_m[device_id]
    if isinstance(slot_fin, dict):
        slot_fin["layoutDebugSavedAt"] = time.time()
        if label:
            slot_fin["layoutDebugLabel"] = label
        elif "layoutDebugLabel" in slot_fin:
            del slot_fin["layoutDebugLabel"]

    bundle = _layout_bundle_from_device(pd_m, device_id)
    if _bundle_has_layout(bundle):
        _persist_layout_bundle_to_sync_group(entry, merged, device_id, bundle)
    _normalize_config_tab_entities(merged)
    _store_merged_config(entry, merged)
    data[storage_key] = entry

    await _persist_config_store(hass, data)
    hass.bus.async_fire(
        "finest_app_dashboard_config_updated",
        {"storage_key": storage_key},
    )
    connection.send_result(msg["id"], {"status": "success"})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/apply_debug_dashboard_slot",
        vol.Required("username"): str,
        vol.Required("device_id"): str,
        vol.Optional("source_device_id", default=""): str,
        vol.Optional("source_sync_group_id", default=""): str,
    }
)
@websocket_api.async_response
async def ws_apply_debug_dashboard_slot(hass, connection, msg):
    username = msg["username"]
    ws_user, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    cands = await _session_own_names(hass, ws_user)

    device_id = str(msg.get("device_id", "") or "").strip()
    if not device_id:
        connection.send_error(
            msg["id"], "invalid_device", "The device is missing."
        )
        return

    source_id = str(msg.get("source_device_id", "") or "").strip()
    source_gid = str(msg.get("source_sync_group_id", "") or "").strip()
    if source_gid:
        if source_id and source_id == device_id:
            connection.send_error(
                msg["id"],
                "invalid_source",
                "Choose a different device to sync from.",
            )
            return
    elif not source_id:
        connection.send_error(
            msg["id"],
            "invalid_source",
            "Choose a device to sync from.",
        )
        return
    elif source_id == device_id:
        connection.send_error(
            msg["id"], "invalid_source", "Choose a different device to sync from.",
        )
        return

    data = await _load_config_store(hass)
    storage_key = _resolve_storage_key_from_candidates(
        data, cands, preferred=username
    )
    if not storage_key:
        connection.send_error(
            msg["id"], "invalid_user", "Could not find your Finest account details."
        )
        return

    entry = data.get(storage_key)
    if not isinstance(entry, dict):
        connection.send_error(msg["id"], "not_found", "This account is not set up in Finest yet.")
        return

    limit_error = _dashboard_slot_write_error(entry, device_id, source_id)
    if limit_error:
        connection.send_error(msg["id"], "too_large", limit_error)
        return

    merged_cfg = _load_merged_config(entry)
    pd = merged_cfg.setdefault("perDevice", {})
    if not isinstance(pd.get(device_id), dict):
        pd[device_id] = {}

    old_joiner_gid_dbg = ""
    _pre_dbg = pd.get(device_id)
    if isinstance(_pre_dbg, dict):
        old_joiner_gid_dbg = str(
            _pre_dbg.get("dashboardSyncGroupId") or ""
        ).strip()

    if source_gid:
        root_sg = _dashboard_layout_root(entry).get("syncGroups") or {}
        blob = root_sg.get(source_gid) if isinstance(root_sg, dict) else None
        snap = copy.deepcopy(blob) if isinstance(blob, dict) else {}
        snap.pop(fsg.SYNC_GROUP_EMPTIED_AT_KEY, None)
    else:
        snap = _effective_layout_snapshot_for_device(merged_cfg, pd, source_id)
    if not _bundle_has_layout(snap):
        connection.send_error(
            msg["id"],
            "empty_slot",
            "That device has no saved grid to load.",
        )
        return
    if not _apply_debug_layout_snapshot_to_device(merged_cfg, pd, device_id, snap):
        connection.send_error(
            msg["id"],
            "apply_failed",
            "Could not apply layout.",
        )
        return

    if source_gid:
        joined = _join_dashboard_sync_group_by_id(
            entry, merged_cfg, source_gid, device_id
        )
    else:
        joined = _join_dashboard_sync_group_from_peer(
            entry, merged_cfg, source_id, device_id
        )
    if not joined:
        connection.send_error(
            msg["id"],
            "apply_failed",
            "Could not start syncing the layout with that device.",
        )
        return

    _reconcile_shared_dashboard_storage(merged_cfg)
    _normalize_config_tab_entities(merged_cfg)
    _store_merged_config(entry, merged_cfg)
    if old_joiner_gid_dbg:
        _maybe_dissolve_empty_dashboard_sync_group(entry, old_joiner_gid_dbg)
    data[storage_key] = entry

    await _persist_config_store(hass, data)
    hass.bus.async_fire(
        "finest_app_dashboard_config_updated",
        {"storage_key": storage_key},
    )
    connection.send_result(msg["id"], {"status": "success"})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/restore_dashboard_backup",
        vol.Required("username"): str,
        vol.Required("device_id"): str,
        vol.Required("backup_id"): str,
    }
)
@websocket_api.async_response
async def ws_restore_dashboard_backup(hass, connection, msg):
    username = msg["username"]
    ws_user, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        connection.send_error(msg["id"], code, err)
        return
    cands = await _session_own_names(hass, ws_user)

    device_id = str(msg.get("device_id", "") or "").strip()
    backup_id = str(msg.get("backup_id", "") or "").strip()
    if not device_id:
        connection.send_error(
            msg["id"], "invalid_device", "The device is missing."
        )
        return
    if not backup_id:
        connection.send_error(
            msg["id"], "invalid_backup", "No backup was selected."
        )
        return

    backup_stores = await fbackup.async_load_snapshot(hass, backup_id)
    if not isinstance(backup_stores, dict):
        connection.send_error(msg["id"], "not_found", "Backup not found.")
        return

    snap = fbackup.extract_user_dashboard_restore_snapshot(
        backup_stores, username, device_id
    )
    if not isinstance(snap, dict):
        connection.send_error(
            msg["id"],
            "empty_backup",
            "That backup has no dashboard layout for this device.",
        )
        return

    data = await _load_config_store(hass)
    storage_key = _resolve_storage_key_from_candidates(
        data, cands, preferred=username
    )
    if not storage_key:
        connection.send_error(
            msg["id"], "invalid_user", "Could not find your Finest account details."
        )
        return

    entry = data.get(storage_key)
    if not isinstance(entry, dict):
        connection.send_error(msg["id"], "not_found", "This account is not set up in Finest yet.")
        return

    limit_error = _dashboard_slot_write_error(entry, device_id)
    if limit_error:
        connection.send_error(msg["id"], "too_large", limit_error)
        return

    merged_cfg = _load_merged_config(entry)
    pd = merged_cfg.setdefault("perDevice", {})
    if not isinstance(pd.get(device_id), dict):
        pd[device_id] = {}

    if not _apply_debug_layout_snapshot_to_device(merged_cfg, pd, device_id, snap):
        connection.send_error(
            msg["id"],
            "apply_failed",
            "Could not apply backup layout.",
        )
        return

    bundle = _layout_bundle_from_device(merged_cfg["perDevice"], device_id)
    if _bundle_has_layout(bundle):
        _persist_layout_bundle_to_sync_group(entry, merged_cfg, device_id, bundle)

    _reconcile_shared_dashboard_storage(merged_cfg)
    _normalize_config_tab_entities(merged_cfg)
    _store_merged_config(entry, merged_cfg)
    data[storage_key] = entry

    await _persist_config_store(hass, data)
    hass.bus.async_fire(
        "finest_app_dashboard_config_updated",
        {"storage_key": storage_key},
    )
    connection.send_result(msg["id"], {"status": "success"})












