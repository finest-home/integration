"""The Finest alarm engine: vendored Alarmo, planted and proxied.

The alarm feature is built on Alarmo (``alarmo_dist/`` — pinned, patched,
provenance in ``alarmo_dist/UPSTREAM.md``) rather than a home-grown state
machine: entry/exit delays, arming with an open sensor, restarts while armed
and sensor unavailability are exactly the edges a security feature cannot
re-learn in production. What stays ours is everything the household touches:

- **Planting.** The appliance has no HACS and the release installer copies
  exactly one tree (``custom_components/finest_integration``), so the engine
  rides inside our tree and :func:`async_setup_alarm_engine` copies it into
  ``custom_components/alarmo`` — the same replace-tree move
  ``integration_updates._install_extracted_tree`` makes for our own releases.
  HA only discovers integrations at startup, so a plant needs a restart.
  Only the very first one -- the owner just turned the alarm on, and the
  switch says Home Assistant restarts once -- is requested by Finest itself
  (on a supervised host). A later replant (a Finest update brought a new
  copy, or someone edited ``custom_components/alarmo``, which Finest's copy
  replaces) never restarts by itself: it raises a notification and a panel
  note with a Restart button (``ha_changes.NOTICE_ALARM_RESTART``).
- **Provisioning.** Alarmo is config-flow based with a single-instance entry
  and seeds itself a default area, so once it is importable we create the
  entry programmatically and provision the "Alarm triggered" system
  automation (`system_automations.ALARM_DEF`) against its panel entity.
- **Proxying.** Household reads and writes go through the role-gated
  ``finest_app/alarm_*`` commands in :mod:`.ws_alarm`, which call the helpers
  here. The vendored copy's own HTTP views and websocket commands are patched
  to HA-admin only (see UPSTREAM.md) — this module and Alarmo's alarm entity
  services are the only surfaces a household can reach.

Everything here talks to Alarmo through ``hass.data["alarmo"]`` duck-typing —
no imports of the vendored package — so tests can fake the coordinator and a
missing engine degrades to ``available: False`` instead of an ImportError.
"""

from __future__ import annotations

import logging
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"
ALARMO_DOMAIN = "alarmo"

#: hass.data[DOMAIN] flag: the vendored tree was (re)planted this boot and the
#: engine will not exist until HA restarts. Surfaced in the overview so the
#: app can explain "almost there" instead of "no alarm".
DATA_PENDING_RESTART = "alarm_engine_pending_restart"

ARM_MODES = (
    "armed_away",
    "armed_home",
    "armed_night",
    "armed_custom_bypass",
    "armed_vacation",
)

#: binary_sensor device classes a household may put on the alarm. Mirrors
#: ``kSecuritySensorDeviceClasses`` in ``app/lib/models/automation_wizard_model.dart``.
SECURITY_SENSOR_DEVICE_CLASSES = frozenset(
    {
        "motion",
        "presence",
        "occupancy",
        "moisture",
        "leak",
        "door",
        "window",
        "opening",
        "garage_door",
        "lock",
        "smoke",
        "gas",
        "carbon_monoxide",
        "heat",
        "vibration",
        "tamper",
        "safety",
        "sound",
    }
)

#: device_class -> Alarmo sensor type. Alarmo's type drives its own defaulting
#: and grouping; "environmental" is its 24/7 category (fires even when
#: disarmed, via always_on below).
_DEVICE_CLASS_TO_ALARMO_TYPE = {
    "door": "door",
    "opening": "door",
    "garage_door": "door",
    "lock": "door",
    "window": "window",
    "motion": "motion",
    "presence": "motion",
    "occupancy": "motion",
    "vibration": "tamper",
    "tamper": "tamper",
    "smoke": "environmental",
    "gas": "environmental",
    "carbon_monoxide": "environmental",
    "heat": "environmental",
    "moisture": "environmental",
    "leak": "environmental",
    "safety": "environmental",
    "sound": "other",
}

#: The single Alarmo user backing the household PIN. One shared code for v1:
#: Finest roles decide who may *configure*; the PIN is a physical-panel-style
#: shared secret for arming/disarming.
HOUSEHOLD_CODE_USER = "Finest Household"


# --- Planting ----------------------------------------------------------------


def vendored_dir() -> Path:
    return Path(__file__).parent / "alarmo_dist" / ALARMO_DOMAIN


def installed_dir(hass) -> Path:
    return Path(hass.config.path("custom_components")) / ALARMO_DOMAIN


#: Every patched file of Finest's copy carries this (UPSTREAM.md), in every
#: release that ever planted one.
FINEST_PATCH_MARKER = "FINEST PATCH"


def foreign_alarmo_present(target: Path) -> bool:
    """Alarmo that someone else installed (HACS, or by hand): a
    ``custom_components/alarmo`` without Finest's patch marker.

    Turning the Finest alarm on there would write Finest's copy over it, take
    over its areas, sensors and code, and lock its own panel and commands to
    administrators, and HACS would overwrite Finest's copy again at its next
    update. So it is refused (``ws_save_integration_admin_settings``) until
    that Alarmo is removed. A home whose Finest alarm is already on is left
    alone: its copy is Finest's, whatever release planted it.
    """
    if not target.is_dir():
        return False
    try:
        text = (target / "websockets.py").read_text(encoding="utf-8")
    except OSError:
        return True
    return FINEST_PATCH_MARKER not in text


def _plant_tree(source: Path, target: Path) -> None:
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(source, target)


def _manifest_version(tree: Path) -> tuple[int, ...]:
    """A component tree's manifest version as a comparable tuple, () if unreadable."""
    import json

    try:
        raw = json.loads((tree / "manifest.json").read_text(encoding="utf-8"))
        return tuple(
            int(part) for part in str(raw.get("version") or "").split(".")
        )
    except Exception:  # noqa: BLE001 - malformed manifest reads as "unknown"
        return ()


