"""Per-automation notification config and YAML discovery for ``finest_app.notify``.

- ``finest/automation_notifications`` — household config keyed by ``automation.<id>``
"""

from __future__ import annotations

import copy
import logging
import time
from typing import Any

from homeassistant.helpers.storage import Store

from . import owner_ha_proxy as ohp

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"

STORAGE_SUBDIR_FINEST = "finest"
STORAGE_KEY_AUTOMATION_NOTIFICATIONS = (
    f"{STORAGE_SUBDIR_FINEST}/automation_notifications"
)
STORAGE_VERSION = 1

_STORE_KEY = "automation_notification_store"
_MEM_KEY = "automation_notifications"

SCOPES = frozenset({"all_household", "selected_accounts", "selected_devices", "triggering_person"})

INTERRUPTION_LEVELS = frozenset(
    {"passive", "active", "time-sensitive", "critical"}
)

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "scope": "all_household",
    "target_usernames": [],
    "target_device_ids": [],
    "title": "",
    "message": "",
    "interruption_level": "active",
    # iOS: a filename under the phone's Library/Sounds (the app imports the
    # system UISounds there), or "default".
    "sound": "default",
    # Android: "default", "alarm" for the phone's default alarm tone, a
    # short-list sound the app ships (snd_*), or a ringtone title as
    # RingtoneManager reports it (a phone without that title plays its
    # default).
    "sound_android": "default",
}

#: The key prefix every Finest-authored (system) automation has. Their runtimes
#: pick the interruption level per event — a doorbell's auto-unlock record is
#: passive, its ring is not — so the stored level never overrides theirs.
SYSTEM_AUTOMATION_KEY_PREFIX = "automation.finest_system_"


