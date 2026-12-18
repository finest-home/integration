"""Daily Finest storage snapshots, scoped restore, and diff preview."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from homeassistant.helpers.storage import Store

from . import automation_notification_storage as fnotif
from . import config_storage as fcfg
from . import dashboard_storage as fds
from . import entity_photos_storage as feps
from . import passkey_auth as pkauth
from . import scheduled_toggle_storage as ftoggles
from . import sync_group_storage as fsg

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"
BACKUP_MANIFEST_VERSION = 2
SNAPSHOT_VERSION = 2
DEFAULT_MAX_AUTOMATED_BACKUPS = 7
DEFAULT_SCHEDULE_HOUR = 1
DEFAULT_SCHEDULE_MINUTE = 0
BACKUP_KIND_AUTOMATED = "automated"
BACKUP_KIND_MANUAL = "manual"

STORAGE_KEY_PUSH_TOKENS = f"{fcfg.STORAGE_SUBDIR_FINEST}/push"
STORAGE_KEY_ENTITY_LABELS = f"{fcfg.STORAGE_SUBDIR_FINEST}/entity_labels"
STORAGE_KEY_ENTITY_PHOTOS = feps.STORAGE_KEY_ENTITY_PHOTOS

YAML_FILE_AUTOMATIONS = "automations.yaml"
YAML_FILE_SCENES = "scenes.yaml"
YAML_FILE_CONFIGURATION = "configuration.yaml"
YAML_FILE_FINEST_WEBRTC_PACKAGE = "packages/finest_webrtc.yaml"

#: Secrets in the Finest global settings that never go into a snapshot, as
#: the path to the field. A snapshot can leave the box (cloud upload, the
#: operator panel's download), and none is needed to rebuild a home: the home
#: token is the cloud's credential for this home (stats_settings.
#: CONF_STATS_SETTINGS / CONF_STATS_HOME_TOKEN), the TURN password Coturn's
#: (go2rtc_coturn.CONF_WEBRTC_TURN_SETTINGS; the installation relay's and the
#: own-home add-on relay's alike), and the relay password the owner's own TURN
#: server's (camera_relay.CONF_CAMERA_RELAY, mode "own").
#: A restore keeps the current values.
GLOBAL_SECRET_FIELDS = (
    ("stats_settings", "stats_home_token"),
    ("webrtc_turn_settings", "turn_password"),
    ("camera_relay", "own", "password"),
)
#: Stands in for the TURN credential in the YAML file go2rtc_coturn writes;
#: a YAML restore puts the current password back in its place.
TURN_CREDENTIAL_PLACEHOLDER = "finest-backup:turn-password-left-out"
_TURN_CREDENTIAL_YAML_FILES = frozenset({"packages/finest_webrtc.yaml"})
_YAML_CREDENTIAL_LINE_RE = re.compile(r"^([ \t-]*credential:[ \t]*).*$", re.MULTILINE)

BACKUPS_DIR_NAME = "backups"
MANIFEST_FILE = "manifest.json"
SNAPSHOTS_DIR = "snapshots"

SCOPE_FULL = "full"
SCOPE_GLOBAL_SETTINGS = "global_settings"
SCOPE_USERS_PROFILES = "users_profiles"
SCOPE_DASHBOARD_LAYOUTS = "dashboard_layouts"
SCOPE_INVITES_SESSION_SIGNALS = "invites_session_signals"
SCOPE_LABELS_PHOTOS = "labels_photos"
SCOPE_PUSH_TOKENS = "push_tokens"

VALID_SCOPES = frozenset(
    {
        SCOPE_FULL,
        SCOPE_GLOBAL_SETTINGS,
        SCOPE_USERS_PROFILES,
        SCOPE_DASHBOARD_LAYOUTS,
        SCOPE_INVITES_SESSION_SIGNALS,
        SCOPE_LABELS_PHOTOS,
        SCOPE_PUSH_TOKENS,
    }
)

SCOPE_LABELS = {
    SCOPE_FULL: "Full config",
    SCOPE_GLOBAL_SETTINGS: "Global settings",
    SCOPE_USERS_PROFILES: "User profiles",
    SCOPE_DASHBOARD_LAYOUTS: "Dashboard layouts",
    SCOPE_INVITES_SESSION_SIGNALS: "Invites & session signals",
    SCOPE_LABELS_PHOTOS: "Labels & photos",
    SCOPE_PUSH_TOKENS: "Push tokens",
}

INVITE_PROFILE_KEYS = frozenset(
    {
        "user_type",
        "permissions_mode",
        "revoked",
        "account_on_hold",
        "show_resident_list",
        "show_guest_list",
        "person_entity_id",
        "display_name",
        "username",
        "hold_reason",
        "invite_consumed",
        "invite_expires_at",
        "invite_qr_payload",
        "invite_qr_generated_at",
        "picture",
        "updated_at",
    }
)

_USER_PROFILE_STORE_RE = re.compile(
    rf"^{re.escape(fcfg.STORAGE_SUBDIR_FINEST)}/users/[^/]+/profile$"
)
_USER_DASHBOARD_STORE_RE = re.compile(
    rf"^{re.escape(fcfg.STORAGE_SUBDIR_FINEST)}/users/[^/]+/dashboard$"
)

_SHARED_LAYOUT_KEYS = frozenset(
    k for k in fds._DASHBOARD_LAYOUT_ROOT_KEYS if k != "themeIndex"
) | frozenset({"dashboardLayoutUpdatedAt"})


def _backups_root(hass) -> Path:
    return Path(hass.config.config_dir) / ".storage" / fcfg.STORAGE_SUBDIR_FINEST / BACKUPS_DIR_NAME


def _manifest_path(hass) -> Path:
    return _backups_root(hass) / MANIFEST_FILE


def _config_relative_path(config_dir: str, rel_path: str) -> Path | None:
    """Resolve ``rel_path`` under ``config_dir``, or None if it escapes.

    Snapshot keys are only ever produced by this module, so nothing hostile reaches
    here today. It is still validated because the cost of being wrong is writing to
    any path Home Assistant can -- ``configuration.yaml`` or ``custom_components/`` --
    and because `_restore_yaml_files_sync` has no caller yet, so whoever wires it up
    will not be the person who reasoned about its inputs.
    """
    if not isinstance(rel_path, str) or not rel_path.strip():
        return None
    candidate = Path(rel_path)
    if candidate.is_absolute():
        return None
    root = Path(config_dir).resolve()
    try:
        resolved = (root / candidate).resolve()
        resolved.relative_to(root)
    except (ValueError, OSError):
        return None
    return resolved


def _is_safe_storage_key(storage_key: str) -> bool:
    """Home Assistant maps a store key onto a path under ``.storage``."""
    if not isinstance(storage_key, str) or not storage_key.strip():
        return False
    if storage_key.startswith("/") or "\\" in storage_key:
        return False
    return ".." not in Path(storage_key).parts


def _snapshot_path(hass, backup_id: str) -> Path:
    safe = re.sub(r"[^0-9A-Za-z_-]+", "", str(backup_id or ""))
    return _backups_root(hass) / SNAPSHOTS_DIR / f"{safe}.json"


def _canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), default=str)


def stable_hash(data: Any) -> str:
    payload = _canonical_json(data)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def invalidate_split_store_cache(hass) -> None:
    root = hass.data.get(DOMAIN, {})
    if isinstance(root, dict):
        root.pop("finest_split_stores", None)


def default_backup_settings() -> dict:
    return {
        "enabled": True,
        "max_automated_backups": DEFAULT_MAX_AUTOMATED_BACKUPS,
        "schedule_hour": DEFAULT_SCHEDULE_HOUR,
        "schedule_minute": DEFAULT_SCHEDULE_MINUTE,
        "cloud_upload_enabled": False,
    }


def normalize_backup_settings(raw: dict | None) -> dict:
    base = default_backup_settings()
    if not isinstance(raw, dict):
        return base
    if "enabled" in raw:
        base["enabled"] = bool(raw.get("enabled"))
    if "cloud_upload_enabled" in raw:
        base["cloud_upload_enabled"] = bool(raw.get("cloud_upload_enabled"))
    try:
        max_n = int(raw.get("max_automated_backups", base["max_automated_backups"]))
    except (TypeError, ValueError):
        max_n = DEFAULT_MAX_AUTOMATED_BACKUPS
    base["max_automated_backups"] = min(30, max(1, max_n))
    try:
        hour = int(raw.get("schedule_hour", base["schedule_hour"]))
    except (TypeError, ValueError):
        hour = DEFAULT_SCHEDULE_HOUR
    try:
        minute = int(raw.get("schedule_minute", base["schedule_minute"]))
    except (TypeError, ValueError):
        minute = DEFAULT_SCHEDULE_MINUTE
    base["schedule_hour"] = min(23, max(0, hour))
    base["schedule_minute"] = min(59, max(0, minute))
    return base


def _default_manifest() -> dict:
    return {
        "version": BACKUP_MANIFEST_VERSION,
        "settings": default_backup_settings(),
        "automated_entries": [],
        "manual_entries": [],
    }


def _normalize_manifest(raw: dict) -> dict:
    if not isinstance(raw, dict):
        return _default_manifest()
    out = _default_manifest()
    out["version"] = BACKUP_MANIFEST_VERSION
    out["settings"] = normalize_backup_settings(raw.get("settings"))
    auto = raw.get("automated_entries")
    manual = raw.get("manual_entries")
    out["automated_entries"] = auto if isinstance(auto, list) else []
    out["manual_entries"] = manual if isinstance(manual, list) else []
    return out


def _read_json_file_sync(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        _LOGGER.warning("Finest backup: could not read the file %s", path)
        return None
    return raw if isinstance(raw, dict) else None


def _write_json_file_sync(path: Path, data: dict) -> None:
    """Whole or not at all, and readable by Home Assistant's user only: a cut
    during the write lost the list of backups and their settings (INTU-4)."""
    from homeassistant.util.file import write_utf8_file_atomic  # noqa: PLC0415

    path.parent.mkdir(parents=True, exist_ok=True)
    write_utf8_file_atomic(
        str(path),
        json.dumps(data, indent=2, sort_keys=True, default=str) + "\n",
        private=True,
    )


async def _async_read_json_file(hass, path: Path) -> dict | None:
    return await hass.async_add_executor_job(_read_json_file_sync, path)


async def _async_write_json_file(hass, path: Path, data: dict) -> None:
    await hass.async_add_executor_job(_write_json_file_sync, path, data)


async def _async_delete_file(hass, path: Path) -> None:
    def _delete() -> None:
        if path.is_file():
            path.unlink(missing_ok=True)

    await hass.async_add_executor_job(_delete)


def _manifest_from_snapshots_sync(hass) -> dict:
    """The list again, from the backups that are there. Their settings are gone."""
    manifest = _default_manifest()
    folder = _backups_root(hass) / SNAPSHOTS_DIR
    if not folder.is_dir():
        return manifest
    rows = []
    for path in folder.glob("*.json"):
        created = datetime.fromtimestamp(path.stat().st_mtime)
        # No hash: the next daily backup is made instead of skipped as unchanged.
        rows.append({"id": path.stem, "created_at": created.isoformat(timespec="seconds"), "full_hash": ""})
    rows.sort(key=lambda row: row["created_at"], reverse=True)
    for row in rows:
        kind = "manual_entries" if row["id"].startswith("manual-") else "automated_entries"
        manifest[kind].append(row)
    if rows and _manifest_path(hass).is_file():
        _LOGGER.warning(
            "Finest backup: the list of backups could not be read and was made "
            "again from the %d backups on disk. Check the backup settings",
            len(rows),
        )
    return manifest


async def _async_load_manifest(hass) -> dict:
    raw = await _async_read_json_file(hass, _manifest_path(hass))
    if not isinstance(raw, dict):
        return await hass.async_add_executor_job(_manifest_from_snapshots_sync, hass)
    return _normalize_manifest(raw)


async def _async_save_manifest(hass, manifest: dict) -> None:
    await _async_write_json_file(hass, _manifest_path(hass), manifest)


async def async_get_backup_settings(hass) -> dict:
    manifest = await _async_load_manifest(hass)
    return normalize_backup_settings(manifest.get("settings"))


async def async_save_backup_settings(hass, settings: dict | None) -> dict:
    manifest = await _async_load_manifest(hass)
    manifest["settings"] = normalize_backup_settings(settings)
    manifest["version"] = BACKUP_MANIFEST_VERSION
    # Apply retention immediately when keep-N is lowered (do not wait for
    # the next daily create, which may skip when config is unchanged).
    await _async_apply_automated_retention(hass, manifest)
    await _async_save_manifest(hass, manifest)
    return manifest["settings"]


async def _async_apply_automated_retention(hass, manifest: dict) -> None:
    """Delete local automated snapshots beyond settings.max_automated_backups."""
    settings = normalize_backup_settings(manifest.get("settings"))
    max_count = settings["max_automated_backups"]
    automated, _manual = _entry_lists(manifest)
    if len(automated) <= max_count:
        return
    await _prune_automated_entries(hass, automated, max_count)
    manifest["automated_entries"] = automated[:max_count]
    manifest["settings"] = settings


def _entry_lists(manifest: dict) -> tuple[list, list]:
    auto = manifest.get("automated_entries")
    manual = manifest.get("manual_entries")
    if not isinstance(auto, list):
        auto = []
        manifest["automated_entries"] = auto
    if not isinstance(manual, list):
        manual = []
        manifest["manual_entries"] = manual
    return auto, manual


def _normalize_entry_row(row: dict, *, kind: str) -> dict | None:
    if not isinstance(row, dict):
        return None
    backup_id = str(row.get("id") or "").strip()
    if not backup_id:
        return None
    return {
        "id": backup_id,
        "created_at": str(row.get("created_at") or ""),
        "full_hash": str(row.get("full_hash") or ""),
        "kind": kind,
    }


async def _known_store_keys(hass) -> list[str]:
    keys = [
        fcfg.STORAGE_KEY_CONFIG,
        fcfg.STORAGE_KEY_SESSION_SIGNALS,
        STORAGE_KEY_PUSH_TOKENS,
        STORAGE_KEY_ENTITY_LABELS,
        STORAGE_KEY_ENTITY_PHOTOS,
        fnotif.STORAGE_KEY_AUTOMATION_NOTIFICATIONS,
        ftoggles.STORAGE_KEY_SCHEDULED_TOGGLES,
    ]
    config_store = fcfg.get_store(hass, DOMAIN, fcfg.STORAGE_KEY_CONFIG)
    raw_config = await config_store.async_load() or {}
    global_entry = fcfg.get_global_entry(raw_config if isinstance(raw_config, dict) else {})
    user_keys = global_entry.get(fcfg.CONF_USER_STORAGE_KEYS)
    if isinstance(user_keys, list):
        seen: set[str] = set()
        for raw_key in user_keys:
            un = fcfg.norm_username(str(raw_key or ""))
            if not un or un in seen:
                continue
            seen.add(un)
            keys.append(fcfg.user_profile_store_key(un))
            keys.append(fcfg.user_dashboard_store_key(un))
    return keys


def _secret_block(
    global_entry: dict[str, Any], path: tuple[str, ...], *, create: bool = False
) -> dict[str, Any] | None:
    """The dict that holds the field ``path`` ends in, or None when it is not there."""
    block = global_entry
    for part in path[:-1]:
        inner = block.get(part)
        if not isinstance(inner, dict):
            if not create:
                return None
            inner = {}
            block[part] = inner
        block = inner
    return block


def _global_secret_values(stores: dict[str, Any]) -> dict[tuple[str, ...], Any]:
    config = stores.get(fcfg.STORAGE_KEY_CONFIG)
    global_entry = fcfg.get_global_entry(config) if isinstance(config, dict) else {}
    values: dict[tuple[str, ...], Any] = {}
    for path in GLOBAL_SECRET_FIELDS:
        block = _secret_block(global_entry, path)
        if block is not None and block.get(path[-1]):
            values[path] = block[path[-1]]
    return values


def strip_snapshot_secrets(
    stores: dict[str, Any], yaml_files: dict[str, str]
) -> tuple[dict[str, Any], dict[str, str]]:
    """Copies of a snapshot's stores and YAML files without the home token and
    the TURN password (GLOBAL_SECRET_FIELDS, TURN_CREDENTIAL_PLACEHOLDER)."""
    stores = copy.deepcopy(stores)
    config = stores.get(fcfg.STORAGE_KEY_CONFIG)
    global_entry = config.get("__global__") if isinstance(config, dict) else None
    if isinstance(global_entry, dict):
        for path in GLOBAL_SECRET_FIELDS:
            block = _secret_block(global_entry, path)
            if block is not None:
                block.pop(path[-1], None)
    yaml_files = dict(yaml_files)
    for rel_path in _TURN_CREDENTIAL_YAML_FILES & yaml_files.keys():
        yaml_files[rel_path] = _YAML_CREDENTIAL_LINE_RE.sub(
            lambda m: m.group(1) + json.dumps(TURN_CREDENTIAL_PLACEHOLDER),
            yaml_files[rel_path],
        )
    return stores, yaml_files


def _keep_current_global_secrets(
    target_stores: dict[str, Any], current_stores: dict[str, Any]
) -> None:
    """Put the current home token and TURN password into a restore target
    whose global settings came from a snapshot. The current value wins whenever
    there is one: a snapshot has none (or, made by an older release, an old one)."""
    current = _global_secret_values(current_stores)
    if not current:
        return
    config = target_stores.get(fcfg.STORAGE_KEY_CONFIG)
    if not isinstance(config, dict):
        return
    global_entry = config.get("__global__")
    if not isinstance(global_entry, dict):
        return
    current_config = current_stores.get(fcfg.STORAGE_KEY_CONFIG)
    current_global = (
        fcfg.get_global_entry(current_config) if isinstance(current_config, dict) else {}
    )
    for path, value in current.items():
        if path[-1] == "password" and len(path) > 1:
            # A relay password belongs to its host and username. The current
            # one stays only when the snapshot names the same pair; otherwise
            # it would be paired with another server's address and the panel
            # would say a password is set when none works (FIX-REVIEW-8).
            snap_block = _secret_block(global_entry, path)
            cur_block = _secret_block(current_global, path)
            if not _same_relay_account(snap_block, cur_block):
                if isinstance(snap_block, dict):
                    snap_block.pop(path[-1], None)
                continue
        block = _secret_block(global_entry, path, create=True)
        block[path[-1]] = copy.deepcopy(value)


def _same_relay_account(snapshot_block, current_block) -> bool:
    """Both name the same host and username (where the block has them)."""
    if not isinstance(snapshot_block, dict) or not isinstance(current_block, dict):
        return False
    for key in ("host", "username"):
        if key not in current_block and key not in snapshot_block:
            continue
        a = str(snapshot_block.get(key) or "").strip().lower()
        b = str(current_block.get(key) or "").strip().lower()
        if a != b:
            return False
    return True


def restore_turn_credential(yaml_text: str, password: str) -> str:
    """The YAML text with the placeholder replaced by the current TURN password."""
    return yaml_text.replace(
        json.dumps(TURN_CREDENTIAL_PLACEHOLDER), json.dumps(str(password or ""))
    )


async def async_collect_all_stores(hass) -> dict[str, Any]:
    stores: dict[str, Any] = {}
    for storage_key in await _known_store_keys(hass):
        store = fcfg.get_store(hass, DOMAIN, storage_key)
        data = await store.async_load()
        if data is not None:
            stores[storage_key] = copy.deepcopy(data)
    return stores


_YAML_INCLUDE_RE = re.compile(
    r"^(automation|scene):\s+!include\s+(\S+)",
    re.MULTILINE,
)


def _collect_yaml_includes(raw_config_yaml: str) -> list[str]:
    """Return config-relative include paths found in configuration.yaml for automation/scene."""
    paths: list[str] = []
    for match in _YAML_INCLUDE_RE.finditer(raw_config_yaml):
        paths.append(match.group(2))
    return paths


def _read_yaml_files_sync(config_dir: str) -> dict[str, str]:
    """Read YAML config files from disk; returns only files that exist."""
    import os

    result: dict[str, str] = {}
    defaults = [
        YAML_FILE_AUTOMATIONS,
        YAML_FILE_SCENES,
        YAML_FILE_CONFIGURATION,
        YAML_FILE_FINEST_WEBRTC_PACKAGE,
    ]
    for rel_path in defaults:
        full = os.path.join(config_dir, rel_path)
        try:
            with open(full, encoding="utf-8") as fh:
                result[rel_path] = fh.read()
        except FileNotFoundError:
            pass
    # Discover additional include paths from configuration.yaml
    raw_config = result.get(YAML_FILE_CONFIGURATION, "")
    if raw_config:
        for extra in _collect_yaml_includes(raw_config):
            if extra in result:
                continue
            full = _config_relative_path(config_dir, extra)
            if full is None:
                # Captured files must be restorable, and restore refuses to write
                # outside the config directory -- so don't capture what can't come back.
                _LOGGER.warning(
                    "Finest backup: %r is outside the Home Assistant configuration folder "
                    "and was not included in the backup",
                    extra,
                )
                continue
            try:
                with open(full, encoding="utf-8") as fh:
                    result[extra] = fh.read()
            except FileNotFoundError:
                pass
    return result


async def async_collect_yaml_files(hass) -> dict[str, str]:
    """Collect raw YAML config files for inclusion in the backup snapshot."""
    config_dir: str = hass.config.config_dir
    return await hass.async_add_executor_job(_read_yaml_files_sync, config_dir)


def _backup_id_from_now(now: datetime | None = None, *, manual: bool = False) -> tuple[str, str]:
    dt = now or datetime.now()
    if manual:
        stamp = dt.strftime("%Y-%m-%dT%H%M%S") + f"{dt.microsecond:06d}"
        backup_id = f"manual-{stamp}"
    else:
        stamp = dt.strftime("%Y-%m-%dT%H%M%S")
        backup_id = stamp
    created_at = dt.isoformat(timespec="seconds")
    return backup_id, created_at


def _prune_automated_entries_sync(hass, entries: list, max_count: int) -> None:
    for stale in entries[max_count:]:
        stale_id = str(stale.get("id") or "") if isinstance(stale, dict) else ""
        if stale_id:
            path = _snapshot_path(hass, stale_id)
            if path.is_file():
                path.unlink(missing_ok=True)


async def _prune_automated_entries(hass, entries: list, max_count: int) -> None:
    await hass.async_add_executor_job(
        _prune_automated_entries_sync, hass, entries, max_count
    )


async def _write_snapshot_entry(
    hass,
    *,
    kind: str,
    now: datetime | None = None,
    skip_if_unchanged: bool = False,
) -> str | None:
    stores, yaml_files = strip_snapshot_secrets(
        await async_collect_all_stores(hass), await async_collect_yaml_files(hass)
    )
    full_hash = stable_hash({"stores": stores, "yaml_files": yaml_files})
    manifest = await _async_load_manifest(hass)
    settings = normalize_backup_settings(manifest.get("settings"))
    automated, manual = _entry_lists(manifest)

    if kind == BACKUP_KIND_AUTOMATED:
        if not settings["enabled"]:
            _LOGGER.debug("Finest backup: automated backups disabled")
            return None
        if skip_if_unchanged and automated and isinstance(automated[0], dict):
            latest_hash = str(automated[0].get("full_hash") or "")
            if latest_hash == full_hash:
                _LOGGER.debug("Finest backup: unchanged config, skipping snapshot")
                return None
        backup_id, created_at = _backup_id_from_now(now, manual=False)
        target = automated
    else:
        backup_id, created_at = _backup_id_from_now(now, manual=True)
        target = manual

    snapshot = {"version": SNAPSHOT_VERSION, "stores": stores, "yaml_files": yaml_files}
    await _async_write_json_file(hass, _snapshot_path(hass, backup_id), snapshot)

    target.insert(
        0,
        {
            "id": backup_id,
            "created_at": created_at,
            "full_hash": full_hash,
        },
    )

    # Re-load before write so we keep any settings saved while collecting.
    # Snapshot creation must not clobber concurrent cloud_upload / schedule edits.
    latest = await _async_load_manifest(hass)
    settings = normalize_backup_settings(latest.get("settings"))
    if kind == BACKUP_KIND_AUTOMATED:
        latest["automated_entries"] = target
        latest["manual_entries"] = manual
        latest["settings"] = settings
        latest["version"] = BACKUP_MANIFEST_VERSION
        await _async_apply_automated_retention(hass, latest)
    else:
        latest["automated_entries"] = automated
        latest["manual_entries"] = target
        latest["settings"] = settings
        latest["version"] = BACKUP_MANIFEST_VERSION
    await _async_save_manifest(hass, latest)

    _LOGGER.info("Finest backup: created %s backup %s", kind, backup_id)
    await _async_maybe_upload_snapshot(
        hass,
        backup_id=backup_id,
        kind=kind,
        created_at=created_at,
        snapshot=snapshot,
        settings=settings,
    )
    return backup_id


async def _async_maybe_upload_snapshot(
    hass,
    *,
    backup_id: str,
    kind: str,
    created_at: str,
    snapshot: dict,
    settings: dict,
) -> None:
    """Upload snapshot to stats backend when cloud upload is enabled."""
    if not settings.get("cloud_upload_enabled"):
        return
    try:
        from . import stats_client as fstats_client
        from . import stats_settings as fstats
    except Exception:
        _LOGGER.debug("Finest backup: stats modules unavailable for upload", exc_info=True)
        return

    options = await fstats.get_from_global(hass)
    if not fstats.stats_configured(options):
        _LOGGER.debug(
            "Finest backup: cloud upload enabled but stats backend is not configured"
        )
        return

    result = await fstats_client.post_config_backup(
        hass,
        options,
        {
            "id": backup_id,
            "kind": kind,
            "created_at": created_at,
            "snapshot": snapshot,
        },
    )
    status = result.get("status")
    if result.get("ok"):
        _LOGGER.info("Finest backup: copied backup %s to Finest", backup_id)
    elif status == 403:
        _LOGGER.warning(
            "Finest backup: Finest did not accept backup %s. Check "
            "that this home is linked to a Finest account",
            backup_id,
        )
    else:
        _LOGGER.warning(
            "Finest backup: could not copy backup %s to Finest: %s",
            backup_id,
            result.get("message") or status or "unknown error",
        )


async def async_create_daily_snapshot(hass, *, now: datetime | None = None) -> str | None:
    return await _write_snapshot_entry(
        hass, kind=BACKUP_KIND_AUTOMATED, now=now, skip_if_unchanged=True
    )


async def async_create_manual_snapshot(hass) -> str | None:
    return await _write_snapshot_entry(
        hass, kind=BACKUP_KIND_MANUAL, skip_if_unchanged=False
    )


async def async_delete_manual_backup(hass, backup_id: str) -> bool:
    bid = re.sub(r"[^0-9A-Za-z_-]+", "", str(backup_id or ""))
    if not bid or not bid.startswith("manual-"):
        return False
    manifest = await _async_load_manifest(hass)
    automated, manual = _entry_lists(manifest)
    kept: list[dict] = []
    removed = False
    for row in manual:
        if not isinstance(row, dict):
            continue
        row_id = str(row.get("id") or "").strip()
        if row_id == bid:
            removed = True
            await _async_delete_file(hass, _snapshot_path(hass, row_id))
            continue
        kept.append(row)
    if not removed:
        return False
    manifest["manual_entries"] = kept
    manifest["automated_entries"] = automated
    await _async_save_manifest(hass, manifest)
    return True


def _all_manifest_entries(manifest: dict) -> list[dict]:
    automated, manual = _entry_lists(manifest)
    out: list[dict] = []
    for row in automated:
        normalized = _normalize_entry_row(row, kind=BACKUP_KIND_AUTOMATED)
        if normalized:
            out.append(normalized)
    for row in manual:
        normalized = _normalize_entry_row(row, kind=BACKUP_KIND_MANUAL)
        if normalized:
            out.append(normalized)
    out.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
    return out


async def async_list_config_backups(hass) -> tuple[list[dict], dict]:
    manifest = await _async_load_manifest(hass)
    settings = normalize_backup_settings(manifest.get("settings"))
    return _all_manifest_entries(manifest), settings


async def async_configure_backup_scheduler(
    hass, track_time_change_fn, callback_decorator
) -> None:
    """Register or tear down the daily backup job from HA ``async_setup``."""
    prev = hass.data.get(DOMAIN, {}).pop("backup_daily_unsub", None)
    if callable(prev):
        prev()

    settings = await async_get_backup_settings(hass)
    if not settings["enabled"]:
        return

    @callback_decorator
    def _schedule_daily_backup(now):
        hass.async_create_task(async_create_daily_snapshot(hass))

    hass.data.setdefault(DOMAIN, {})["backup_daily_unsub"] = track_time_change_fn(
        hass,
        _schedule_daily_backup,
        hour=settings["schedule_hour"],
        minute=settings["schedule_minute"],
        second=0,
    )


async def async_load_snapshot(hass, backup_id: str) -> dict[str, Any] | None:
    raw = await _async_read_json_file(hass, _snapshot_path(hass, backup_id))
    if not isinstance(raw, dict):
        return None
    stores = raw.get("stores")
    if not isinstance(stores, dict):
        return None
    return copy.deepcopy(stores)


async def async_load_snapshot_yaml(hass, backup_id: str) -> dict[str, str]:
    """Return the yaml_files section of a snapshot (empty dict for v1 snapshots)."""
    raw = await _async_read_json_file(hass, _snapshot_path(hass, backup_id))
    if not isinstance(raw, dict):
        return {}
    yaml_files = raw.get("yaml_files")
    if not isinstance(yaml_files, dict):
        return {}
    return {k: v for k, v in yaml_files.items() if isinstance(k, str) and isinstance(v, str)}


def _restore_yaml_files_sync(config_dir: str, yaml_files: dict[str, str]) -> int:
    """Write yaml_files back to disk atomically; return number of files written."""
    import os
    from homeassistant.util.file import write_utf8_file_atomic as _write_atomic

    written = 0
    for rel_path, content in yaml_files.items():
        full = _config_relative_path(config_dir, rel_path)
        if full is None:
            _LOGGER.warning(
                "Finest backup: %r is outside the Home Assistant configuration "
                "folder and was not restored",
                rel_path,
            )
            continue
        _write_atomic(str(full), content)
        written += 1
    return written


async def async_restore_yaml_files(hass, backup_id: str) -> bool:
    """Write yaml_files from a snapshot back to the HA config directory.

    Returns True if at least one file was restored, False if the snapshot has
    no yaml_files section (e.g. a v1 snapshot).
    """
    yaml_files = await async_load_snapshot_yaml(hass, backup_id)
    if not yaml_files:
        return False
    current = _global_secret_values(await async_collect_all_stores(hass))
    password = str(current.get(("webrtc_turn_settings", "turn_password")) or "")
    yaml_files = {
        rel_path: restore_turn_credential(content, password)
        for rel_path, content in yaml_files.items()
    }
    config_dir: str = hass.config.config_dir
    written = await hass.async_add_executor_job(
        _restore_yaml_files_sync, config_dir, yaml_files
    )
    return written > 0


def _extract_invite_profile_slice(profile: dict | None) -> dict:
    if not isinstance(profile, dict):
        return {}
    return {k: copy.deepcopy(v) for k, v in profile.items() if k in INVITE_PROFILE_KEYS}


def _scope_view(stores: dict[str, Any], scope: str) -> dict[str, Any]:
    if scope == SCOPE_FULL:
        return copy.deepcopy(stores)

    view: dict[str, Any] = {}
    if scope == SCOPE_GLOBAL_SETTINGS:
        config = stores.get(fcfg.STORAGE_KEY_CONFIG)
        if isinstance(config, dict):
            global_entry = fcfg.get_global_entry(config)
            view[fcfg.STORAGE_KEY_CONFIG] = {"__global__": copy.deepcopy(global_entry)}
        return view

    if scope == SCOPE_USERS_PROFILES:
        for key, value in stores.items():
            if _USER_PROFILE_STORE_RE.match(str(key)):
                view[key] = copy.deepcopy(value)
        return view

    if scope == SCOPE_DASHBOARD_LAYOUTS:
        for key, value in stores.items():
            if _USER_DASHBOARD_STORE_RE.match(str(key)):
                view[key] = copy.deepcopy(value)
        return view

    if scope == SCOPE_INVITES_SESSION_SIGNALS:
        signals = stores.get(fcfg.STORAGE_KEY_SESSION_SIGNALS)
        if signals is not None:
            view[fcfg.STORAGE_KEY_SESSION_SIGNALS] = copy.deepcopy(signals)
        for key, value in stores.items():
            if _USER_PROFILE_STORE_RE.match(str(key)) and isinstance(value, dict):
                invite_slice = _extract_invite_profile_slice(value)
                if invite_slice:
                    view[key] = invite_slice
        return view

    if scope == SCOPE_LABELS_PHOTOS:
        for storage_key in (STORAGE_KEY_ENTITY_LABELS, STORAGE_KEY_ENTITY_PHOTOS):
            if storage_key in stores:
                view[storage_key] = copy.deepcopy(stores[storage_key])
        return view

    if scope == SCOPE_PUSH_TOKENS:
        if STORAGE_KEY_PUSH_TOKENS in stores:
            view[STORAGE_KEY_PUSH_TOKENS] = copy.deepcopy(stores[STORAGE_KEY_PUSH_TOKENS])
        return view

    return {}


def _merge_invite_profile_slice(current: dict | None, backup_slice: dict | None) -> dict:
    base = copy.deepcopy(current) if isinstance(current, dict) else {}
    if not isinstance(backup_slice, dict):
        return base
    for key in INVITE_PROFILE_KEYS:
        if key in backup_slice:
            base[key] = copy.deepcopy(backup_slice[key])
        elif key in base and key not in backup_slice:
            base.pop(key, None)
    return base


#: What decides who may sign in and what they may do. A restore leaves these as
#: they are now for everyone who is still here.
_ACCESS_PROFILE_KEYS = (
    "user_type",
    "permissions_mode",
    "allowed_domains",
    "allowed_entity_ids",
    "allowed_area_ids",
    "feature_permissions",
    "local_access_only",
    "revoked",
    "account_on_hold",
    "hold_reason",
    "expiry_hold_started_at",
    "is_indefinite_lifetime",
    "lifetime_unit",
    "lifetime_value",
    "expires_at",
)
#: Sign-in codes: never from a backup, whoever they were for.
_SIGN_IN_CODE_KEYS = (
    pkauth.ENROLLMENT_TICKETS_KEY,
    "qr_max_uses",
    "qr_uses_remaining",
    "qr_expires_at",
    "qr_pin_salt",
    "qr_pin_verifier",
)


def _profiles(stores: dict[str, Any]) -> dict[str, dict]:
    return {
        key: value
        for key, value in stores.items()
        if _USER_PROFILE_STORE_RE.match(str(key)) and isinstance(value, dict)
    }


def _is_the_same_home(current: dict[str, Any], backup: dict[str, Any]) -> bool:
    """Whether the home has been running since the backup, or was set up again.

    A member's row keeps the moment it was made. Set up again after a failed
    disk, the home has none from the backup, and the restore is there to bring
    the people back, passkeys included.
    """
    now, then = _profiles(current), _profiles(backup)
    return any(
        now[key].get("created_at") == then[key].get("created_at")
        for key in now.keys() & then.keys()
    )


def _keep_current_access(
    target: dict[str, Any], current: dict[str, Any], backup: dict[str, Any]
) -> None:
    """Keep who may sign in, and what they may do, as it is now (SEC-76).

    A backup holds whole member rows. Copied back, they returned a passkey the
    owner had removed, lifted a pause, and made a former co-owner one again. Now:
    someone who is still here keeps today's access and today's passkeys;
    someone removed since comes back as ended and without passkeys, for
    the owner to give access back.
    """
    now = _profiles(current)
    for profile in _profiles(target).values():
        for key in _SIGN_IN_CODE_KEYS:
            profile.pop(key, None)
    if not _is_the_same_home(current, backup):
        return
    for store_key, profile in _profiles(target).items():
        mine = now.get(store_key)
        if mine is None:
            profile[pkauth.PASSKEYS_KEY] = []
            profile["revoked"] = True
            continue
        for key in _ACCESS_PROFILE_KEYS:
            if key in mine:
                profile[key] = copy.deepcopy(mine[key])
            else:
                profile.pop(key, None)
        profile[pkauth.PASSKEYS_KEY] = copy.deepcopy(mine.get(pkauth.PASSKEYS_KEY) or [])
        if mine.get(pkauth.ENROLLMENT_TICKETS_KEY):
            profile[pkauth.ENROLLMENT_TICKETS_KEY] = copy.deepcopy(
                mine[pkauth.ENROLLMENT_TICKETS_KEY]
            )
    # Somebody invited since the backup is not in it. Restoring it removed them.
    for store_key, value in current.items():
        if store_key not in target and (
            store_key in now
            or (
                _USER_DASHBOARD_STORE_RE.match(str(store_key))
                and store_key.rsplit("/", 1)[0] + "/profile" in now
            )
        ):
            target[store_key] = copy.deepcopy(value)
    for store_key, mine in now.items():
        if store_key not in _profiles(backup) and isinstance(target.get(store_key), dict):
            # The invites scope keeps the row and takes its access away.
            target[store_key] = copy.deepcopy(mine)
    config = target.get(fcfg.STORAGE_KEY_CONFIG)
    mine_config = current.get(fcfg.STORAGE_KEY_CONFIG)
    if isinstance(config, dict) and isinstance(mine_config, dict):
        restored = config.get("__global__")
        mine_global = mine_config.get("__global__")
        if isinstance(restored, dict) and isinstance(mine_global, dict):
            for key in ("owner_usernames", "co_owner_usernames"):
                if key in mine_global:
                    restored[key] = copy.deepcopy(mine_global[key])
                else:
                    restored.pop(key, None)
            # Which rows are loaded at all: everybody in either list whose row
            # is there after the restore.
            listed = [
                *(restored.get(fcfg.CONF_USER_STORAGE_KEYS) or []),
                *(mine_global.get(fcfg.CONF_USER_STORAGE_KEYS) or []),
            ]
            here = {str(k).lower() for k in _profiles(target)}
            keys = {
                un
                for un in (fcfg.norm_username(str(k or "")) for k in listed)
                if un
                and (
                    fcfg.user_profile_store_key(un).lower() in here
                    or fcfg.legacy_user_profile_store_key(un).lower() in here
                )
            }
            if keys:
                restored[fcfg.CONF_USER_STORAGE_KEYS] = sorted(keys)


def _apply_scope_to_current(current: dict[str, Any], backup: dict[str, Any], scope: str) -> dict[str, Any]:
    """The stores after restoring ``scope`` of ``backup`` over ``current``."""
    target = _restored_stores(current, backup, scope)
    _keep_current_access(target, current, backup)
    return target


def _restored_stores(current: dict[str, Any], backup: dict[str, Any], scope: str) -> dict[str, Any]:
    merged = copy.deepcopy(current)
    backup_view = _scope_view(backup, scope)

    if scope == SCOPE_FULL:
        _keep_current_global_secrets(backup_view, current)
        return backup_view

    if scope == SCOPE_GLOBAL_SETTINGS:
        config = merged.setdefault(fcfg.STORAGE_KEY_CONFIG, {})
        if not isinstance(config, dict):
            config = {}
            merged[fcfg.STORAGE_KEY_CONFIG] = config
        backup_config = backup_view.get(fcfg.STORAGE_KEY_CONFIG)
        if isinstance(backup_config, dict):
            config["__global__"] = copy.deepcopy(
                fcfg.get_global_entry(backup_config)
            )
            _keep_current_global_secrets(merged, current)
        return merged

    if scope == SCOPE_INVITES_SESSION_SIGNALS:
        if fcfg.STORAGE_KEY_SESSION_SIGNALS in backup_view:
            merged[fcfg.STORAGE_KEY_SESSION_SIGNALS] = copy.deepcopy(
                backup_view[fcfg.STORAGE_KEY_SESSION_SIGNALS]
            )
        elif fcfg.STORAGE_KEY_SESSION_SIGNALS in merged:
            merged.pop(fcfg.STORAGE_KEY_SESSION_SIGNALS, None)

        backup_profile_keys = {
            k for k in backup_view if _USER_PROFILE_STORE_RE.match(str(k))
        }
        current_profile_keys = {
            k for k in merged if _USER_PROFILE_STORE_RE.match(str(k))
        }
        for key in current_profile_keys - backup_profile_keys:
            profile = merged.get(key)
            if isinstance(profile, dict):
                for invite_key in INVITE_PROFILE_KEYS:
                    profile.pop(invite_key, None)
        for key, backup_slice in backup_view.items():
            if not _USER_PROFILE_STORE_RE.match(str(key)):
                continue
            profile = merged.setdefault(key, {})
            if not isinstance(profile, dict):
                profile = {}
                merged[key] = profile
            merged[key] = _merge_invite_profile_slice(profile, backup_slice)
        return merged

    scope_keys = set(backup_view.keys())
    for key in list(merged.keys()):
        if key in scope_keys:
            continue
        if scope == SCOPE_USERS_PROFILES and _USER_PROFILE_STORE_RE.match(str(key)):
            merged.pop(key, None)
        elif scope == SCOPE_DASHBOARD_LAYOUTS and _USER_DASHBOARD_STORE_RE.match(str(key)):
            merged.pop(key, None)
        elif scope == SCOPE_LABELS_PHOTOS and key in (
            STORAGE_KEY_ENTITY_LABELS,
            STORAGE_KEY_ENTITY_PHOTOS,
        ):
            merged.pop(key, None)
        elif scope == SCOPE_PUSH_TOKENS and key == STORAGE_KEY_PUSH_TOKENS:
            merged.pop(key, None)

    for key, value in backup_view.items():
        merged[key] = copy.deepcopy(value)
    return merged


def _diff_values(before: Any, after: Any, path: str, store_key: str, details: list[dict]) -> None:
    if before == after:
        return
    if isinstance(before, dict) and isinstance(after, dict):
        keys = set(before.keys()) | set(after.keys())
        if not keys:
            return
        for key in sorted(keys, key=str):
            child = f"{path}.{key}" if path else str(key)
            if key not in before:
                details.append(
                    {
                        "store_key": store_key,
                        "path": child,
                        "kind": "added",
                        "before": None,
                        "after": copy.deepcopy(after[key]),
                    }
                )
            elif key not in after:
                details.append(
                    {
                        "store_key": store_key,
                        "path": child,
                        "kind": "removed",
                        "before": copy.deepcopy(before[key]),
                        "after": None,
                    }
                )
            else:
                _diff_values(before[key], after[key], child, store_key, details)
        return
    if isinstance(before, list) and isinstance(after, list):
        if before == after:
            return
        details.append(
            {
                "store_key": store_key,
                "path": path or "$",
                "kind": "changed",
                "before": copy.deepcopy(before),
                "after": copy.deepcopy(after),
            }
        )
        return
    details.append(
        {
            "store_key": store_key,
            "path": path or "$",
            "kind": "changed",
            "before": copy.deepcopy(before),
            "after": copy.deepcopy(after),
        }
    )


def compute_scope_diff(
    current_stores: dict[str, Any], backup_stores: dict[str, Any], scope: str
) -> dict[str, Any]:
    current_view = _scope_view(current_stores, scope)
    backup_view = _scope_view(backup_stores, scope)
    target = _apply_scope_to_current(current_stores, backup_stores, scope)

    details: list[dict] = []
    store_keys = sorted(set(current_view.keys()) | set(backup_view.keys()) | set(target.keys()))
    for store_key in store_keys:
        before = current_view.get(store_key)
        after = target.get(store_key)
        if before is None and after is None:
            continue
        if before is None:
            details.append(
                {
                    "store_key": store_key,
                    "path": "$",
                    "kind": "added",
                    "before": None,
                    "after": copy.deepcopy(after),
                }
            )
            continue
        if after is None:
            details.append(
                {
                    "store_key": store_key,
                    "path": "$",
                    "kind": "removed",
                    "before": copy.deepcopy(before),
                    "after": None,
                }
            )
            continue
        _diff_values(before, after, "", store_key, details)

    added = sum(1 for d in details if d["kind"] == "added")
    removed = sum(1 for d in details if d["kind"] == "removed")
    changed = sum(1 for d in details if d["kind"] == "changed")
    categories: list[str] = []
    if scope in (SCOPE_FULL, SCOPE_GLOBAL_SETTINGS):
        categories.append("global")
    if scope in (SCOPE_FULL, SCOPE_USERS_PROFILES, SCOPE_INVITES_SESSION_SIGNALS):
        categories.append("users")
    if scope in (SCOPE_FULL, SCOPE_DASHBOARD_LAYOUTS):
        categories.append("layouts")
    if scope in (SCOPE_FULL, SCOPE_INVITES_SESSION_SIGNALS):
        categories.append("invites")
    if scope in (SCOPE_FULL, SCOPE_LABELS_PHOTOS):
        categories.append("labels_photos")
    if scope in (SCOPE_FULL, SCOPE_PUSH_TOKENS):
        categories.append("push")

    impacted_stores = sorted({str(d.get("store_key") or "") for d in details if d.get("store_key")})
    return {
        "summary": {
            "added": added,
            "removed": removed,
            "changed": changed,
            "stores": impacted_stores,
            "categories": categories,
            "scope": scope,
            "scope_label": SCOPE_LABELS.get(scope, scope),
            "destructive": removed > 0,
        },
        "details": details,
    }


async def async_get_config_backup_diff(hass, backup_id: str, scope: str) -> dict[str, Any] | None:
    if scope not in VALID_SCOPES:
        return None
    backup_stores = await async_load_snapshot(hass, backup_id)
    if backup_stores is None:
        return None
    current_stores = await async_collect_all_stores(hass)
    return compute_scope_diff(current_stores, backup_stores, scope)


async def _write_store(hass, storage_key: str, data: Any) -> None:
    if not _is_safe_storage_key(storage_key):
        _LOGGER.warning(
            "Finest backup: skipped an unexpected item in the backup (%r)",
            storage_key,
        )
        return
    if storage_key == STORAGE_KEY_ENTITY_LABELS:
        store = hass.data.get(DOMAIN, {}).get("entity_labels_store")
        if store is None:
            store = Store(hass, 1, storage_key)
        await store.async_save(data)
        return
    if storage_key == STORAGE_KEY_ENTITY_PHOTOS:
        store = hass.data.get(DOMAIN, {}).get("entity_photos_store")
        if store is None:
            store = Store(hass, feps.ENTITY_PHOTOS_STORE_VERSION, storage_key)
        await store.async_save(data)
        return
    if storage_key == STORAGE_KEY_PUSH_TOKENS:
        store = hass.data.get(DOMAIN, {}).get("push_token_store")
        if store is None:
            store = Store(hass, 1, storage_key)
        await store.async_save(data)
        if isinstance(data, dict):
            hass.data.setdefault(DOMAIN, {})["push_tokens"] = copy.deepcopy(data)
        return
    store = fcfg.get_store(hass, DOMAIN, storage_key)
    await store.async_save(data)


async def _remove_store(hass, storage_key: str) -> None:
    if not _is_safe_storage_key(storage_key):
        _LOGGER.warning(
            "Finest backup: skipped removing an unexpected item (%r)", storage_key
        )
        return
    if storage_key == STORAGE_KEY_ENTITY_LABELS:
        store = hass.data.get(DOMAIN, {}).get("entity_labels_store")
    elif storage_key == STORAGE_KEY_ENTITY_PHOTOS:
        store = hass.data.get(DOMAIN, {}).get("entity_photos_store")
    elif storage_key == STORAGE_KEY_PUSH_TOKENS:
        store = hass.data.get(DOMAIN, {}).get("push_token_store")
    else:
        store = fcfg.get_store(hass, DOMAIN, storage_key)
    if store is not None:
        await store.async_remove()


class SnapshotTooOldForScopeError(Exception):
    """A partial restore of a snapshot from before storage version 6."""


def snapshot_storage_version(stores: dict[str, Any]) -> int:
    config = stores.get(fcfg.STORAGE_KEY_CONFIG)
    global_entry = config.get("__global__") if isinstance(config, dict) else None
    if not isinstance(global_entry, dict):
        return 0
    try:
        return int(global_entry.get(fcfg.CONF_CONFIG_STORAGE_VERSION) or 0)
    except (TypeError, ValueError):
        return 0


async def async_restore_scoped_config(hass, backup_id: str, scope: str) -> bool:
    if scope not in VALID_SCOPES:
        return False
    backup_stores = await async_load_snapshot(hass, backup_id)
    if backup_stores is None:
        return False
    # A snapshot from before the injective folder names (storage version 6)
    # holds members under the old names. A full restore brings its version
    # back and the next load migrates it; a partial one wrote the old names
    # beside current version-6 data, which then never migrated, and members
    # whose login is outside [a-z0-9._-] loaded as missing; global settings
    # alone would carry version 5 back over version-6 data
    # (FIX-REVIEW-2-INTEGRATION-8). Refused rather than translated: no home
    # in the field holds such a snapshot.
    if scope != SCOPE_FULL and snapshot_storage_version(backup_stores) < fcfg.CONFIG_STORAGE_VERSION:
        raise SnapshotTooOldForScopeError(backup_id)

    current_stores = await async_collect_all_stores(hass)
    target_stores = _apply_scope_to_current(current_stores, backup_stores, scope)
    current_view = _scope_view(current_stores, scope)
    target_view = _scope_view(target_stores, scope)

    for store_key in sorted(set(current_view.keys()) | set(target_view.keys())):
        if store_key not in target_view:
            await _remove_store(hass, store_key)
            continue
        await _write_store(hass, store_key, target_view[store_key])

    invalidate_split_store_cache(hass)
    # Kept in memory: the next save of one setting would write the rest back as
    # it was before the restore.
    await fnotif.async_load(hass)
    return True


def _merged_entry_from_stores(stores: dict[str, Any], username: str) -> dict | None:
    un = fcfg.norm_username(username)
    if not un:
        return None
    # A snapshot from before the injective folder names (auth-1) holds the
    # old ones; the next load moves them.
    profile = stores.get(fcfg.user_profile_store_key(un)) or stores.get(
        fcfg.legacy_user_profile_store_key(un)
    )
    dashboard = stores.get(fcfg.user_dashboard_store_key(un)) or stores.get(
        fcfg.legacy_user_dashboard_store_key(un)
    )
    if not isinstance(profile, dict) and not isinstance(dashboard, dict):
        return None
    if not isinstance(profile, dict):
        profile = {}
    if not isinstance(dashboard, dict):
        dashboard = {"perDevice": {}}
    return fcfg.merge_user_entry(profile, dashboard)


def _load_merged_config_from_entry(entry: dict) -> dict:
    fds.coerce_storage_entry(entry)
    main = fds.normalize_main_config(entry.get("config"))
    lo_root = entry.get("dashboard_layout")
    if not isinstance(lo_root, dict):
        lo_root = fsg.default_layout_root()
    hydrated = fsg.hydrate_all_devices(lo_root)
    return {**main, "perDevice": hydrated}


def effective_layout_snapshot(entry: dict, device_id: str) -> dict:
    merged = _load_merged_config_from_entry(entry)
    pd = merged.get("perDevice")
    if not isinstance(pd, dict):
        pd = {}
    dev = str(device_id or "").strip()
    slot = pd.get(dev)
    if not isinstance(slot, dict):
        slot = {}
    out: dict[str, Any] = {}
    for key in _SHARED_LAYOUT_KEYS:
        if key in slot:
            out[key] = copy.deepcopy(slot[key])
    if "themeIndex" in slot:
        out["themeIndex"] = copy.deepcopy(slot["themeIndex"])
    elif isinstance(merged.get("themeIndex"), int):
        out["themeIndex"] = copy.deepcopy(merged["themeIndex"])
    if "tabEntities" in out:
        out["tabEntities"] = fds.normalize_tab_entities_map(out.get("tabEntities"))
    return out


async def async_list_dashboard_backups(
    hass, username: str, device_id: str
) -> list[dict]:
    """List daily config backups that contain a restorable layout for [device_id].

    Includes backups whose layout matches the current device layout so users can
    re-open the restore list after applying a backup without entries disappearing.
    """
    dev = str(device_id or "").strip()
    if not dev:
        return []
    out: list[dict] = []
    backups, _settings = await async_list_config_backups(hass)
    for row in backups:
        backup_id = str(row.get("id") or "")
        if not backup_id:
            continue
        backup_stores = await async_load_snapshot(hass, backup_id)
        if not isinstance(backup_stores, dict):
            continue
        backup_entry = _merged_entry_from_stores(backup_stores, username)
        if not isinstance(backup_entry, dict):
            continue
        if not fsg.bundle_has_layout(effective_layout_snapshot(backup_entry, dev)):
            continue
        created_at = str(row.get("created_at") or "")
        label = created_at.replace("T", " ") if created_at else backup_id
        out.append({"id": backup_id, "created_at": created_at, "label": label})
    return out


def extract_user_dashboard_restore_snapshot(
    backup_stores: dict[str, Any], username: str, device_id: str
) -> dict | None:
    entry = _merged_entry_from_stores(backup_stores, username)
    if not isinstance(entry, dict):
        return None
    snap = effective_layout_snapshot(entry, device_id)
    if not fsg.bundle_has_layout(snap):
        return None
    return snap