def plant_needed(source: Path, target: Path) -> bool:
    """Whether the installed engine differs from the vendored one.

    Compared by content hash, not manifest version, so a patch-only change to
    the vendored copy (same upstream version) still replants. The exception is
    a *newer* installed Alarmo — a home (dogfooding, or support intervention)
    that already runs a version above the vendored pin must not be silently
    downgraded onto an older code base than its stored config was written by.
    """
    from .build_fingerprint import compute_tree_sha256

    if not source.is_dir():
        return False
    if not target.is_dir():
        return True
    installed = _manifest_version(target)
    vendored = _manifest_version(source)
    if installed and vendored and installed > vendored:
        _LOGGER.warning(
            "Finest alarm: the installed Alarmo %s is newer than the version "
            "included with Finest (%s), so it was left as it is",
            ".".join(map(str, installed)),
            ".".join(map(str, vendored)),
        )
        return False
    return compute_tree_sha256(source) != compute_tree_sha256(target)


async def async_ensure_alarmo_installed(hass) -> dict[str, Any]:
    """Plant or replant the vendored engine. Returns {planted, restart_required}."""
    source = vendored_dir()
    target = installed_dir(hass)
    if not source.is_dir():
        # A build without the payload (should not happen in a release).
        _LOGGER.warning(
            "Finest alarm: the alarm files included with Finest are missing (%s). "
            "Reinstall the Finest integration to use the alarm",
            source,
        )
        return {"planted": False, "restart_required": False}
    if not await hass.async_add_executor_job(plant_needed, source, target):
        return {"planted": False, "restart_required": False}
    first_install = not await hass.async_add_executor_job(target.is_dir)
    await hass.async_add_executor_job(_plant_tree, source, target)
    hass.data.setdefault(DOMAIN, {})[DATA_PENDING_RESTART] = True
    _LOGGER.warning(
        "Finest alarm: installed Alarmo in %s. Restart Home Assistant to "
        "finish setting up the alarm",
        target,
    )
    return {"planted": True, "restart_required": True, "first_install": first_install}


async def async_ensure_alarmo_config_entry(hass) -> bool:
    """Create Alarmo's (single-instance) config entry once it is loadable."""
    if hass.config_entries.async_entries(ALARMO_DOMAIN):
        return True
    try:
        result = await hass.config_entries.flow.async_init(
            ALARMO_DOMAIN, context={"source": "user"}
        )
    except Exception:  # noqa: BLE001 - integration not loadable yet
        _LOGGER.debug("Finest alarm: Alarmo config flow unavailable", exc_info=True)
        return False
    return result.get("type") == "create_entry"


async def async_engine_enabled(hass) -> bool:
    """The per-home opt-in, flipped by the admin panel's alarm toggle.

    The engine ships in every release but plants nothing until an installer
    turns it on -- a home without an alarm should not carry a second
    integration and an extra restart for a feature it does not have.
    """
    from importlib import import_module

    from .ws_auth import _load_config_store

    package = import_module(__package__)
    data = await _load_config_store(hass)
    global_entry = package._get_global_entry(data)
    return bool(global_entry.get(package.CONF_ALARM_ENGINE_ENABLED))


#: What "make it safe" means per target domain. No free-form service calls
#: on a sealed appliance: the owner picks *which* devices respond, the code
#: owns *how* — a closed valve and a stopped fan are the only verbs.
RESPONSE_SAFE_ACTIONS = {
    "valve": ("valve", "close_valve"),
    "switch": ("switch", "turn_off"),
    "fan": ("fan", "turn_off"),
    "climate": ("climate", "turn_off"),
}

_RESPONSE_TRIGGER_KINDS = ("device_class", "sensor")


def normalize_alarm_responses(raw: Any) -> list[dict[str, Any]]:
    """Stored rule shape: known kinds, non-empty values, safe-domain targets."""
    rules: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return rules
    for row in raw:
        if not isinstance(row, dict):
            continue
        trigger = row.get("trigger")
        if not isinstance(trigger, dict):
            continue
        kind = str(trigger.get("kind") or "").strip()
        value = str(trigger.get("value") or "").strip().lower()
        if kind not in _RESPONSE_TRIGGER_KINDS or not value:
            continue
        targets = [
            str(t).strip().lower()
            for t in (row.get("targets") or [])
            if isinstance(t, str)
            and str(t).split(".", 1)[0] in RESPONSE_SAFE_ACTIONS
        ]
        if not targets:
            continue
        rules.append(
            {"trigger": {"kind": kind, "value": value}, "targets": targets}
        )
    return rules


async def async_get_responses(hass) -> list[dict[str, Any]]:
    from importlib import import_module

    from .ws_auth import _load_config_store

    package = import_module(__package__)
    data = await _load_config_store(hass)
    global_entry = package._get_global_entry(data)
    return normalize_alarm_responses(
        global_entry.get(package.CONF_ALARM_RESPONSES)
    )


async def async_set_responses(hass, raw_rules: Any) -> list[dict[str, Any]]:
    """Owner writes the rules; targets must be allowlisted safe-domain
    entities — a rule naming anything else is refused, not trimmed, so the
    app cannot believe a response exists that the runtime would skip."""
    from importlib import import_module

    from .ws_auth import _load_config_store

    package = import_module(__package__)
    data = await _load_config_store(hass)
    global_entry = package._get_global_entry(data)

    rules = normalize_alarm_responses(raw_rules)
    if isinstance(raw_rules, list) and len(rules) != len(raw_rules):
        raise ValueError(
            "Each response needs a known trigger and at least one valve, "
            "switch, fan or climate target."
        )
    allowlist = set(
        package._merged_related_entities_allowlist(global_entry, hass)
    )
    for rule in rules:
        for target in rule["targets"]:
            if target not in allowlist:
                raise ValueError(f"{target} is not an approved device.")

    global_entry[package.CONF_ALARM_RESPONSES] = rules
    global_entry["updated_at"] = time.time()
    data["__global__"] = global_entry
    await package._persist_config_store(hass, data)
    _notify_alarmo_frontend(hass)
    return rules