def normalize_automation_key(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if raw.startswith("automation."):
        return raw
    return f"automation.{raw}"


def _store(hass) -> Store:
    root = hass.data.setdefault(DOMAIN, {})
    store = root.get(_STORE_KEY)
    if store is None:
        store = Store(hass, STORAGE_VERSION, STORAGE_KEY_AUTOMATION_NOTIFICATIONS)
        root[_STORE_KEY] = store
    return store


def _configs(hass) -> dict[str, dict]:
    return hass.data.setdefault(DOMAIN, {}).setdefault(_MEM_KEY, {})


def normalize_config(raw: dict | None) -> dict[str, Any]:
    out = copy.deepcopy(DEFAULT_CONFIG)
    if not isinstance(raw, dict):
        return out
    if "enabled" in raw:
        out["enabled"] = bool(raw["enabled"])
    scope = str(raw.get("scope") or "all_household").strip()
    out["scope"] = scope if scope in SCOPES else "all_household"
    for key in ("target_usernames", "target_device_ids"):
        val = raw.get(key)
        if isinstance(val, list):
            out[key] = [
                str(item).strip()
                for item in val
                if str(item or "").strip()
            ]
    for key in ("title", "message"):
        if key in raw:
            out[key] = str(raw.get(key) or "")
    level = str(raw.get("interruption_level") or "active").strip().lower().replace(
        "_", "-"
    )
    if level == "timesensitive":
        level = "time-sensitive"
    out["interruption_level"] = (
        level if level in INTERRUPTION_LEVELS else "active"
    )
    for key in ("sound", "sound_android"):
        value = str(raw.get(key) or "default").strip()
        out[key] = value if value else "default"
    # Which stock sound list the system automation seeds last wrote here
    # (system_automations.SOUNDS_SEED_VERSION); a later "default" is the
    # household's own choice. Version 1 stored ``True``.
    seeded = raw.get("sounds_seeded")
    if seeded:
        try:
            out["sounds_seeded"] = max(1, int(seeded))
        except (TypeError, ValueError):
            out["sounds_seeded"] = 1
    if "updated_at" in raw:
        try:
            out["updated_at"] = float(raw["updated_at"])
        except (TypeError, ValueError):
            pass
    return out


def apply_to_push(
    extra: dict | None, config: dict | None, automation_key: str
) -> dict:
    """The notify call's ``data`` with the stored sound (and level) applied.

    ``config`` is the stored notification config, or None when the automation
    has none — then the call keeps its own push untouched. The config wins over
    the call because the app's enable sheet edits only the config; the wizard
    writes both, so for its automations they agree anyway.

    The sound always applies. The interruption level applies only to
    automations Finest did not author (see ``SYSTEM_AUTOMATION_KEY_PREFIX``).
    Never mutates ``extra``.
    """
    out = copy.deepcopy(extra) if isinstance(extra, dict) else {}
    if not isinstance(config, dict):
        return out
    cfg = normalize_config(config)
    push = out.get("push")
    push = dict(push) if isinstance(push, dict) else {}
    push["sound"] = cfg["sound"]
    push["sound_android"] = cfg["sound_android"]
    key = normalize_automation_key(automation_key)
    if key and not key.startswith(SYSTEM_AUTOMATION_KEY_PREFIX):
        level = cfg["interruption_level"]
        push["interruption-level"] = level
        if level == "critical":
            push["critical"] = 1
            push["volume"] = 1.0
        else:
            push.pop("critical", None)
            push.pop("volume", None)
    out["push"] = push
    return out


async def async_load(hass) -> dict[str, dict]:
    raw = await _store(hass).async_load() or {}
    configs = raw.get("configs") if isinstance(raw, dict) else None
    if not isinstance(configs, dict):
        configs = {}
    normalized = {
        normalize_automation_key(k): normalize_config(v)
        for k, v in configs.items()
        if normalize_automation_key(k)
    }
    _configs(hass).clear()
    _configs(hass).update(normalized)
    return _configs(hass)


async def _persist(hass) -> None:
    await _store(hass).async_save({"configs": _configs(hass)})


#: Fired when the set of sounds the household's automations use may have
#: changed, so phones copy what they lack (``finest_app/subscribe_notification_sounds``).
SOUNDS_CHANGED_EVENT = "finest_app_notification_sounds_changed"


def _sound_pair(cfg: dict | None) -> tuple[str, str]:
    cfg = cfg or {}
    return (
        str(cfg.get("sound") or "default"),
        str(cfg.get("sound_android") or "default"),
    )


def _announce_sounds_changed(hass) -> None:
    try:
        hass.bus.async_fire(SOUNDS_CHANGED_EVENT, {})
    except Exception:  # noqa: BLE001 - an announcement never fails a save
        _LOGGER.debug("Finest: could not announce a notification sound change")


async def upsert_config(hass, automation_key: str, raw: dict) -> dict:
    key = normalize_automation_key(automation_key)
    if not key:
        raise ValueError("No automation was selected.")
    before = _configs(hass).get(key)
    merged = normalize_config({**(before or {}), **(raw or {})})
    merged["updated_at"] = time.time()
    _configs(hass)[key] = merged
    await _persist(hass)
    if before is None or _sound_pair(before) != _sound_pair(merged):
        _announce_sounds_changed(hass)
    return merged


async def get_config(hass, automation_key: str) -> dict | None:
    key = normalize_automation_key(automation_key)
    if not key:
        return None
    stored = _configs(hass).get(key)
    if stored is not None:
        return copy.deepcopy(stored)
    return None


async def delete_config(hass, automation_key: str) -> bool:
    key = normalize_automation_key(automation_key)
    if not key or key not in _configs(hass):
        return False
    removed = _configs(hass).pop(key)
    await _persist(hass)
    if _sound_pair(removed) != ("default", "default"):
        _announce_sounds_changed(hass)
    return True


def _action_domain_service(action: dict) -> tuple[str, str]:
    domain = str(action.get("action") or action.get("service") or "").strip()
    if "." not in domain:
        return "", ""
    parts = domain.split(".", 1)
    return parts[0], parts[1]


def _iter_action_nodes(node: Any):
    if isinstance(node, list):
        for item in node:
            yield from _iter_action_nodes(item)
        return
    if not isinstance(node, dict):
        return
    yield node
    for key in ("sequence", "actions", "action"):
        if key in node:
            yield from _iter_action_nodes(node[key])
    choose = node.get("choose")
    if isinstance(choose, list):
        for branch in choose:
            if isinstance(branch, dict) and "sequence" in branch:
                yield from _iter_action_nodes(branch["sequence"])
    repeat = node.get("repeat")
    if isinstance(repeat, dict) and "sequence" in repeat:
        yield from _iter_action_nodes(repeat["sequence"])
    parallel = node.get("parallel")
    if parallel is not None:
        yield from _iter_action_nodes(parallel)


def automation_uses_finest_notify(config: dict) -> bool:
    actions = config.get("actions")
    if actions is None:
        actions = config.get("action")
    for action in _iter_action_nodes(actions):
        domain, service = _action_domain_service(action)
        if domain == DOMAIN and service == "notify":
            return True
    return False


def _push_sounds(action: dict) -> tuple[str, str]:
    """The (iOS, Android) sounds a ``finest_app.notify`` action's push asks for."""
    data = action.get("data") if isinstance(action.get("data"), dict) else {}
    nested = data.get("data") if isinstance(data.get("data"), dict) else {}
    push = nested.get("push") if isinstance(nested.get("push"), dict) else {}
    sound = push.get("sound")
    if isinstance(sound, dict):
        sound = sound.get("name")
    return (str(sound or "").strip(), str(push.get("sound_android") or "").strip())


async def sounds_in_use(hass) -> dict[str, list[str]]:
    """Every sound the household's automations notify with, per platform, so
    each phone can make sure it has them before a push arrives (iPhones play a
    notification sound only from the app's own copy). From the stored configs,
    which ``finest_app.notify`` applies, and from hand-written YAML pushes."""
    if _MEM_KEY not in hass.data.get(DOMAIN, {}):
        await async_load(hass)
    ios: set[str] = set()
    android: set[str] = set()
    for cfg in _configs(hass).values():
        s, a = _sound_pair(cfg)
        ios.add(s)
        android.add(a)
    try:
        configs = await ohp._read_automation_configs(hass)
    except Exception:  # noqa: BLE001 - YAML is a bonus; the configs are the source
        configs = []
    for item in configs or []:
        if not isinstance(item, dict):
            continue
        actions = item.get("actions")
        if actions is None:
            actions = item.get("action")
        for action in _iter_action_nodes(actions):
            if _action_domain_service(action) == (DOMAIN, "notify"):
                s, a = _push_sounds(action)
                ios.add(s)
                android.add(a)
    def clean(values: set[str]) -> list[str]:
        return sorted(v for v in values if v and v.lower() != "default")
    return {"sounds": clean(ios), "sounds_android": clean(android)}


async def scan_yaml_notifiable_automations(hass) -> list[dict[str, Any]]:
    """Discover manual automations whose actions call ``finest_app.notify``."""
    configs = await ohp._read_automation_configs(hass)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in configs:
        if not isinstance(item, dict):
            continue
        if not automation_uses_finest_notify(item):
            continue
        config_id = ohp._config_id_from_automation_item(item)
        if not config_id or config_id in seen:
            continue
        seen.add(config_id)
        key = normalize_automation_key(config_id)
        out.append(
            {
                "automation_key": key,
                "automation_id": config_id,
                "entity_id": f"automation.{config_id}",
                "alias": str(item.get("alias") or config_id),
                "source": "yaml_scan",
            }
        )
    out.sort(key=lambda row: str(row.get("alias") or "").lower())
    return out


async def list_merged_configs(hass) -> list[dict[str, Any]]:
    """Union of stored sidecar configs and YAML scan discoveries."""
    # What is in memory is what was saved last. Reading the file again here, as
    # every signed-in phone could ask for, dropped a save made meanwhile (INTF-16).
    if _MEM_KEY not in hass.data.get(DOMAIN, {}):
        await async_load(hass)
    scanned = await scan_yaml_notifiable_automations(hass)
    by_key: dict[str, dict[str, Any]] = {}

    for key, cfg in _configs(hass).items():
        by_key[key] = {
            "automation_key": key,
            "automation_id": key.removeprefix("automation."),
            "entity_id": key,
            "alias": cfg.get("title") or key.removeprefix("automation."),
            "source": "sidecar",
            **copy.deepcopy(cfg),
        }

    for row in scanned:
        key = row["automation_key"]
        if key in by_key:
            existing = by_key[key]
            if not existing.get("alias") or existing.get("alias") == key:
                existing["alias"] = row.get("alias") or existing.get("alias")
            existing.setdefault("source", "sidecar")
            if existing.get("source") != "sidecar":
                existing["source"] = "both"
            continue
        merged = normalize_config({})
        by_key[key] = {**merged, **row}

    result = list(by_key.values())
    result.sort(key=lambda row: str(row.get("alias") or "").lower())
    return result