async def async_skip_next_arm(hass) -> bool:
    """Whether a member asked to hold off the next presence auto-arm."""
    from importlib import import_module

    from .ws_auth import _load_config_store

    package = import_module(__package__)
    data = await _load_config_store(hass)
    global_entry = package._get_global_entry(data)
    return bool(global_entry.get(package.CONF_ALARM_SKIP_NEXT))


async def async_set_skip_next_arm(hass, skip: bool) -> None:
    """One-shot: the auto-away runtime clears it as it consumes it."""
    from importlib import import_module

    from .ws_auth import _load_config_store

    package = import_module(__package__)
    data = await _load_config_store(hass)
    global_entry = package._get_global_entry(data)
    global_entry[package.CONF_ALARM_SKIP_NEXT] = bool(skip)
    global_entry["updated_at"] = time.time()
    data["__global__"] = global_entry
    await package._persist_config_store(hass, data)
    _notify_alarmo_frontend(hass)


async def async_setup_alarm_engine(hass) -> None:
    """Runs at (or after) EVENT_HOMEASSISTANT_STARTED, and on toggle-on.

    Converges over restarts: plant -> restart -> entry -> provision. Each boot
    does the next missing step and every step is idempotent. With the toggle
    off it does nothing at all; turning it off later does not uninstall an
    already-planted engine, it only stops further convergence.
    """
    if not await async_engine_enabled(hass):
        _LOGGER.debug("Finest alarm: engine not enabled for this home")
        return
    ensured = await async_ensure_alarmo_installed(hass)
    if ensured["restart_required"]:
        from . import ha_changes
        from .go2rtc_coturn import is_supervised_host

        if ensured.get("first_install") and is_supervised_host(hass):
            # The one restart the alarm switch promises.
            ha_changes.log_entry(
                hass,
                "Finest installed its alarm (Alarmo) in custom_components/alarmo "
                "and is restarting Home Assistant once to finish",
            )
            await hass.services.async_call("homeassistant", "restart", {}, blocking=False)
        elif ensured.get("first_install"):
            await ha_changes.async_notice(
                hass,
                ha_changes.NOTICE_ALARM_RESTART,
                "Finest alarm",
                "Finest installed its alarm (Alarmo). Restart Home Assistant to finish.",
                restart=True,
            )
        else:
            await ha_changes.async_notice(
                hass,
                ha_changes.NOTICE_ALARM_RESTART,
                "Finest alarm",
                ha_changes.ALARM_RESTART_MESSAGE,
                restart=True,
                details=[
                    "Finest replaced custom_components/alarmo with its own copy "
                    "(a Finest update, or the files there were changed).",
                ],
            )
        return
    if not alarm_available(hass):
        created = await async_ensure_alarmo_config_entry(hass)
        if not created:
            return
    await async_sync_code_mode_change(hass)
    await _async_rearm_after_siren_once(hass)
    async_keep_arm_state(hass)
    entity_id = alarm_entity_id(hass)
    if entity_id:
        await _async_provision_triggered_notification(hass, entity_id)
        await _async_provision_presence_suite(hass, entity_id)


#: Global config key: the alarm automations Finest has added to this home.
#: Each is added once; one the household deletes stays deleted.
CONF_ALARM_PROVISIONED = "alarm_provisioned_definitions"


async def _async_provisioned(hass, existing: set[str]) -> set[str]:
    """Definitions Finest already added. Homes from before this record count
    whatever exists now as added, so nothing they deleted earlier returns."""
    from . import config_storage as fcfg

    store = fcfg.get_store(hass, DOMAIN, fcfg.STORAGE_KEY_CONFIG)
    raw = await store.async_load()
    global_entry = fcfg.get_global_entry(raw if isinstance(raw, dict) else {})
    recorded = global_entry.get(CONF_ALARM_PROVISIONED)
    if isinstance(recorded, list):
        return {str(d) for d in recorded}
    return set(existing)


#: In the global config: the option below was set once. A key of its own, as a
#: home without CONF_ALARM_PROVISIONED still has to read as one from before it.
CONF_REARM_AFTER_SIREN_SET = "alarm_rearm_after_siren_set"


async def _async_rearm_after_siren_once(hass) -> None:
    """Back to armed when the siren time ends, whatever is still open (INTF-3).

    Alarmo arms again after the siren unless a sensor is still open, and then
    disarms: a burglar who left the window open left a house with no alarm.
    ``ignore_blocking_sensors_after_trigger`` is Alarmo's own option for it.
    Set once, so an administrator who turns it off in Alarmo keeps it off.
    """
    from . import config_storage as fcfg  # noqa: PLC0415

    coordinator = _coordinator(hass)
    if coordinator is None:
        return
    store = fcfg.get_store(hass, DOMAIN, fcfg.STORAGE_KEY_CONFIG)
    raw = await store.async_load()
    global_entry = fcfg.get_global_entry(raw if isinstance(raw, dict) else {})
    if global_entry.get(CONF_REARM_AFTER_SIREN_SET):
        return
    config = coordinator.store.async_get_config() or {}
    if not config.get("ignore_blocking_sensors_after_trigger"):
        await coordinator.async_update_config(
            {"ignore_blocking_sensors_after_trigger": True}
        )
    await fcfg.edit_global(
        hass, DOMAIN, lambda entry: entry.update({CONF_REARM_AFTER_SIREN_SET: True})
    )


#: hass.data[DOMAIN]: the listener below, and the last state per Alarmo area.
DATA_KEEP_STATE_UNSUB = "alarm_keep_state_unsub"
#: hass.data: read by the vendored panel when Home Assistant has no saved state
#: for it (UPSTREAM.md, the sixth patch).
DATA_LAST_STATES = "finest_app_alarm_last_states"


def async_keep_arm_state(hass) -> None:
    """Save the armed state when it changes, not only every fifteen minutes.

    Home Assistant writes what entities restore from every 15 minutes and at a
    clean stop. A power cut soon after arming brought the home back with the
    state from before, disarmed, and told nobody (INTF-2).
    """
    root = hass.data.setdefault(DOMAIN, {})
    if root.get(DATA_KEEP_STATE_UNSUB):
        return
    from homeassistant.const import EVENT_STATE_CHANGED  # noqa: PLC0415
    from homeassistant.core import callback  # noqa: PLC0415
    from homeassistant.helpers.restore_state import RestoreStateData  # noqa: PLC0415

    async def _save() -> None:
        try:
            await RestoreStateData.async_save_persistent_states(hass)
        except Exception:  # noqa: BLE001 - the regular save still runs
            _LOGGER.exception("Finest alarm: could not save the armed state")

    def _follow_restored_arming() -> None:
        """Whoever waited for this arm is gone with the restart: if it fails at
        the end of the delay, the owners hear it from here."""

        async def _follow() -> None:
            if not await async_arming_failed(hass):
                return
            from .alarm_code_guard import async_notify_owners  # noqa: PLC0415

            await async_notify_owners(
                hass,
                alarm_entity_id(hass),
                message=(
                    "The alarm was not set. It was arming when Home Assistant "
                    "restarted, and a sensor was open or not ready at the end."
                ),
                tag="finest_alarm_not_armed",
            )

        hass.async_create_background_task(_follow(), "finest alarm restored arming")

    @callback
    def _is_alarm(event_data) -> bool:
        return str(event_data.get("entity_id") or "").startswith("alarm_control_panel.")

    @callback
    def _changed(event) -> None:
        new, old = event.data.get("new_state"), event.data.get("old_state")
        if new is None or new.state in ("unavailable", "unknown"):
            return
        if old is not None and old.state == new.state:
            return
        if new.state == "arming" and (old is None or old.state in ("unavailable", "unknown")):
            _follow_restored_arming()
        last = hass.data.setdefault(DATA_LAST_STATES, {})
        for area_id, entity in ((_alarmo_data(hass) or {}).get("areas") or {}).items():
            if getattr(entity, "entity_id", "") == new.entity_id:
                last[area_id] = (new.state, new.attributes.get("arm_mode"))
        hass.async_create_task(_save())

    root[DATA_KEEP_STATE_UNSUB] = hass.bus.async_listen(
        EVENT_STATE_CHANGED, _changed, event_filter=_is_alarm
    )
    if str(getattr(_alarm_entity(hass), "state", "") or "") == "arming":
        # Alarmo came up before this listener did.
        _follow_restored_arming()


async def _async_mark_provisioned(hass, definition_ids: set[str]) -> None:
    from . import config_storage as fcfg

    await fcfg.edit_global(
        hass,
        DOMAIN,
        lambda entry: entry.update({CONF_ALARM_PROVISIONED: sorted(definition_ids)}),
    )


async def _async_provision_triggered_notification(hass, entity_id: str) -> None:
    """Provision the "Alarm triggered" system automation once, ever: one the
    household deleted is not added again."""
    from . import system_automations as sysauto

    existing = {row["definition_id"] for row in sysauto.list_wire_rows(hass)}
    provisioned = await _async_provisioned(hass, existing)
    if sysauto.DEFINITION_ALARM in provisioned or sysauto.DEFINITION_ALARM in existing:
        if sysauto.DEFINITION_ALARM not in provisioned:
            await _async_mark_provisioned(hass, provisioned | {sysauto.DEFINITION_ALARM})
        return
    try:
        await sysauto.upsert_instance(
            hass,
            sysauto.DEFINITION_ALARM,
            {"name": "Alarm", "panel_entity_id": entity_id},
        )
        await _async_mark_provisioned(hass, provisioned | {sysauto.DEFINITION_ALARM})
        from . import ha_changes

        ha_changes.log_entry(
            hass, f"Finest added the “Alarm triggered” automation for {entity_id}"
        )
    except Exception:  # noqa: BLE001 - retried on the next start
        _LOGGER.exception(
            "Finest alarm: could not add the alarm notification. "
            "Finest tries again at the next start"
        )


async def _async_provision_presence_suite(hass, panel_entity_id: str) -> None:
    """Provision the presence definitions once each, ever.

    Auto-away, night and auto-disarm are created DISABLED — a fleet update
    must never start arming (or disarming) houses on its own; the enable
    sheet is the household's opt-in. Only the disarmed-while-away warning
    ships on: it is a notification, and missing it costs more than reading
    it. After creation each row belongs to the household like any system
    automation.
    """
    from . import presence_engine as fpresence
    from . import system_automations as sysauto

    desired = (
        (fpresence.DEFINITION_AUTO_AWAY, {}, False),
        (
            fpresence.DEFINITION_DISARMED_AWAY,
            {"panel_entity_id": panel_entity_id},
            True,
        ),
        (fpresence.DEFINITION_NIGHT, {}, False),
        (fpresence.DEFINITION_ARRIVAL, {}, False),
    )
    existing = {row["definition_id"] for row in sysauto.list_wire_rows(hass)}
    provisioned = await _async_provisioned(hass, existing)
    if not existing <= provisioned:
        provisioned |= {d for d, _, _ in desired if d in existing}
        await _async_mark_provisioned(hass, provisioned)
    for definition_id, payload, enabled in desired:
        # Added once ever: one the household deleted stays deleted.
        if definition_id in existing or definition_id in provisioned:
            continue
        try:
            await sysauto.upsert_instance(
                hass, definition_id, payload, enabled=enabled
            )
            provisioned.add(definition_id)
            await _async_mark_provisioned(hass, provisioned)
            from . import ha_changes

            ha_changes.log_entry(
                hass,
                f"Finest added the alarm automation {definition_id} "
                f"({'on' if enabled else 'off until you turn it on'})",
            )
        except Exception:  # noqa: BLE001 - retried on the next start
            _LOGGER.exception(
                "Finest alarm: could not add the %s automation. Finest tries "
                "again at the next start",
                definition_id,
            )


# --- Engine access (duck-typed through hass.data["alarmo"]) ------------------


def _alarmo_data(hass) -> dict | None:
    data = hass.data.get(ALARMO_DOMAIN)
    return data if isinstance(data, dict) else None


def _coordinator(hass):
    data = _alarmo_data(hass)
    return data.get("coordinator") if data else None


def alarm_available(hass) -> bool:
    return _coordinator(hass) is not None


def pending_restart(hass) -> bool:
    return bool(hass.data.get(DOMAIN, {}).get(DATA_PENDING_RESTART))


def alarm_entity_id(hass) -> str:
    """The (single-area) panel entity, or the master when areas grew."""
    data = _alarmo_data(hass)
    if not data:
        return ""
    master = data.get("master")
    if master is not None and getattr(master, "entity_id", ""):
        return master.entity_id
    for entity in (data.get("areas") or {}).values():
        eid = getattr(entity, "entity_id", "")
        if eid:
            return eid
    return ""


def _alarm_entity(hass):
    """The live panel entity object — master first, else the first area.

    The same pick :func:`alarm_entity_id` makes, so a helper acting on "the
    alarm" acts on the entity the overview and the app are already showing.
    Multi-area homes need the admin panel (docs/alarm.md, known limitations).
    """
    data = _alarmo_data(hass)
    if not data:
        return None
    master = data.get("master")
    if master is not None:
        return master
    for entity in (data.get("areas") or {}).values():
        return entity
    return None


async def async_disarm(hass) -> None:
    """Disarm through the entity, PIN-free (``skip_code``).

    For callers that already carry their own authorization — the instant-
    disarm HTTP view behind the owner toggle + per-member permission, and
    the presence automations. The household PIN exists nowhere outside the
    Alarmo store, and this path never asks for it.
    """
    entity = _alarm_entity(hass)
    if entity is None:
        raise ValueError("The alarm engine is not available.")
    await entity.async_alarm_disarm(None, skip_code=True)


async def async_arm(
    hass,
    mode: str,
    *,
    bypass_open_sensors: bool = False,
    skip_delay: bool = False,
) -> bool:
    """Arm through the entity, PIN-free; True when the arm took.

    False means Alarmo refused — an open sensor without bypass is the usual
    reason — and the caller decides what to tell the household about it.
    ``async_handle_arm_request`` (the entry point Alarmo's own services use;
    the ``async_alarm_arm_*`` wrappers discard its outcome) returns ``False``
    only for the early refusals; an open-sensor failure happens inside the
    synchronous arm callback and shows as the state not leaving where it was
    — so the state after the call is the verdict.
    """
    import asyncio  # noqa: PLC0415

    entity = _alarm_entity(hass)
    if entity is None:
        raise ValueError("The alarm engine is not available.")
    arm_mode = str(mode or "").strip()
    if arm_mode not in ARM_MODES:
        raise ValueError(f"Unknown arm mode: {mode}")
    result = await entity.async_handle_arm_request(
        arm_mode,
        skip_code=True,
        bypass_open_sensors=bool(bypass_open_sensors),
        skip_delay=bool(skip_delay),
    )
    if result is False:
        return False
    # The mode asked for: a refused switch from Home to Away stays in Home,
    # which also starts with "armed" and read as done (INTF-8). With more than
    # one area the panel for all of them follows its areas a moment later.
    for _ in range(10):
        if str(getattr(entity, "state", "") or "") in ("arming", arm_mode):
            return True
        await asyncio.sleep(0)
    return False


#: Alarmo fires this when an arm fails, also at the end of the exit delay.
EVENT_FAILED_TO_ARM = "alarmo_failed_to_arm"


async def async_arming_failed(hass, *, timeout: float = 660.0) -> bool:
    """After an arm that started an exit delay: True when it failed at the end.

    An open sensor is allowed while the delay runs and refuses the arm when it
    is over, long after :func:`async_arm` said yes. False when it armed, when
    somebody disarmed in the meantime, or when nothing was said in time.
    """
    import asyncio  # noqa: PLC0415

    from homeassistant.core import callback  # noqa: PLC0415

    if str(getattr(_alarm_entity(hass), "state", "") or "") != "arming":
        return False
    failed = asyncio.Event()

    # A plain function would be called from a worker thread.
    @callback
    def _failed(_event) -> None:
        failed.set()

    unsub = hass.bus.async_listen(EVENT_FAILED_TO_ARM, _failed)
    try:
        waited = 0.0
        while waited < timeout:
            try:
                await asyncio.wait_for(failed.wait(), 1.0)
                return True
            except TimeoutError:
                waited += 1.0
            if str(getattr(_alarm_entity(hass), "state", "") or "") != "arming":
                # The new state can show before the event has gone round.
                try:
                    await asyncio.wait_for(failed.wait(), 1.0)
                except TimeoutError:
                    return False
                return True
        return False
    finally:
        unsub()


def _first_area_id(hass) -> str:
    coordinator = _coordinator(hass)
    if coordinator is None:
        return ""
    areas = coordinator.store.async_get_areas() or {}
    for area_id in areas:
        return str(area_id)
    return ""


# --- Fleet health (reported in diagnostics raw.alarm) ------------------------


async def async_health(hass) -> dict[str, Any]:
    """The alarm engine's state, as the fleet dashboard needs to see it.

    Shipped inside the diagnostics payload's ``raw`` block (stats_client) —
    raw only, because the backend's validation rejects unknown top-level
    fields and a 400 silently drops the whole report. ``ok`` folds the state
    down to the one bit worth alerting on: a home that enabled the alarm and
    does not have a working panel entity. A home with the toggle off is
    healthy by definition.
    """

    def _disk() -> dict[str, Any]:
        source = vendored_dir()
        target = installed_dir(hass)
        installed = target.is_dir()
        return {
            "installed": installed,
            "installed_version": (
                ".".join(map(str, _manifest_version(target))) if installed else ""
            ),
            "vendored_version": (
                ".".join(map(str, _manifest_version(source)))
                if source.is_dir()
                else ""
            ),
            "plant_pending": plant_needed(source, target),
        }

    info = await hass.async_add_executor_job(_disk)
    enabled = await async_engine_enabled(hass)
    entries = hass.config_entries.async_entries(ALARMO_DOMAIN)
    if entries:
        state = getattr(entries[0], "state", None)
        entry_state = str(getattr(state, "value", state or "")).lower()
    else:
        entry_state = "missing"
    panel = alarm_entity_id(hass)
    panel_state = ""
    if panel:
        state_obj = hass.states.get(panel)
        panel_state = str(getattr(state_obj, "state", "") or "")
    available = alarm_available(hass)
    ok = (not enabled) or (
        info["installed"]
        and entry_state == "loaded"
        and available
        and panel_state not in ("", "unavailable", "unknown")
    )
    return {
        "enabled": enabled,
        **info,
        "entry_state": entry_state,
        "available": available,
        "pending_restart": pending_restart(hass),
        "panel_entity_id": panel,
        "panel_state": panel_state,
        "ok": ok,
    }


# --- Household surface (called by ws_alarm) ----------------------------------


def _sensor_wire(config: dict) -> dict[str, Any]:
    """The slice of an Alarmo sensor entry the app renders."""
    return {
        "type": config.get("type") or "other",
        "modes": list(config.get("modes") or []),
        "always_on": bool(config.get("always_on")),
        "use_entry_delay": bool(config.get("use_entry_delay")),
        "use_exit_delay": bool(config.get("use_exit_delay")),
        "allow_open": bool(config.get("allow_open")),
        "trigger_unavailable": bool(config.get("trigger_unavailable")),
        "entry_delay": config.get("entry_delay"),
        "delay_on": config.get("delay_on"),
        "enabled": bool(config.get("enabled", True)),
    }


def _entity_device_class(hass, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    if state is None:
        return ""
    attrs = getattr(state, "attributes", {}) or {}
    return str(
        attrs.get("device_class") or attrs.get("original_device_class") or ""
    ).strip().lower()


async def async_eligible_sensor_ids(hass) -> list[str]:
    """binary_sensors the household may put on the alarm.

    Panel-allowlisted (never all of HA — same rule as every picker) and of a
    security device class. Sensors already configured stay listed even if the
    allowlist later shrank, so they can still be edited off the alarm.

    The allowlist lives in the config store's ``__global__`` entry — not in
    the config-entry options, which an earlier version read and which made
    the picker offer nothing beyond the already-configured sensors.
    """
    from importlib import import_module

    from .ws_auth import _load_config_store

    package = import_module(__package__)
    data = await _load_config_store(hass)
    global_entry = package._get_global_entry(data)
    allowlist = set(
        package._merged_related_entities_allowlist(global_entry, hass)
    )
    # The merged allowlist deliberately includes Finest's own entities so the
    # doorbell reaches dashboards -- but its presence-style binary sensor is
    # not an intrusion sensor, and none of our own entities belong on the
    # alarm.
    own = set(
        package._normalize_related_entity_ids(
            package._finest_own_dashboard_entity_ids(hass)
        )
    )
    eligible = [
        entity_id
        for entity_id in allowlist - own
        if entity_id.startswith("binary_sensor.")
        and _entity_device_class(hass, entity_id) in SECURITY_SENSOR_DEVICE_CLASSES
    ]
    coordinator = _coordinator(hass)
    if coordinator is not None:
        for entity_id in coordinator.store.async_get_sensors() or {}:
            if entity_id not in eligible:
                eligible.append(entity_id)
    return sorted(eligible)


def _household_code_user(coordinator) -> dict | None:
    for user in (coordinator.store.async_get_users() or {}).values():
        if user.get("name") == HOUSEHOLD_CODE_USER:
            return user
    return None


async def async_build_overview(hass) -> dict[str, Any]:
    coordinator = _coordinator(hass)
    if coordinator is None:
        return {
            "available": False,
            "pending_restart": pending_restart(hass),
        }
    eligible = await async_eligible_sensor_ids(hass)
    skip_next_arm = await async_skip_next_arm(hass)
    responses = await async_get_responses(hass)
    config = coordinator.store.async_get_config() or {}
    area_id = _first_area_id(hass)
    areas = coordinator.store.async_get_areas() or {}
    modes = (areas.get(area_id) or {}).get("modes") or {}
    sensors = coordinator.store.async_get_sensors() or {}
    household_user = _household_code_user(coordinator)
    return {
        "available": True,
        "pending_restart": False,
        "entity_id": alarm_entity_id(hass),
        "area_id": area_id,
        "modes": {
            mode: {
                "enabled": bool((modes.get(mode) or {}).get("enabled")),
                "exit_time": (modes.get(mode) or {}).get("exit_time"),
                "entry_time": (modes.get(mode) or {}).get("entry_time"),
                "trigger_time": (modes.get(mode) or {}).get("trigger_time"),
            }
            for mode in ARM_MODES
        },
        "config": {
            "code_arm_required": bool(config.get("code_arm_required")),
            "code_disarm_required": bool(config.get("code_disarm_required")),
            "has_household_code": bool(
                household_user and household_user.get("enabled", True)
            ),
            # Finest policy flags from the config store, not Alarmo keys.
            "skip_next_arm": skip_next_arm,
        },
        "sensors": {
            entity_id: _sensor_wire(sensor)
            for entity_id, sensor in sensors.items()
        },
        "eligible_sensors": [
            {
                "entity_id": entity_id,
                "device_class": _entity_device_class(hass, entity_id),
            }
            for entity_id in eligible
        ],
        "responses": responses,
    }


def default_sensor_payload(device_class: str) -> dict[str, Any]:
    """Server-side defaults for a sensor newly added to the alarm.

    Environmental sensors (smoke, gas, leak…) guard around the clock and fire
    instantly; openings and motion participate in armed modes with the entry/
    exit dance. The app may override any of it in the same call.
    """
    sensor_type = _DEVICE_CLASS_TO_ALARMO_TYPE.get(device_class, "other")
    if sensor_type == "environmental":
        return {
            "type": sensor_type,
            "modes": [],
            "always_on": True,
            "use_entry_delay": False,
            "use_exit_delay": False,
        }
    return {
        "type": sensor_type,
        "modes": ["armed_away", "armed_home", "armed_night"],
        "always_on": False,
        "use_entry_delay": True,
        "use_exit_delay": True,
    }


async def async_set_sensor(hass, entity_id: str, changes: dict[str, Any]) -> None:
    """Create, update, or (with ``remove``) drop one alarm sensor."""
    coordinator = _coordinator(hass)
    if coordinator is None:
        raise ValueError("The alarm engine is not available.")
    entity_id = str(entity_id or "").strip()
    if not entity_id.startswith("binary_sensor."):
        raise ValueError("Alarm sensors must be binary sensors.")

    existing = (coordinator.store.async_get_sensors() or {}).get(entity_id)
    if changes.get("remove"):
        if existing is None:
            raise KeyError(entity_id)
        coordinator.async_update_sensor_config(entity_id, {"remove": True})
        _notify_alarmo_frontend(hass)
        return

    if existing is None and entity_id not in await async_eligible_sensor_ids(hass):
        raise ValueError(
            "Only security sensors approved for the Finest app can be added to "
            "the alarm."
        )

    modes = changes.get("modes")
    if modes is not None:
        bad = [mode for mode in modes if mode not in ARM_MODES]
        if bad:
            raise ValueError(f"Unknown arm modes: {bad}")

    if existing is None:
        payload = default_sensor_payload(_entity_device_class(hass, entity_id))
        payload["area"] = _first_area_id(hass)
        payload["enabled"] = True
    else:
        payload = {}
    for key in (
        "type",
        "modes",
        "always_on",
        "use_entry_delay",
        "use_exit_delay",
        "allow_open",
        "trigger_unavailable",
        "enabled",
    ):
        if key in changes and changes[key] is not None:
            payload[key] = changes[key]
    # Nullable overrides: an explicit None clears them back to the mode's
    # value, so presence -- not non-None-ness -- is what forwards them.
    for key in ("entry_delay", "delay_on"):
        if key in changes:
            payload[key] = changes[key]
    if payload.get("type") and payload["type"] not in (
        "door",
        "window",
        "motion",
        "tamper",
        "environmental",
        "other",
    ):
        raise ValueError(f"Unknown sensor type: {payload['type']}")
    coordinator.async_update_sensor_config(entity_id, payload)
    _notify_alarmo_frontend(hass)


async def async_set_mode(hass, mode: str, changes: dict[str, Any]) -> None:
    """Update one arm mode (enabled / delays) on the single area.

    Always writes the full modes dict — merged current state plus the change —
    so store-side replace-vs-merge semantics cannot drop the other modes.
    """
    coordinator = _coordinator(hass)
    if coordinator is None:
        raise ValueError("The alarm engine is not available.")
    if mode not in ARM_MODES:
        raise ValueError(f"Unknown arm mode: {mode}")
    area_id = _first_area_id(hass)
    if not area_id:
        raise ValueError("The alarm has no area yet.")
    areas = coordinator.store.async_get_areas() or {}
    current = dict((areas.get(area_id) or {}).get("modes") or {})
    merged: dict[str, dict[str, Any]] = {}
    for known in ARM_MODES:
        row = dict(current.get(known) or {})
        merged[known] = {
            "enabled": bool(row.get("enabled")),
            "exit_time": row.get("exit_time"),
            "entry_time": row.get("entry_time"),
            "trigger_time": row.get("trigger_time"),
        }
    target = merged[mode]
    for key in ("enabled", "exit_time", "entry_time", "trigger_time"):
        if key in changes and changes[key] is not None:
            target[key] = changes[key]
    await coordinator.async_update_area_config(area_id, {"modes": merged})
    _notify_alarmo_frontend(hass)


async def async_set_code_config(
    hass,
    *,
    code: str | None = None,
    clear_code: bool = False,
    code_arm_required: bool | None = None,
    code_disarm_required: bool | None = None,
) -> None:
    """The household PIN and where it is demanded.

    The PIN is one shared Alarmo user (:data:`HOUSEHOLD_CODE_USER`). Changing
    it recreates that user — Alarmo's update path insists on the old code,
    which an owner resetting a forgotten PIN cannot supply. Requiring a code
    with none set is refused: that would brick arming/disarming for everyone.
    """
    coordinator = _coordinator(hass)
    if coordinator is None:
        raise ValueError("The alarm engine is not available.")

    existing = _household_code_user(coordinator)
    if clear_code:
        if existing is not None:
            await coordinator.async_update_user_config(
                existing.get("user_id"), {"remove": True}
            )
        code_arm_required = False
        code_disarm_required = False
        code = None
    elif code is not None:
        code = str(code).strip()
        if not (4 <= len(code) <= 8) or not code.isdigit():
            raise ValueError("The alarm PIN must be 4-8 digits.")
        if existing is not None:
            await coordinator.async_update_user_config(
                existing.get("user_id"), {"remove": True}
            )
        err = await coordinator.async_update_user_config(
            None,
            {
                "name": HOUSEHOLD_CODE_USER,
                "code": code,
                "enabled": True,
                "can_arm": True,
                "can_disarm": True,
                "is_override_code": False,
            },
        )
        if isinstance(err, str) and err:
            raise ValueError(err)

    flags: dict[str, Any] = {}
    has_code = clear_code is False and (
        code is not None or _household_code_user(coordinator) is not None
    )
    for key, value in (
        ("code_arm_required", code_arm_required),
        ("code_disarm_required", code_disarm_required),
    ):
        if value is None:
            continue
        if value and not has_code:
            raise ValueError("Set a PIN before requiring one.")
        flags[key] = bool(value)
    if clear_code:
        flags = {"code_arm_required": False, "code_disarm_required": False}
    flags.update(
        _code_mode_change_flag(coordinator.store.async_get_config() or {}, flags)
    )
    if flags:
        await coordinator.async_update_config(flags)
    _notify_alarmo_frontend(hass)


async def async_check_code_change(
    hass, *, current_code: str | None, forgot_code: bool, user_id: str
) -> str:
    """Why the PIN may not be changed or relaxed now, or "" (APPF-1).

    An unlocked phone or a wall tablet signed in as the owner could take the PIN
    away while the alarm was armed, and then disarm. Wrong codes count with the
    ones typed on the panel (``alarm_code_guard``). Without the PIN it is changed
    only while the alarm is off, when knowing it would gain nothing.
    """
    coordinator = _coordinator(hass)
    if coordinator is None or _household_code_user(coordinator) is None:
        return ""
    entity_id = alarm_entity_id(hass)
    if forgot_code:
        state = hass.states.get(entity_id) if entity_id else None
        return "" if getattr(state, "state", "") == "disarmed" else "alarm_not_disarmed"
    code = str(current_code or "").strip()
    if not code:
        return "current_code_required"
    guard = hass.data.get("finest_app_alarm_code_guard")
    if guard is not None and not guard.begin(entity_id, user_id):
        return "invalid_code"
    user = None
    try:
        user = await coordinator.async_authenticate_user(code)
    finally:
        if guard is not None:
            guard.finish(entity_id, user_id, user_found=bool(user))
    return "" if user else "invalid_code"


def code_change_relaxes(hass, msg: dict) -> bool:
    """Whether ``alarm_set_config`` sets or removes the PIN, or stops asking for it."""
    if "code" in msg or msg.get("clear_code"):
        return True
    coordinator = _coordinator(hass)
    config = (coordinator.store.async_get_config() if coordinator else None) or {}
    return any(
        msg.get(key) is False and bool(config.get(key))
        for key in ("code_arm_required", "code_disarm_required")
    )


def _code_mode_change_flag(config: dict, flags: dict) -> dict[str, bool]:
    """``code_mode_change_required`` follows the other two code flags.

    While the panel is armed, Alarmo asks for the code to switch between armed
    modes only when this flag is on, and Home Assistant reads the entity's
    ``code_arm_required`` from it. Left at Alarmo's default (off), a member
    without the PIN could switch Home to Away and get the Away exit delay, in
    which doors and motion do not trip the alarm, over and over (UNREAD-1).
    Returns the one key to write, or nothing when it already agrees.
    """
    merged = {**config, **flags}
    want = bool(merged.get("code_arm_required") or merged.get("code_disarm_required"))
    if bool(config.get("code_mode_change_required")) == want:
        return {}
    return {"code_mode_change_required": want}


async def async_sync_code_mode_change(hass) -> None:
    """Once at startup: homes that set a PIN before ``code_mode_change_required``
    was written get it now (see :func:`_code_mode_change_flag`)."""
    coordinator = _coordinator(hass)
    if coordinator is None:
        return
    flag = _code_mode_change_flag(coordinator.store.async_get_config() or {}, {})
    if flag:
        await coordinator.async_update_config(flag)
        _LOGGER.info("Finest alarm: switching arm modes now asks for the PIN as well")


def _notify_alarmo_frontend(hass) -> None:
    """Keep the (admin-only) Alarmo panel in sync after proxied writes."""
    try:
        from homeassistant.helpers.dispatcher import async_dispatcher_send

        async_dispatcher_send(hass, "alarmo_update_frontend")
    except Exception:  # noqa: BLE001 - a stale admin panel is not worth failing a save
        _LOGGER.debug("Finest alarm: could not signal the Alarmo panel")


# --- The "Alarm triggered" system automation instance ------------------------


def normalize_slug(raw: Any) -> str:
    text = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    return "".join(ch for ch in text if ch.isalnum() or ch == "_")


@dataclass(frozen=True)
class AlarmInstance:
    """One provisioned "alarm triggered -> notify" automation."""

    slug: str
    name: str
    panel_entity_id: str
    notify_scope: str = "all_household"
    # Photographs the moment of the trip; empty means notify without one.
    camera_entity_id: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "name": self.name,
            "panel_entity_id": self.panel_entity_id,
            "notify_scope": self.notify_scope,
            "camera_entity_id": self.camera_entity_id,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> AlarmInstance | None:
        raw = raw or {}
        slug = normalize_slug(raw.get("slug")) or normalize_slug(raw.get("name"))
        panel_entity_id = str(raw.get("panel_entity_id") or "").strip()
        if not slug or not panel_entity_id.startswith("alarm_control_panel."):
            return None
        return cls(
            slug=slug,
            name=str(raw.get("name") or slug.replace("_", " ").title()).strip(),
            panel_entity_id=panel_entity_id,
            notify_scope=str(raw.get("notify_scope") or "all_household"),
            camera_entity_id=str(raw.get("camera_entity_id") or "").strip(),
        )

    @property
    def automation_id(self) -> str:
        return f"finest_system_alarm_{self.slug}"

    @property
    def automation_entity_id(self) -> str:
        return f"automation.{self.automation_id}"
