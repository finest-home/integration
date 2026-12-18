"""Finest-authored automations the household switches on, but cannot edit.

The in-app wizard produces automations that belong to whoever wrote them:
freely editable, deletable, and marked ``finest_app:wizard:`` (see
:mod:`.owner_ha_proxy`). *System* automations are the other kind — Finest
authors the logic, ships it with the integration, and versions it. A household
chooses whether one is on and configures the handful of things only it can know
(which plug the washing machine is on), and nothing else.

That split is what makes them upgradeable. Because the body is compiled from a
definition rather than stored as user data, raising
:attr:`SystemAutomationDef.version` re-provisions every instance on the next
start, and a fix ships to every home with the integration.

They are nonetheless *real* Home Assistant automations written into
``automations.yaml``, not hidden Python. That buys three things worth more than
the indirection costs: automation traces when a household reports that
something did not fire, the app's existing per-automation notification config
and per-member mutes (both keyed on ``automation.<id>``), and an
enable/disable switch that is just the automation entity's own.

Layering: this module owns *acting* — what happens once something is detected.
The detecting half lives in :mod:`.appliance_cycle`, deliberately apart, because
that is the part that needs a state machine rather than YAML.

Storage: ``finest/system_automations`` ::

    {"instances": {"<definition_id>": {"<slug>": {"enabled": bool,
                                                  "provisioned_version": int,
                                                  "instance": {...}}}}}
"""

from __future__ import annotations

import copy
import dataclasses
import logging
import re
import secrets
from dataclasses import dataclass, field
from typing import Any, Callable

from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store

from . import alarm_engine as alarm_eng
from . import appliance_cycle as ac
from . import automation_notification_storage as anotif
from . import doorbell as db
from . import doorbell_runtime as dr
from . import main_door_blink as mdb
from . import owner_ha_proxy as ohp
from . import presence_engine as presence
from .store_merge import merge_changes

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"

STORAGE_SUBDIR_FINEST = "finest"
STORAGE_KEY_SYSTEM_AUTOMATIONS = f"{STORAGE_SUBDIR_FINEST}/system_automations"
STORAGE_VERSION = 1

_STORE_KEY = "system_automation_store"
_MEM_KEY = "system_automations"
_INSTANCE_CACHE_KEY = "appliance_instances"
_DOORBELL_CACHE_KEY = "doorbell_instances"

#: Marks a generated automation as ours, the way ``finest_app:wizard:`` marks a
#: wizard one. Format: ``finest_app:system:<definition_id>:v<version>:<slug>``.
SYSTEM_DESCRIPTION_PREFIX = "finest_app:system:"

DEFINITION_APPLIANCE_CYCLE = "appliance_cycle"
DEFINITION_DOORBELL = "doorbell"
DEFINITION_ALARM = "alarm_triggered"

#: The sounds each stock automation's notification is seeded with:
#: ``sound`` from the app's iPhone short list (``kIosNotificationSounds`` in
#: ``lib/models/automation_notification_options.dart``), ``sound_android``
#: from its Android one (``kAndroidShortList``, shipped as ``res/raw/snd_*``:
#: the app's own Finest Alarm and Finest Doorbell, made to sound like the iPhone
#: presets, and AOSP sounds). They are
#: seeds: a household changes them in the app like any other automation's
#: sound, and ``finest_app.notify`` applies the stored value.
SYSTEM_AUTOMATION_SOUNDS: dict[str, dict[str, str]] = {
    DEFINITION_ALARM: {
        "sound": "3rd_party_critical.caf",
        "sound_android": "snd_finest_alarm",
    },
    presence.DEFINITION_AUTO_AWAY: {
        "sound": "Alert_3rdParty_Haptic.caf",
        "sound_android": "snd_bellatrix",
    },
    DEFINITION_DOORBELL: {
        "sound": "Doorbell.caf",
        "sound_android": "snd_finest_doorbell",
    },
    DEFINITION_APPLIANCE_CYCLE: {
        "sound": "PINDelete_AX.caf",
        "sound_android": "snd_proxima",
    },
}
_DEFAULT_SOUNDS = {"sound": "default", "sound_android": "default"}

#: Raised when the stock pairs change, so homes still on the previous ones move.
#: 1: iOS UISounds names, Android on the phone's default / alarm tone.
#: 2: the iPhone and Android short lists.
SOUNDS_SEED_VERSION = 2

#: What version 1 seeded, to tell an untouched config from a household's pick.
_PREVIOUS_STOCK_SOUNDS: dict[str, dict[str, str]] = {
    DEFINITION_ALARM: {"sound": "alarm.caf", "sound_android": "alarm"},
    presence.DEFINITION_AUTO_AWAY: {
        "sound": "3rd_party_critical.caf",
        "sound_android": "default",
    },
    DEFINITION_DOORBELL: {"sound": "Doorbell.caf", "sound_android": "default"},
    DEFINITION_APPLIANCE_CYCLE: {
        "sound": "sms-received2.caf",
        "sound_android": "default",
    },
}


def _sounds_seed_version(config: dict | None) -> int:
    try:
        return int((config or {}).get("sounds_seeded") or 0)
    except (TypeError, ValueError):
        return 0


def seeded_sounds(definition_id: str, existing: dict | None = None) -> dict[str, Any]:
    """The sound fields a seed writes.

    A new config gets the stock pair. One seeded by an older version gets the
    current pair only while it still has what Finest put there (the previous
    stock pair, or both "default"); a household's own pick stays, and only the
    marker moves, so a later choice of Default is never upgraded again. Empty
    when the config is already current, which is also why resetting the text
    never takes back a chosen sound.
    """
    marker = {"sounds_seeded": SOUNDS_SEED_VERSION}
    stock = SYSTEM_AUTOMATION_SOUNDS.get(definition_id, _DEFAULT_SOUNDS)
    if existing is None:
        return {**stock, **marker}
    if _sounds_seed_version(existing) >= SOUNDS_SEED_VERSION:
        return {}
    stored = (
        str(existing.get("sound") or "default"),
        str(existing.get("sound_android") or "default"),
    )
    finest_put_there = {("default", "default")}
    previous = _PREVIOUS_STOCK_SOUNDS.get(definition_id)
    if previous:
        finest_put_there.add((previous["sound"], previous["sound_android"]))
    if stored in finest_put_there:
        return {**stock, **marker}
    return marker


async def _upgrade_seeded_sounds(
    hass, key: str, existing: dict, definition_id: str
) -> None:
    """Bring a config seeded by an older version to the current stock sounds."""
    patch = seeded_sounds(definition_id, existing)
    if patch:
        await anotif.upsert_config(hass, key, {**existing, **patch})


def seeded_recipients(instance) -> dict[str, Any]:
    """The recipient fields of the panel's Send to, as the notify config holds them."""
    return {
        "scope": instance.notify_scope,
        "target_usernames": list(instance.notify_target_usernames),
    }


async def _refresh_seeded_config(
    hass, key: str, existing: dict, definition_id: str, instance
) -> None:
    """Keep an existing config in step with what the panel owns.

    The title and message are the household's once seeded and stay as they are.
    Who receives the push is not: Send to is the panel's setting, and the app
    never edits recipients for these automations (its enable sheet writes only
    text, level and sound), so every save carries the panel's choice through.
    Without this, changing Send to after the automation existed did nothing.
    """
    patch = seeded_sounds(definition_id, existing)
    current = anotif.normalize_config(existing)
    wanted = anotif.normalize_config(seeded_recipients(instance))
    for field_ in ("scope", "target_usernames"):
        if current[field_] != wanted[field_]:
            patch[field_] = wanted[field_]
    if patch:
        await anotif.upsert_config(hass, key, {**existing, **patch})


def system_description(definition_id: str, version: int, slug: str) -> str:
    return f"{SYSTEM_DESCRIPTION_PREFIX}{definition_id}:v{version}:{slug}"


# --- Settings schema ---------------------------------------------------------

FIELD_ENTITY = "entity"
FIELD_INT = "int"
FIELD_FLOAT = "float"
FIELD_BOOL = "bool"
FIELD_CHOICE = "choice"
FIELD_TEXT = "text"
#: A set of household usernames. The panel renders the home's own people.
FIELD_ACCOUNTS = "accounts"
#: A set of entity ids, filtered by ``domain`` / ``domains`` like ``FIELD_ENTITY``.
#: The panel renders a checkbox list; the app skips kinds it does not know, so
#: keep this installer-audience until the app learns it.
FIELD_ENTITIES = "entities"
#: Days of the week, Monday = 0. Rendered as a row of toggles.
FIELD_WEEKDAYS = "weekdays"
#: A wall-clock time of day, stored as "HH:MM:SS".
FIELD_TIME = "time"
#: Not a value: a heading and a paragraph, so a long form reads as sections
#: rather than a list of switches. Posts nothing back.
FIELD_SECTION = "section"

#: Who a field belongs to. The panel renders everything; the app renders only
#: what a household is entitled to decide. This is the whole of "app-side config
#: for users" -- a definition declares it once and both surfaces follow.
AUDIENCE_INSTALLER = "installer"
AUDIENCE_HOUSEHOLD = "household"


@dataclass(frozen=True)
class SettingField:
    """One configurable value, described well enough for the app to render it.

    The app has no per-definition knowledge: it draws a form from this schema
    and posts back a flat map. A future system automation therefore needs no app
    release, only new fields — the reason the schema travels over the wire
    instead of being duplicated in Dart.
    """

    key: str
    kind: str
    label: str
    required: bool = False
    #: Entity-picker filter for ``FIELD_ENTITY``. ``domains`` when more than one
    #: is acceptable — a doorbell unlocks through a lock *or* a script.
    domain: str = ""
    domains: tuple[str, ...] = ()
    device_class: str = ""
    minimum: float | None = None
    maximum: float | None = None
    step: float | None = None
    unit: str = ""
    choices: tuple[tuple[str, str], ...] = ()
    #: Hidden behind a disclosure. True for anything a household should not
    #: have to think about unless calibration went wrong.
    advanced: bool = False
    #: Which fold the field belongs in: "" (always shown), "messages" or
    #: "advanced". Lets the panel group a long form without hard-coding which
    #: fields exist.
    group: str = ""
    #: ``AUDIENCE_INSTALLER`` (wiring only the installer can know: which camera,
    #: which lock) or ``AUDIENCE_HOUSEHOLD`` (preferences the people living
    #: there own: when to auto-unlock, how many times a day).
    audience: str = AUDIENCE_INSTALLER
    help: str = ""
    #: Key of a bool field that must be on for this one to apply. The app greys
    #: the field out when it is off, which is the difference between a setting
    #: that does nothing and a setting that is not there.
    enabled_by: str = ""
    #: What a ``FIELD_BOOL`` starts as on the panel's new-instance form.
    default: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "kind": self.kind,
            "label": self.label,
            "required": self.required,
            "domain": self.domain,
            "domains": list(self.domains or ((self.domain,) if self.domain else ())),
            "device_class": self.device_class,
            "minimum": self.minimum,
            "maximum": self.maximum,
            "step": self.step,
            "unit": self.unit,
            "choices": [{"value": value, "label": label} for value, label in self.choices],
            "advanced": self.advanced,
            "group": self.group or ("advanced" if self.advanced else ""),
            "audience": self.audience,
            "help": self.help,
            "enabled_by": self.enabled_by,
            "default": self.default,
        }


@dataclass(frozen=True)
class SystemAutomationDef:
    id: str
    #: Bump to re-provision every instance on the next start. Any change to
    #: :attr:`compile_automation`'s output needs one, or homes keep the old body.
    version: int
    title: str
    description: str
    icon: str
    supports_multiple: bool
    settings_schema: tuple[SettingField, ...]
    parse_instance: Callable[[dict[str, Any]], Any | None]
    compile_automation: Callable[[Any, Any], dict[str, Any]]
    #: Entity domains a home must have for this to be offerable at all.
    required_domains: tuple[str, ...] = ()
    #: The Home Assistant automation category generated automations are filed
    #: under, which is the only thing that decides where the app lists them --
    #: its Automations tab filters each section by category name alone.
    category_name: str = ""
    #: Optional ``async (hass, instance, *, reset) -> None`` seeding this
    #: definition's notification config, for one that notifies.
    seed_notification: Callable[..., Any] | None = None
    #: Optional ``(instance) -> dict`` of definition-specific fields added to
    #: the wire row the panel and app read.
    extra_wire_fields: Callable[[Any], dict[str, Any]] | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "version": self.version,
            "title": self.title,
            "description": self.description,
            "icon": self.icon,
            "supports_multiple": self.supports_multiple,
            "required_domains": list(self.required_domains),
            "category_name": self.category_name,
            "settings_schema": [f.as_dict() for f in self.settings_schema],
            **self.extra,
        }


# --- The appliance cycle definition -----------------------------------------

#: Appliances file under "Power". The app displays that section as
#: "Appliances"; the category keeps its old name because every automation
#: already in a home is filed under it and renaming would orphan them all.
CATEGORY_APPLIANCES = "Power"
#: Doorbells file under "Security", which the app already lists.
CATEGORY_SECURITY = "Security"



#: Raise on any change to :func:`compile_appliance_automation`'s output — that
#: is what makes homes pick the fix up on their next start.
#:
#: 2: alias reads "<name> Notifications" rather than "<name> (Finest)".
#: 3: reminder and stuck titles carry the appliance emoji.
#: 4: the finished push carries fallback copy for a deleted notification config.
#: 5: reprovision so the notification config gets its seeded sounds.
#: 6: reprovision so it moves to the short-list sounds (SOUNDS_SEED_VERSION 2).
#: 7: notify steps carry continue_on_error (the service fails when no phone
#:    got the push).
APPLIANCE_CYCLE_VERSION = 8

_APPLIANCE_SCHEMA: tuple[SettingField, ...] = (
    SettingField(
        key="name",
        kind=FIELD_TEXT,
        label="Name",
        required=True,
        help="Shown in the notification.",
    ),
    SettingField(
        key="appliance_type",
        kind=FIELD_CHOICE,
        label="Appliance",
        required=True,
        choices=(
            (ac.APPLIANCE_WASHER, "Washing machine"),
            (ac.APPLIANCE_DRYER, "Dryer"),
            (ac.APPLIANCE_DISHWASHER, "Dishwasher"),
            (ac.APPLIANCE_GENERIC, "Other"),
        ),
        help="Chooses the starting thresholds and how long a quiet phase may last.",
    ),
    SettingField(
        key="power_entity_id",
        kind=FIELD_ENTITY,
        label="Power sensor",
        required=True,
        domain="sensor",
        device_class="power",
        help="The metering plug's power reading.",
    ),
    SettingField(
        key="plug_switch_entity_id",
        kind=FIELD_ENTITY,
        label="Plug switch",
        domain="switch",
        help="Optional. Enables switching the plug off after a cycle.",
    ),
    SettingField(
        key="door_entity_id",
        kind=FIELD_ENTITY,
        label="Door or lid sensor",
        domain="binary_sensor",
        help="Optional. Stops reminders once the appliance is opened.",
    ),
    SettingField(key="notify_on_finished", kind=FIELD_BOOL, label="Notify when finished"),
    SettingField(
        key="notify_on_stuck",
        kind=FIELD_BOOL,
        label="Warn if a cycle runs too long",
    ),
    SettingField(
        key="reminder_count",
        kind=FIELD_INT,
        label="Reminders",
        minimum=0,
        maximum=5,
        step=1,
        help="Extra nudges while the load is still untouched.",
    ),
    SettingField(
        key="reminder_interval_minutes",
        kind=FIELD_INT,
        label="Reminder interval",
        minimum=5,
        maximum=240,
        step=5,
        unit="min",
    ),
    SettingField(
        key="auto_power_off_minutes",
        kind=FIELD_INT,
        label="Switch the plug off after",
        minimum=0,
        maximum=240,
        step=5,
        unit="min",
        help="0 leaves the plug on.",
    ),
    SettingField(
        key="notify_scope",
        kind=FIELD_CHOICE,
        label="Send to",
        choices=(
            ("all_household", "Everyone in the household"),
            ("selected_accounts", "Selected people"),
        ),
        help="The household default. Each person can still mute it for themselves.",
    ),
    SettingField(
        key="notify_target_usernames",
        kind=FIELD_ACCOUNTS,
        label="People",
        help="Only used when sending to selected people.",
    ),
    # -- Message templates, one fold, per language. --
    SettingField(
        key="message_templates.en.finished",
        kind=FIELD_TEXT,
        label="Finished (English)",
        group="messages",
        help="The default a home starts with. A household may reword it in the app.",
    ),
    SettingField(
        key="message_templates.en.reminder",
        kind=FIELD_TEXT,
        label="Reminder (English)",
        group="messages",
    ),
    SettingField(
        key="message_templates.en.stuck",
        kind=FIELD_TEXT,
        label="Running too long (English)",
        group="messages",
    ),
    SettingField(
        key="message_templates.sr.finished",
        kind=FIELD_TEXT,
        label="Finished (Serbian)",
        group="messages",
    ),
    SettingField(
        key="message_templates.sr.reminder",
        kind=FIELD_TEXT,
        label="Reminder (Serbian)",
        group="messages",
    ),
    SettingField(
        key="message_templates.sr.stuck",
        kind=FIELD_TEXT,
        label="Running too long (Serbian)",
        group="messages",
    ),
    # -- Advanced: the calibration numbers. --
    SettingField(
        key="settings.start_watts",
        kind=FIELD_FLOAT,
        label="Starts above",
        minimum=0.5,
        maximum=3000,
        step=0.5,
        unit="W",
        advanced=True,
        group="advanced",
    ),
    SettingField(
        key="settings.stop_watts",
        kind=FIELD_FLOAT,
        label="Stops below",
        minimum=0,
        maximum=3000,
        step=0.5,
        unit="W",
        advanced=True,
        group="advanced",
    ),
    SettingField(
        key="settings.start_debounce_seconds",
        kind=FIELD_INT,
        label="Confirm start after",
        minimum=0,
        maximum=900,
        step=5,
        unit="s",
        advanced=True,
        group="advanced",
    ),
    SettingField(
        key="settings.stop_debounce_seconds",
        kind=FIELD_INT,
        label="Confirm finish after",
        minimum=30,
        maximum=3600,
        step=30,
        unit="s",
        advanced=True,
        group="advanced",
        help="Must be longer than the appliance's quietest phase mid-cycle.",
    ),
    SettingField(
        key="settings.min_cycle_seconds",
        kind=FIELD_INT,
        label="Ignore cycles shorter than",
        minimum=0,
        maximum=7200,
        step=60,
        unit="s",
        advanced=True,
        group="advanced",
    ),
    SettingField(
        key="settings.max_cycle_seconds",
        kind=FIELD_INT,
        label="Warn if longer than",
        minimum=600,
        maximum=24 * 3600,
        step=600,
        unit="s",
        advanced=True,
        group="advanced",
    ),
)

def _notify_action(
    instance: ac.ApplianceInstance,
    message: str,
    *,
    title: str,
    fallback: dict[str, str] | None = None,
) -> dict[str, Any]:
    """A ``finest_app.notify`` call.

    ``automation_entity_id`` is what makes per-member mutes work — the service
    checks it against each recipient's mute list — so it is never omitted.
    ``continue_on_error``: the service fails when no phone got the push, and
    that must not cancel the reminders or the plug switching off after it.
    """
    return {
        "action": f"{DOMAIN}.notify",
        "continue_on_error": True,
        "data": {
            "title": title,
            "message": message,
            **(fallback or {}),
            "automation_entity_id": instance.automation_entity_id,
            "data": {"tag": f"finest_appliance_{instance.slug}"},
        },
    }


def _acknowledged_conditions(instance: ac.ApplianceInstance) -> list[dict[str, Any]]:
    """States that mean "stop reminding me"."""
    conditions: list[dict[str, Any]] = [
        # A new cycle is under way; the previous load is plainly dealt with.
        {
            "condition": "state",
            "entity_id": instance.running_entity_id,
            "state": "on",
        }
    ]
    if instance.door_entity_id:
        conditions.append(
            {
                "condition": "state",
                "entity_id": instance.door_entity_id,
                "state": "on",
            }
        )
    if instance.plug_switch_entity_id:
        conditions.append(
            {
                "condition": "state",
                "entity_id": instance.plug_switch_entity_id,
                "state": "off",
            }
        )
    return conditions


def _reminder_block(
    instance: ac.ApplianceInstance, *, title: str, message: str
) -> dict[str, Any]:
    return {
        "alias": "Remind until unloaded",
        "repeat": {
            "count": instance.reminder_count,
            "sequence": [
                {"delay": {"minutes": instance.reminder_interval_minutes}},
                {
                    "alias": "Stop once the load has been dealt with",
                    "if": [
                        {
                            "condition": "or",
                            "conditions": _acknowledged_conditions(instance),
                        }
                    ],
                    "then": [{"stop": "Load acknowledged"}],
                },
                _notify_action(instance, message, title=title),
            ],
        },
    }


def _auto_power_off_block(instance: ac.ApplianceInstance) -> dict[str, Any]:
    return {
        "alias": "Switch the plug off",
        "sequence": [
            {"delay": {"minutes": instance.auto_power_off_minutes}},
            {
                # Never cut power to a cycle that started in the meantime.
                "condition": "state",
                "entity_id": instance.running_entity_id,
                "state": "off",
            },
            {
                "action": "switch.turn_off",
                "target": {"entity_id": instance.plug_switch_entity_id},
            },
        ],
    }


def compile_appliance_automation(hass, instance: ac.ApplianceInstance) -> dict[str, Any]:
    """Build the Home Assistant automation for one appliance.

    Triggers on the cycle *events* rather than on the running binary sensor
    switching off. The distinction matters: a run too short to be a real cycle
    also turns that sensor off, and must stay silent.

    Copy is resolved from the home's configured language at compile time, so
    changing the Home Assistant language and re-provisioning re-words every
    notification.
    """
    copy_ = instance.messages(
        getattr(getattr(hass, "config", None), "language", None)
    )
    # Reminder and stuck pushes carry their title inline, so they get the same
    # emoji-prefixed default the seeded finished push does. Consistency matters
    # here: these arrive in the same notification group.
    title = ac.default_title_for(instance.name, instance.appliance_type)

    finished_sequence: list[dict[str, Any]] = []
    if instance.notify_on_finished:
        # Deliberately blank. ``finest_app.notify`` only falls back to the
        # per-automation notification config when the call carries no text of
        # its own, so passing the compiled copy here would mean a household
        # rewording their own push and watching nothing change. Provisioning
        # seeds that config with this appliance's copy instead -- see
        # :func:`_seed_notification_config`.
        finished_sequence.append(
            _notify_action(
                instance,
                "",
                title="",
                # Only reached if the notification config is gone; a blank push
                # is worse than a slightly stale one.
                fallback={
                    "fallback_title": ac.default_title_for(
                        instance.name, instance.appliance_type
                    ),
                    "fallback_message": copy_["finished_message"],
                },
            )
        )

    follow_ups: list[dict[str, Any]] = []
    if instance.notify_on_finished and instance.reminder_count > 0:
        follow_ups.append(
            # Inline, unlike the finished push: the notification config holds
            # one message per automation, and that one belongs to the household.
            _reminder_block(
                instance, title=title, message=copy_["reminder_message"]
            )
        )
    if instance.plug_switch_entity_id and instance.auto_power_off_minutes > 0:
        follow_ups.append(_auto_power_off_block(instance))

    if len(follow_ups) == 1:
        # Unwrap: one follow-up needs no concurrency, and a flat sequence reads
        # far better in a trace.
        only = follow_ups[0]
        finished_sequence.extend(only.get("sequence") or [only])
    elif len(follow_ups) > 1:
        # Reminders and the power-off timer are independent clocks; running them
        # in series would make the plug wait for the last nudge.
        finished_sequence.append(
            {
                "parallel": [
                    block if "sequence" in block else {"sequence": [block]}
                    for block in follow_ups
                ]
            }
        )

    triggers: list[dict[str, Any]] = [
        {
            "trigger": "event",
            "event_type": ac.EVENT_BUS_CYCLE_FINISHED,
            "event_data": {"slug": instance.slug},
            "id": "finished",
        },
        {
            # Not acted on. It exists so ``mode: restart`` cancels any pending
            # reminder or power-off the moment the next cycle begins.
            "trigger": "event",
            "event_type": ac.EVENT_BUS_CYCLE_STARTED,
            "event_data": {"slug": instance.slug},
            "id": "started",
        },
    ]
    branches: list[dict[str, Any]] = []
    if finished_sequence:
        branches.append(
            {
                "alias": "Cycle finished",
                "conditions": [{"condition": "trigger", "id": "finished"}],
                "sequence": finished_sequence,
            }
        )
    if instance.notify_on_stuck:
        triggers.append(
            {
                "trigger": "event",
                "event_type": ac.EVENT_BUS_CYCLE_STUCK,
                "event_data": {"slug": instance.slug},
                "id": "stuck",
            }
        )
        branches.append(
            {
                "alias": "Cycle running too long",
                "conditions": [{"condition": "trigger", "id": "stuck"}],
                "sequence": [
                    _notify_action(instance, copy_["stuck_message"], title=title)
                ],
            }
        )

    return {
        "id": instance.automation_id,
        # Named for what it does, not what it is attached to. The household
        # sees this in Home Assistant's automation list and in the app's
        # Appliances section, and "Washing machine" alone says nothing about
        # why an automation exists.
        "alias": f"{instance.name} Notifications",
        "description": system_description(
            DEFINITION_APPLIANCE_CYCLE, APPLIANCE_CYCLE_VERSION, instance.slug
        ),
        # restart, so the "started" trigger above can cancel stale follow-ups.
        "mode": "restart",
        "triggers": triggers,
        "conditions": [],
        "actions": [{"choose": branches, "default": []}] if branches else [],
    }


async def _seed_notification_config(hass, instance, *, reset: bool = False) -> None:
    """Put this appliance's copy where the household can edit it.

    The generated automation sends its finished push with no text of its own, so
    this config *is* the message. The text is seeded only when there is nothing
    there yet: an installer changing the panel's default template must not
    silently overwrite copy a household has already reworded. ``reset`` is the
    explicit "put it back" action, which the panel offers as its own button.
    Recipients follow the panel's Send to on every save
    (:func:`_refresh_seeded_config`).
    """
    key = anotif.normalize_automation_key(instance.automation_id)
    existing = await anotif.get_config(hass, key)
    if not reset and existing is not None:
        await _refresh_seeded_config(
            hass, key, existing, DEFINITION_APPLIANCE_CYCLE, instance
        )
        return
    language = getattr(getattr(hass, "config", None), "language", None)
    await anotif.upsert_config(
        hass,
        key,
        {
            "enabled": True,
            "title": ac.default_title_for(instance.name, instance.appliance_type),
            "message": instance.messages(language)["finished_message"],
            **seeded_recipients(instance),
            **seeded_sounds(DEFINITION_APPLIANCE_CYCLE, existing),
        },
    )


APPLIANCE_CYCLE_DEF = SystemAutomationDef(
    id=DEFINITION_APPLIANCE_CYCLE,
    version=APPLIANCE_CYCLE_VERSION,
    title="Appliance cycle",
    description=(
        "Watches a metering plug and tells the household when the washing "
        "machine, dryer or dishwasher has finished."
    ),
    icon="mdi:washing-machine",
    supports_multiple=True,
    settings_schema=_APPLIANCE_SCHEMA,
    parse_instance=ac.ApplianceInstance.from_dict,
    compile_automation=compile_appliance_automation,
    required_domains=("sensor",),
    category_name=CATEGORY_APPLIANCES,
    seed_notification=_seed_notification_config,
    extra_wire_fields=lambda instance: {
        "running_entity_id": instance.running_entity_id
    },
    extra={
        "appliance_presets": {
            appliance_type: settings.as_dict()
            for appliance_type, settings in ac.APPLIANCE_PRESETS.items()
        },
        # Shown as placeholders, so an installer can see what a blank field
        # falls back to rather than guessing.
        "default_messages": {
            language: {
                appliance_type: ac.default_messages_for(language, appliance_type)
                for appliance_type in ac.APPLIANCE_TYPES
            }
            for language in ac.MESSAGES_BY_LANGUAGE
        },
    },
)

# --- The doorbell definition -------------------------------------------------

#: Raise on any change to :func:`compile_doorbell_automation`'s output.
#: 2: reprovision so the notification config gets its seeded sounds.
#: 3: reprovision so it moves to the short-list sounds (SOUNDS_SEED_VERSION 2).
DOORBELL_VERSION = 4

_DOORBELL_SCHEMA: tuple[SettingField, ...] = (
    SettingField(
        key="name",
        kind=FIELD_TEXT,
        label="Name",
        required=True,
        help="Shown in the notification.",
    ),
    SettingField(
        key="trigger_source",
        kind=FIELD_CHOICE,
        label="Triggered by",
        required=True,
        choices=(
            (db.TRIGGER_EVENT_ENTITY, "The doorbell's event entity"),
            (db.TRIGGER_WEBHOOK, "A webhook the doorbell posts to"),
        ),
        help=(
            "The event entity needs no setup. Use the webhook when the "
            "doorbell integration is unreliable, or to be independent of it."
        ),
    ),
    SettingField(
        key="event_entity_id",
        kind=FIELD_ENTITY,
        label="Doorbell event",
        domain="event",
        help="The event entity that fires when someone presses the button.",
    ),
    SettingField(
        key="camera_entity_id",
        kind=FIELD_ENTITY,
        label="Camera",
        domain="camera",
        help=(
            "Pick the low-resolution channel if the doorbell offers one. Its "
            "snapshot takes one second instead of six."
        ),
    ),
    SettingField(
        key="unlock_entity_id",
        kind=FIELD_ENTITY,
        label="Unlocks",
        required=True,
        domains=("lock", "script"),
        help=(
            "A lock, or a script that opens the door. Anything else, such as a "
            "REST command or a relay, goes in a one-line script."
        ),
    ),
    SettingField(
        key="door_contact_entity_id",
        kind=FIELD_ENTITY,
        label="Door contact",
        domain="binary_sensor",
        help=(
            "Optional, but it is what proves the unlock worked. Without it a "
            "failed unlock still spends the day's allowance."
        ),
    ),
    # -- The household's own, rendered in the app. --
    SettingField(
        key="section.auto_unlock",
        kind=FIELD_SECTION,
        label="Opening on its own",
        audience=AUDIENCE_HOUSEHOLD,
        help=(
            "For a window you expect somebody (a delivery, the cleaner), the "
            "door can open without anyone answering. Outside it, and once the "
            "day's count is used up, a ring always waits for one of you."
        ),
    ),
    SettingField(
        key="settings.auto_unlock_enabled",
        kind=FIELD_BOOL,
        label="Open the door automatically",
        audience=AUDIENCE_HOUSEHOLD,
        default=False,
        help="Off is the safe answer. Everything below applies only when it is on.",
    ),
    SettingField(
        key="settings.auto_unlock_days",
        kind=FIELD_WEEKDAYS,
        label="On these days",
        audience=AUDIENCE_HOUSEHOLD,
        enabled_by="settings.auto_unlock_enabled",
    ),
    SettingField(
        key="settings.auto_unlock_start",
        kind=FIELD_TIME,
        label="From",
        audience=AUDIENCE_HOUSEHOLD,
        enabled_by="settings.auto_unlock_enabled",
    ),
    SettingField(
        key="settings.auto_unlock_end",
        kind=FIELD_TIME,
        label="Until",
        audience=AUDIENCE_HOUSEHOLD,
        enabled_by="settings.auto_unlock_enabled",
    ),
    SettingField(
        key="settings.daily_allowance",
        kind=FIELD_INT,
        label="Times a day",
        minimum=0,
        maximum=20,
        step=1,
        audience=AUDIENCE_HOUSEHOLD,
        enabled_by="settings.auto_unlock_enabled",
        help="How often the door may open on its own before it starts asking.",
    ),
    SettingField(
        key="settings.notify_on_auto_unlock",
        kind=FIELD_BOOL,
        label="Tell me when it opens on its own",
        audience=AUDIENCE_HOUSEHOLD,
        enabled_by="settings.auto_unlock_enabled",
        help=(
            "Sends a note after the door opens without asking anyone. A ring "
            "that waits for an answer always reaches you, since otherwise there "
            "would be nothing to answer. Anyone who would rather not hear it "
            "can mute it for themselves."
        ),
    ),
    SettingField(
        key="notify_scope",
        kind=FIELD_CHOICE,
        label="Send to",
        choices=(
            ("all_household", "Everyone who can open the door"),
            ("selected_accounts", "Selected people"),
        ),
        help=(
            "Everyone who can open the door: people with this doorbell or its "
            "lock among their devices. Choose Selected people "
            "to tell someone who can't open it, such as a child at home. Each "
            "person can still mute it for themselves."
        ),
    ),
    SettingField(
        key="notify_target_usernames",
        kind=FIELD_ACCOUNTS,
        label="People",
        help="Only used when sending to selected people.",
    ),
    # -- Messages. --
    SettingField(
        key="message_templates.en.ring",
        kind=FIELD_TEXT,
        label="Someone rang (English)",
        group="messages",
    ),
    SettingField(
        key="message_templates.en.auto_unlocked",
        kind=FIELD_TEXT,
        label="Opened automatically (English)",
        group="messages",
    ),
    SettingField(
        key="message_templates.sr.ring",
        kind=FIELD_TEXT,
        label="Someone rang (Serbian)",
        group="messages",
    ),
    SettingField(
        key="message_templates.sr.auto_unlocked",
        kind=FIELD_TEXT,
        label="Opened automatically (Serbian)",
        group="messages",
    ),
    # -- Advanced. --
    SettingField(
        key="settings.confirm_window_seconds",
        kind=FIELD_INT,
        label="Wait for an answer",
        minimum=5,
        maximum=600,
        step=5,
        unit="s",
        advanced=True,
        group="advanced",
        help="How long a ring stays answerable before it gives up.",
    ),
    SettingField(
        key="settings.pre_arm_ttl_seconds",
        kind=FIELD_INT,
        label="\"Let the next visitor in\" lasts",
        minimum=60,
        maximum=24 * 3600,
        step=60,
        unit="s",
        advanced=True,
        group="advanced",
    ),
    SettingField(
        key="settings.snapshot_timeout_seconds",
        kind=FIELD_INT,
        label="Give the camera",
        minimum=1,
        maximum=30,
        step=1,
        unit="s",
        advanced=True,
        group="advanced",
        help="If the camera takes longer, the push goes out on time without a picture.",
    ),
    SettingField(
        key="settings.door_open_timeout_seconds",
        kind=FIELD_INT,
        label="Wait for the door to open",
        minimum=0,
        maximum=120,
        step=1,
        unit="s",
        advanced=True,
        group="advanced",
        help="0 records every unlock without checking the door actually opened.",
    ),
)


def parse_doorbell_instance(raw: dict[str, Any]) -> Any:
    """Parse, enforce the unlock allowlist, and mint a webhook id if needed."""
    instance = db.DoorbellInstance.from_dict(raw)
    if instance is None:
        return None
    if instance.unlock_entity_id:
        # Raises ValueError, which upsert_instance turns into invalid_request.
        dr.validate_unlock_target(instance.unlock_entity_id)
    if instance.trigger_source == db.TRIGGER_WEBHOOK and not instance.webhook_id:
        # Minted once and then persisted: the URL is a bearer secret, so
        # regenerating it on every save would break whatever was posting to it.
        instance = dataclasses.replace(
            instance, webhook_id=f"finest-doorbell-{secrets.token_urlsafe(24)}"
        )
    return instance


def compile_doorbell_automation(hass, instance) -> dict[str, Any]:
    """Build the automation. Its whole body is one service call.

    Everything a doorbell does needs a timeout, and none of it wants a fixed
    delay, so the work is in :func:`doorbell_runtime.async_handle_ring`. What
    stays here is what only a real automation gives: a trace when a household
    says nothing happened, an enable switch, and a notification config keyed on
    ``automation.<id>``.
    """
    if instance.trigger_source == db.TRIGGER_WEBHOOK:
        trigger = {
            "trigger": "webhook",
            "webhook_id": instance.webhook_id,
            "allowed_methods": ["POST"],
            "local_only": True,
            "id": "ring",
        }
    else:
        trigger = {
            "trigger": "state",
            "entity_id": instance.event_entity_id,
            # An event entity restores its event_type but not its timestamp, so
            # a power cycle brings it back at "unknown" with event_type still
            # "ring". Guarding the state it arrives *at* drops that. Not
            # not_from: the first real ring after a restart comes *from*
            # "unknown", and guarding that would throw the ring away.
            "not_to": ["unknown", "unavailable"],
            "id": "ring",
        }

    return {
        "id": instance.automation_id,
        "alias": f"{instance.name} Notifications",
        "description": system_description(
            DEFINITION_DOORBELL, DOORBELL_VERSION, instance.slug
        ),
        # single, not restart: a ring being handled is holding a confirm window
        # open, and someone leaning on the button must not cancel the answer
        # they are waiting for. Genuine repeats are deduped by timestamp anyway.
        "mode": "single",
        "max_exceeded": "silent",
        "triggers": [trigger],
        "conditions": [],
        "actions": [
            {
                "action": f"{DOMAIN}.doorbell_ring",
                "data": {"slug": instance.slug},
            }
        ],
    }


async def _seed_doorbell_notification(hass, instance, *, reset: bool = False) -> None:
    """Seed the ring push's text once; keep its recipients on the panel's Send to.

    Same split as :func:`_seed_notification_config`.
    """
    key = anotif.normalize_automation_key(instance.automation_id)
    existing = await anotif.get_config(hass, key)
    if not reset and existing is not None:
        await _refresh_seeded_config(hass, key, existing, DEFINITION_DOORBELL, instance)
        return
    copy_ = instance.messages(getattr(getattr(hass, "config", None), "language", None))
    await anotif.upsert_config(
        hass,
        key,
        {
            "enabled": True,
            "title": db.default_title_for(instance.name),
            "message": copy_["ring"],
            **seeded_recipients(instance),
            **seeded_sounds(DEFINITION_DOORBELL, existing),
        },
    )


DOORBELL_DEF = SystemAutomationDef(
    id=DEFINITION_DOORBELL,
    version=DOORBELL_VERSION,
    title="Doorbell",
    description=(
        "Answers the doorbell: a picture, a notification, and inside the hours "
        "the household chooses, opening the door without anyone walking to it."
    ),
    icon="mdi:doorbell-video",
    supports_multiple=True,
    settings_schema=_DOORBELL_SCHEMA,
    parse_instance=parse_doorbell_instance,
    compile_automation=compile_doorbell_automation,
    required_domains=("event",),
    category_name=CATEGORY_SECURITY,
    seed_notification=_seed_doorbell_notification,
    extra_wire_fields=lambda instance: {
        "webhook_path": (
            f"/api/webhook/{instance.webhook_id}" if instance.webhook_id else ""
        ),
    },
)


# --- The alarm-triggered definition ------------------------------------------

#: Bump on any change to :func:`compile_alarm_automation`'s output.
#: v2: the default message names the sensors that tripped.
#: v3: the body is one ``finest_app.alarm_triggered`` call — snapshot,
#: category and the sensor-naming message all moved into ``alarm_runtime``,
#: which runs at trip time (the doorbell's shape, for the doorbell's reasons).
#: v4: reprovision so the notification config gets its seeded sounds.
#: v5: reprovision so it moves to the short-list sounds (SOUNDS_SEED_VERSION 2).
ALARM_VERSION = 6

_ALARM_SCHEMA = (
    SettingField(
        key="panel_entity_id",
        kind=FIELD_ENTITY,
        label="Alarm panel",
        required=True,
        domain="alarm_control_panel",
        audience=AUDIENCE_INSTALLER,
        help=(
            "The panel this notification watches. Provisioned automatically "
            "against the built-in alarm; only point it elsewhere for a home "
            "with third-party alarm hardware."
        ),
    ),
    SettingField(
        key="camera_entity_id",
        kind=FIELD_ENTITY,
        label="Snapshot camera",
        required=False,
        domain="camera",
        audience=AUDIENCE_INSTALLER,
        help=(
            "Camera to photograph the moment the alarm trips; the picture "
            "is attached to the notification. Leave empty for a home without "
            "one, and the alert goes out without a picture."
        ),
    ),
)


def parse_alarm_instance(raw: dict[str, Any]) -> Any:
    raw = dict(raw or {})
    # The panel's generic creation form posts only the schema fields, and the
    # alarm schema deliberately has no name field -- single instance, fixed
    # identity. Default it so manual creation against a home's own panel
    # entity works the same as auto-provisioning.
    if not str(raw.get("slug") or "").strip() and not str(raw.get("name") or "").strip():
        raw["name"] = "Alarm"
    panel = str(raw.get("panel_entity_id") or "").strip()
    if not panel.startswith("alarm_control_panel."):
        # Raises ValueError, which upsert_instance turns into invalid_request
        # (same contract as the doorbell's unlock-target validation).
        raise ValueError("Choose an alarm panel.")
    return alarm_eng.AlarmInstance.from_dict(raw)


def compile_alarm_automation(hass, instance) -> dict[str, Any]:
    """State trigger on the panel -> one ``finest_app.alarm_triggered`` call.

    The engine (Alarmo) owns delays, bypass and the triggered state itself;
    this automation exists so the *reaction* gets what only a real automation
    gives — a trace, an enable switch, per-member mutes and the
    household-editable copy keyed on ``automation.<id>`` (the same argument as
    the doorbell, see the module docstring). Everything the reaction does —
    the snapshot, the critical push, its buttons — lives in ``alarm_runtime``
    and runs at trip time, so per-push decisions need no recompile.
    """
    return {
        "id": instance.automation_id,
        "alias": f"{instance.name} Triggered",
        "description": system_description(
            DEFINITION_ALARM, ALARM_VERSION, instance.slug
        ),
        # single: while the siren window is open a second sensor tripping is
        # the same break-in, not a second notification.
        "mode": "single",
        "max_exceeded": "silent",
        "triggers": [
            {
                "trigger": "state",
                "entity_id": instance.panel_entity_id,
                "to": "triggered",
                "id": "triggered",
            }
        ],
        "conditions": [],
        "actions": [
            {
                "action": f"{DOMAIN}.alarm_triggered",
                "data": {"slug": instance.slug},
            }
        ],
    }


async def _seed_alarm_notification(hass, instance, *, reset: bool = False) -> None:
    key = anotif.normalize_automation_key(instance.automation_id)
    existing = await anotif.get_config(hass, key)
    if not reset and existing is not None:
        # v1 seeded a fixed message and left the level at "active" while the
        # push itself is critical; upgrade in place when the copy is still
        # untouched, so the app shows what actually happens and the templated
        # sensor-naming fallback gets to speak.
        if existing.get("interruption_level") == "active" and existing.get(
            "message"
        ) in ("The alarm has been triggered!", "Alarm je aktiviran!"):
            existing = await anotif.upsert_config(
                hass,
                key,
                {**existing, "message": "", "interruption_level": "critical"},
            )
        await _upgrade_seeded_sounds(hass, key, existing, DEFINITION_ALARM)
        return
    await anotif.upsert_config(
        hass,
        key,
        {
            "enabled": True,
            "title": instance.name,
            # Empty on purpose: the compiled action's templated fallback names
            # the tripped sensors; a household that writes its own copy here
            # overrides that knowingly.
            "message": "",
            # Matches the push the action actually sends.
            "interruption_level": "critical",
            **seeded_sounds(DEFINITION_ALARM, existing),
            "scope": instance.notify_scope,
            "target_usernames": [],
        },
    )


ALARM_DEF = SystemAutomationDef(
    id=DEFINITION_ALARM,
    version=ALARM_VERSION,
    title="Alarm",
    description=(
        "Wakes the whole household with a critical alert the moment the "
        "alarm is triggered."
    ),
    icon="mdi:shield-home",
    supports_multiple=False,
    settings_schema=_ALARM_SCHEMA,
    parse_instance=parse_alarm_instance,
    compile_automation=compile_alarm_automation,
    required_domains=("alarm_control_panel",),
    category_name=CATEGORY_SECURITY,
    seed_notification=_seed_alarm_notification,
)


# --- The presence definitions -------------------------------------------------
#
# Four small definitions, one behaviour each, instead of one state-machine
# blob: the household switches each on or off by itself, and a fix to one
# ships without re-deciding the others. All four bodies are a single
# ``finest_app.alarm_presence_event`` call — the runtime in presence_engine
# owns the judgement (occupancy re-checks, skip-next, arm verdicts), which
# YAML cannot express. Auto-away, night and auto-disarm provision DISABLED:
# a fleet update must never start arming houses on its own — the enable
# sheet is the household's opt-in. Only the disarmed-while-away *warning*
# ships on.

#: Bump on any change to a compile_*_automation's output.
#: 2: reprovision so the notification configs get their seeded sounds.
#: 3: reprovision so they move to the short-list sounds (SOUNDS_SEED_VERSION 2).
PRESENCE_VERSION = 4


def _presence_event_action(definition_id: str, slug: str, kind: str) -> dict[str, Any]:
    return {
        "action": f"{DOMAIN}.alarm_presence_event",
        "data": {"definition_id": definition_id, "slug": slug, "kind": kind},
    }


async def _seed_presence_notification(hass, instance, *, reset: bool = False) -> None:
    key = anotif.normalize_automation_key(instance.automation_id)
    # Auto-away is the one that reports a house it could not arm; the others
    # keep the phone's default sound.
    definition_id = (
        presence.DEFINITION_AUTO_AWAY
        if isinstance(instance, presence.AutoAwayInstance)
        else ""
    )
    existing = await anotif.get_config(hass, key)
    if not reset and existing is not None:
        await _upgrade_seeded_sounds(hass, key, existing, definition_id)
        return
    await anotif.upsert_config(
        hass,
        key,
        {
            "enabled": True,
            "title": instance.name,
            # Empty on purpose: the runtime's per-event fallback speaks
            # (skipped vs couldn't-arm vs disarmed-while-away).
            "message": "",
            "interruption_level": "time-sensitive",
            **seeded_sounds(definition_id, existing),
            "scope": instance.notify_scope,
            "target_usernames": [],
        },
    )


_AUTO_AWAY_SCHEMA = (
    SettingField(
        key="grace_minutes",
        kind=FIELD_INT,
        label="Empty for",
        minimum=1,
        maximum=120,
        step=1,
        unit="min",
        audience=AUDIENCE_HOUSEHOLD,
        help=(
            "How long the house must be empty before arming Away. A member "
            "may hold it off once with Skip next auto-arm."
        ),
    ),
)


def parse_auto_away_instance(raw: dict[str, Any]) -> Any:
    return presence.AutoAwayInstance.from_dict(raw)


def compile_auto_away_automation(hass, instance) -> dict[str, Any]:
    return {
        "id": instance.automation_id,
        "alias": instance.name,
        "description": system_description(
            presence.DEFINITION_AUTO_AWAY, PRESENCE_VERSION, instance.slug
        ),
        "mode": "single",
        "max_exceeded": "silent",
        "triggers": [
            {
                "trigger": "state",
                "entity_id": presence.OCCUPANCY_ENTITY_ID,
                "from": "on",
                "to": "off",
                # The grace period lives in the trigger: a member returning
                # inside it means the trigger simply never fires.
                "for": {"minutes": instance.grace_minutes},
                "id": "empty",
            }
        ],
        "conditions": [],
        "actions": [
            _presence_event_action(
                presence.DEFINITION_AUTO_AWAY, instance.slug, "empty"
            )
        ],
    }


AUTO_AWAY_DEF = SystemAutomationDef(
    id=presence.DEFINITION_AUTO_AWAY,
    version=PRESENCE_VERSION,
    title="Auto-Arm When Empty",
    description=(
        "Arms Away once everyone has been gone for the grace period. If a "
        "sensor is open, it tells the household instead of bypassing it."
    ),
    icon="mdi:shield-lock",
    supports_multiple=False,
    settings_schema=_AUTO_AWAY_SCHEMA,
    parse_instance=parse_auto_away_instance,
    compile_automation=compile_auto_away_automation,
    required_domains=("alarm_control_panel",),
    category_name=CATEGORY_SECURITY,
    seed_notification=_seed_presence_notification,
)


_DISARMED_AWAY_SCHEMA = (
    SettingField(
        key="panel_entity_id",
        kind=FIELD_ENTITY,
        label="Alarm panel",
        required=True,
        domain="alarm_control_panel",
        audience=AUDIENCE_INSTALLER,
        help="Provisioned automatically against the built-in alarm.",
    ),
    SettingField(
        key="rearm_contact_entity_id",
        kind=FIELD_ENTITY,
        label="Re-arm door contact",
        required=False,
        domain="binary_sensor",
        audience=AUDIENCE_INSTALLER,
        help=(
            "The door whose closing re-arms Home after a disarmed-while-"
            "away warning. Leave empty to warn only."
        ),
    ),
    SettingField(
        key="rearm_enabled",
        kind=FIELD_BOOL,
        label="Re-arm Home when the door closes",
        audience=AUDIENCE_HOUSEHOLD,
        help="Only with a door contact configured above.",
    ),
)


def parse_disarmed_away_instance(raw: dict[str, Any]) -> Any:
    instance = presence.DisarmedAwayInstance.from_dict(raw)
    if instance is None:
        raise ValueError("Choose an alarm panel.")
    return instance


def compile_disarmed_away_automation(hass, instance) -> dict[str, Any]:
    return {
        "id": instance.automation_id,
        "alias": instance.name,
        "description": system_description(
            presence.DEFINITION_DISARMED_AWAY, PRESENCE_VERSION, instance.slug
        ),
        "mode": "single",
        "max_exceeded": "silent",
        "triggers": [
            {
                "trigger": "state",
                "entity_id": instance.panel_entity_id,
                "to": "disarmed",
                "id": "disarmed",
            }
        ],
        "conditions": [],
        "actions": [
            _presence_event_action(
                presence.DEFINITION_DISARMED_AWAY, instance.slug, "disarmed"
            )
        ],
    }


DISARMED_AWAY_DEF = SystemAutomationDef(
    id=presence.DEFINITION_DISARMED_AWAY,
    version=PRESENCE_VERSION,
    title="Disarmed While Away",
    description=(
        "Warns the household when the alarm is disarmed while nobody is "
        "home, and can re-arm Home once the door closes."
    ),
    icon="mdi:shield-alert",
    supports_multiple=False,
    settings_schema=_DISARMED_AWAY_SCHEMA,
    parse_instance=parse_disarmed_away_instance,
    compile_automation=compile_disarmed_away_automation,
    required_domains=("alarm_control_panel",),
    category_name=CATEGORY_SECURITY,
    seed_notification=_seed_presence_notification,
)


_NIGHT_SCHEMA = (
    SettingField(
        key="night_at",
        kind=FIELD_TIME,
        label="Arm Night at",
        audience=AUDIENCE_HOUSEHOLD,
    ),
    SettingField(
        key="morning_at",
        kind=FIELD_TIME,
        label="Morning at",
        audience=AUDIENCE_HOUSEHOLD,
    ),
    SettingField(
        key="days",
        kind=FIELD_WEEKDAYS,
        label="On days",
        audience=AUDIENCE_HOUSEHOLD,
    ),
    SettingField(
        key="morning_action",
        kind=FIELD_CHOICE,
        label="In the morning",
        choices=(("disarm", "Disarm"), ("armed_home", "Arm Home")),
        audience=AUDIENCE_HOUSEHOLD,
    ),
)


def parse_night_instance(raw: dict[str, Any]) -> Any:
    return presence.NightScheduleInstance.from_dict(raw)


def compile_night_automation(hass, instance) -> dict[str, Any]:
    return {
        "id": instance.automation_id,
        "alias": instance.name,
        "description": system_description(
            presence.DEFINITION_NIGHT, PRESENCE_VERSION, instance.slug
        ),
        "mode": "single",
        "max_exceeded": "silent",
        "triggers": [
            {
                "trigger": "time",
                "at": instance.night_at.strftime("%H:%M:%S"),
                "id": "night",
            },
            {
                "trigger": "time",
                "at": instance.morning_at.strftime("%H:%M:%S"),
                "id": "morning",
            },
        ],
        # Weekday filtering happens in the runtime, where the household's
        # day list is data rather than compiled YAML.
        "conditions": [],
        "actions": [
            {
                "choose": [
                    {
                        "conditions": [
                            {"condition": "trigger", "id": ["night"]}
                        ],
                        "sequence": [
                            _presence_event_action(
                                presence.DEFINITION_NIGHT,
                                instance.slug,
                                "night",
                            )
                        ],
                    },
                    {
                        "conditions": [
                            {"condition": "trigger", "id": ["morning"]}
                        ],
                        "sequence": [
                            _presence_event_action(
                                presence.DEFINITION_NIGHT,
                                instance.slug,
                                "morning",
                            )
                        ],
                    },
                ]
            }
        ],
    }


NIGHT_DEF = SystemAutomationDef(
    id=presence.DEFINITION_NIGHT,
    version=PRESENCE_VERSION,
    title="Night Schedule",
    description=(
        "Arms Night at bedtime on the days you choose, and disarms (or "
        "arms Home) in the morning."
    ),
    icon="mdi:shield-moon",
    supports_multiple=False,
    settings_schema=_NIGHT_SCHEMA,
    parse_instance=parse_night_instance,
    compile_automation=compile_night_automation,
    required_domains=("alarm_control_panel",),
    category_name=CATEGORY_SECURITY,
    seed_notification=_seed_presence_notification,
)


def parse_arrival_instance(raw: dict[str, Any]) -> Any:
    return presence.ArrivalInstance.from_dict(raw)


def compile_arrival_automation(hass, instance) -> dict[str, Any]:
    return {
        "id": instance.automation_id,
        "alias": instance.name,
        "description": system_description(
            presence.DEFINITION_ARRIVAL, PRESENCE_VERSION, instance.slug
        ),
        "mode": "single",
        "max_exceeded": "silent",
        "triggers": [
            {
                "trigger": "state",
                "entity_id": presence.OCCUPANCY_ENTITY_ID,
                "from": "off",
                "to": "on",
                "id": "arrived",
            }
        ],
        "conditions": [],
        "actions": [
            _presence_event_action(
                presence.DEFINITION_ARRIVAL, instance.slug, "arrived"
            )
        ],
    }


ARRIVAL_DEF = SystemAutomationDef(
    id=presence.DEFINITION_ARRIVAL,
    version=PRESENCE_VERSION,
    title="Auto-Disarm On Arrival",
    description=(
        "Disarms the moment a resident arrives home. It is off by default "
        "because anyone carrying a resident's phone walks into a disarmed "
        "house. Turning it on trades the wall-panel model for convenience."
    ),
    icon="mdi:shield-off",
    supports_multiple=False,
    settings_schema=(),
    parse_instance=parse_arrival_instance,
    compile_automation=compile_arrival_automation,
    required_domains=("alarm_control_panel",),
    category_name=CATEGORY_SECURITY,
    seed_notification=_seed_presence_notification,
)


# --- The main door blink definition ------------------------------------------
#
# Pure YAML, on purpose. Everything the doorbell and alarm push into a runtime
# -- timeouts, pictures, judgement -- is absent here: snapshot, toggle, wait,
# restore. The one judgement ("is anybody home") is a state condition on the
# occupancy sensor presence_engine already maintains.

#: Raise on any change to :func:`compile_main_door_blink_automation`'s output.
MAIN_DOOR_BLINK_VERSION = 3

#: The run variable holding each light's state from before the blink.
_BLINK_BEFORE_VAR = "finest_blink_before"
_LIGHT_ENTITY_ID_RE = re.compile(r"^light\.[a-z0-9_]+$")

_MAIN_DOOR_BLINK_SCHEMA: tuple[SettingField, ...] = (
    SettingField(
        key="name",
        kind=FIELD_TEXT,
        label="Name",
        required=True,
        help="Shown in Home Assistant's automation list and the app's Security section.",
    ),
    SettingField(
        key="door_entity_id",
        kind=FIELD_ENTITY,
        label="Door contact",
        required=True,
        domain="binary_sensor",
        audience=AUDIENCE_INSTALLER,
        help="The contact on the door that should be noticed. Blinks on opening only.",
    ),
    SettingField(
        key="light_entity_ids",
        kind=FIELD_ENTITIES,
        label="Lights to blink",
        required=True,
        domain="light",
        audience=AUDIENCE_INSTALLER,
        help=(
            "Each is put back exactly as it was: on stays on, off stays off, "
            "and a dimmed lamp keeps its level. Pick the rooms people are "
            "usually in, not the hall by the door."
        ),
    ),
    SettingField(
        key="blinks",
        kind=FIELD_INT,
        label="Blinks",
        minimum=mdb.MIN_BLINKS,
        maximum=mdb.MAX_BLINKS,
        step=1,
        audience=AUDIENCE_HOUSEHOLD,
        help="How many times the lights flash before settling back.",
    ),
)


def parse_main_door_blink_instance(raw: dict[str, Any]) -> Any:
    """Parse, naming the first thing wrong rather than returning None.

    Raises ValueError, which upsert_instance turns into invalid_request (the
    alarm's contract). The dataclass itself stays lenient so a stored row is
    dropped with a warning on load rather than failing the whole store.
    """
    raw = dict(raw or {})
    door = str(raw.get("door_entity_id") or "").strip().lower()
    if not door.startswith("binary_sensor."):
        raise ValueError("Choose a door contact sensor.")
    chosen = raw.get("light_entity_ids")
    chosen = (
        [str(e or "").strip().lower() for e in chosen]
        if isinstance(chosen, (list, tuple))
        else []
    )
    # The whole id, not its prefix: each one is written into a template.
    wrong = [e for e in chosen if e and not _LIGHT_ENTITY_ID_RE.match(e)]
    if wrong:
        raise ValueError(f"Only lights can blink: {', '.join(wrong)}")
    if not [e for e in chosen if e]:
        raise ValueError("At least one light is required.")
    return mdb.MainDoorBlinkInstance.from_dict(raw)


def compile_main_door_blink_automation(hass, instance) -> dict[str, Any]:
    """Remember, blink N times, restore. Nothing in it needs a runtime.

    ``light.toggle`` rather than on/off, so a lamp that was on still blinks
    (off-on) instead of being told to turn on twice. What makes toggling safe
    is the restore: each light goes back on (at its brightness) or off, as it
    was when the door opened.

    The "before" lives in a variable of this run, and the restore names only
    the chosen lights. It used to be a scene, ``scene.create`` then
    ``scene.turn_on``: any signed-in member may call ``scene.create`` (Home
    Assistant checks nothing for it, SEC-20), it replaces a scene of the same
    id, and this automation then applied the replacement with no user, so
    whoever swapped the scene during the blink set any state on any device,
    an unlocked door included (SEC-58).
    """
    lights = [e for e in instance.light_entity_ids if _LIGHT_ENTITY_ID_RE.match(str(e))]
    before = {
        light: {
            "state": "{{ states('%s') }}" % light,
            "brightness": "{{ state_attr('%s', 'brightness') }}" % light,
        }
        for light in lights
    }

    def _was(light: str, test: str) -> list[dict[str, Any]]:
        return [
            {
                "condition": "template",
                "value_template": "{{ %s['%s'].%s }}" % (_BLINK_BEFORE_VAR, light, test),
            }
        ]

    restore = [
        {
            "choose": [
                {
                    "conditions": _was(light, "state == 'on' and %s['%s'].brightness is number"
                                       % (_BLINK_BEFORE_VAR, light)),
                    "sequence": [
                        {
                            "action": "light.turn_on",
                            "target": {"entity_id": light},
                            "data": {
                                "brightness": "{{ %s['%s'].brightness | int }}"
                                % (_BLINK_BEFORE_VAR, light)
                            },
                        }
                    ],
                },
                {
                    "conditions": _was(light, "state == 'on'"),
                    "sequence": [
                        {"action": "light.turn_on", "target": {"entity_id": light}}
                    ],
                },
                {
                    "conditions": _was(light, "state == 'off'"),
                    "sequence": [
                        {"action": "light.turn_off", "target": {"entity_id": light}}
                    ],
                },
            ],
            # A light that was unavailable matches nothing and is left alone;
            # one that fails must not strand the others inverted.
            "continue_on_error": True,
        }
        for light in lights
    ]
    toggle = {"action": "light.toggle", "target": {"entity_id": lights}}
    half_blink = {"delay": {"milliseconds": mdb.HALF_BLINK_MS}}
    return {
        "id": instance.automation_id,
        "alias": instance.name,
        "description": system_description(
            mdb.DEFINITION_MAIN_DOOR_BLINK, MAIN_DOOR_BLINK_VERSION, instance.slug
        ),
        # single: a door opened twice inside a blink is the same arrival, and
        # restart would abandon the restore step with the lights inverted.
        "mode": "single",
        "max_exceeded": "silent",
        "triggers": [
            {
                "trigger": "state",
                "entity_id": instance.door_entity_id,
                # from off, not merely to on: a contact coming back from
                # unavailable is a radio, not a door.
                "from": "off",
                "to": "on",
                "id": "opened",
            }
        ],
        "conditions": [
            {
                # Unavailable until a resident has ever reported, which fails
                # this condition -- the safe answer for a fresh home.
                "condition": "state",
                "entity_id": presence.OCCUPANCY_ENTITY_ID,
                "state": "on",
            }
        ],
        "actions": [
            {
                "alias": "Remember how the lights were",
                "variables": {_BLINK_BEFORE_VAR: before},
            },
            {
                "alias": "Blink",
                "repeat": {
                    "count": instance.blinks,
                    "sequence": [toggle, half_blink, toggle, half_blink],
                },
            },
            {
                "alias": "Put the lights back",
                "parallel": restore,
            },
        ],
    }


MAIN_DOOR_BLINK_DEF = SystemAutomationDef(
    id=mdb.DEFINITION_MAIN_DOOR_BLINK,
    version=MAIN_DOOR_BLINK_VERSION,
    title="Main Door Blink",
    description=(
        "Blinks the lights you choose when the main door opens while somebody "
        "is home, then puts them back as they were. Silent when the house is "
        "empty."
    ),
    icon="mdi:lightbulb-alert",
    supports_multiple=True,
    settings_schema=_MAIN_DOOR_BLINK_SCHEMA,
    parse_instance=parse_main_door_blink_instance,
    compile_automation=compile_main_door_blink_automation,
    required_domains=("binary_sensor", "light"),
    category_name=CATEGORY_SECURITY,
    # No notification: the blink is the message.
    seed_notification=None,
)


DEFINITIONS: dict[str, SystemAutomationDef] = {
    APPLIANCE_CYCLE_DEF.id: APPLIANCE_CYCLE_DEF,
    DOORBELL_DEF.id: DOORBELL_DEF,
    ALARM_DEF.id: ALARM_DEF,
    AUTO_AWAY_DEF.id: AUTO_AWAY_DEF,
    DISARMED_AWAY_DEF.id: DISARMED_AWAY_DEF,
    NIGHT_DEF.id: NIGHT_DEF,
    ARRIVAL_DEF.id: ARRIVAL_DEF,
    MAIN_DOOR_BLINK_DEF.id: MAIN_DOOR_BLINK_DEF,
}


def definition(definition_id: str) -> SystemAutomationDef | None:
    return DEFINITIONS.get(str(definition_id or "").strip())


# --- Storage -----------------------------------------------------------------


def _store(hass) -> Store:
    root = hass.data.setdefault(DOMAIN, {})
    store = root.get(_STORE_KEY)
    if store is None:
        store = Store(hass, STORAGE_VERSION, STORAGE_KEY_SYSTEM_AUTOMATIONS)
        root[_STORE_KEY] = store
    return store


def _rows(hass) -> dict[str, dict[str, dict[str, Any]]]:
    """``{definition_id: {slug: row}}`` held in memory."""
    return hass.data.setdefault(DOMAIN, {}).setdefault(_MEM_KEY, {})


def _normalize_row(definition_id: str, raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    definition_ = definition(definition_id)
    if definition_ is None:
        return None
    instance = definition_.parse_instance(raw.get("instance") or {})
    if instance is None:
        return None
    try:
        provisioned_version = int(raw.get("provisioned_version") or 0)
    except (TypeError, ValueError):
        provisioned_version = 0
    return {
        "enabled": bool(raw.get("enabled", True)),
        "provisioned_version": provisioned_version,
        # False for a row whose automation never got its entity id pinned and
        # its category assigned -- repaired on the next start.
        "bound": bool(raw.get("bound")),
        "instance": instance,
    }


async def async_load(hass) -> dict[str, dict[str, dict[str, Any]]]:
    raw = await _store(hass).async_load() or {}
    stored = raw.get("instances") if isinstance(raw, dict) else None
    rows = _rows(hass)
    rows.clear()
    if isinstance(stored, dict):
        for definition_id, by_slug in stored.items():
            if not isinstance(by_slug, dict):
                continue
            for slug, row in by_slug.items():
                normalized = _normalize_row(definition_id, row)
                if normalized is None:
                    _LOGGER.warning(
                        "Finest: removed a damaged Finest automation (%s/%s) "
                        "that could not be read",
                        definition_id,
                        slug,
                    )
                    continue
                rows.setdefault(definition_id, {})[
                    normalized["instance"].slug
                ] = normalized
    _refresh_instance_cache(hass)
    return rows


async def _persist(hass) -> None:
    payload = {
        definition_id: {
            slug: {
                "enabled": row["enabled"],
                "provisioned_version": row["provisioned_version"],
                "bound": row.get("bound", False),
                "instance": row["instance"].as_dict(),
            }
            for slug, row in by_slug.items()
        }
        for definition_id, by_slug in _rows(hass).items()
    }
    await _store(hass).async_save({"instances": payload})


# --- Runtime instance cache (read by the binary_sensor platform) -------------


def _refresh_instance_cache(hass) -> None:
    """Publish the appliance instances the sensor platform should have live.

    Kept as a plain ``hass.data`` map so :mod:`.binary_sensor` does not import
    this module — the platform only needs the appliance half of the feature.
    """
    cache: dict[str, ac.ApplianceInstance] = {}
    for slug, row in _rows(hass).get(DEFINITION_APPLIANCE_CYCLE, {}).items():
        instance = row["instance"]
        if instance.power_entity_id:
            cache[slug] = instance
    hass.data.setdefault(DOMAIN, {})[_INSTANCE_CACHE_KEY] = cache
    async_dispatcher_send(hass, ac.SIGNAL_APPLIANCE_INSTANCES_UPDATED)

    doorbells: dict[str, db.DoorbellInstance] = {}
    for slug, row in _rows(hass).get(DEFINITION_DOORBELL, {}).items():
        instance = row["instance"]
        # An unlock target is the one field a doorbell cannot work without, and
        # the schema makes it required -- so its absence means a half-written
        # row rather than a deliberate configuration, and it gets no entities.
        if instance.unlock_entity_id:
            doorbells[slug] = instance
    hass.data.setdefault(DOMAIN, {})[_DOORBELL_CACHE_KEY] = doorbells
    async_dispatcher_send(hass, db.SIGNAL_DOORBELL_INSTANCES_UPDATED)


def appliance_instances(hass) -> dict[str, ac.ApplianceInstance]:
    return dict(hass.data.setdefault(DOMAIN, {}).get(_INSTANCE_CACHE_KEY) or {})


def doorbell_instances(hass) -> dict[str, db.DoorbellInstance]:
    return dict(hass.data.setdefault(DOMAIN, {}).get(_DOORBELL_CACHE_KEY) or {})


def doorbell_instance(hass, slug: str) -> db.DoorbellInstance | None:
    """The configured doorbell called ``slug``, or ``None``.

    The one lookup, so the ring service, the WebSocket commands and both entity
    platforms cannot disagree about which doorbells exist.
    """
    return doorbell_instances(hass).get(ac.normalize_slug(slug))


# --- Provisioning ------------------------------------------------------------


async def _bind_and_categorise(
    hass, instance, category_name: str, icon: str | None = None
) -> bool:
    """Pin the automation's entity id and file it under the app's category.

    Both halves have to happen for the automation to reach the household:
    without the category the app's Appliances section never lists it, and
    without the pinned entity id the ``automation_entity_id`` baked into every
    notify call names an entity that does not exist, so per-account mutes can
    never match.

    Returns whether it succeeded, which the caller persists -- a provisioning
    that lost the race with ``automation.reload`` must be retried on the next
    start rather than left silently half-done.
    """
    try:
        entity_id = await ohp.async_bind_automation_entity(
            hass, instance.automation_id, instance.automation_entity_id
        )
        if not entity_id:
            return False
        category_id = await ohp.ensure_category_id(
            hass, scope="automation", category_name=category_name
        )
        await ohp.update_entity_categories(
            hass,
            entity_id=entity_id,
            categories={"automation": category_id},
        )
    except KeyError:
        _LOGGER.debug(
            "Finest: %s is not in the entity registry yet", instance.automation_id
        )
        return False
    except Exception:  # noqa: BLE001 - never fail a save over a category
        _LOGGER.exception(
            "Finest: could not show automation %s in the Finest app",
            instance.automation_id,
        )
        return False
    if icon:
        # The definition's own icon, as the app and the panel show it. Apart
        # from the binding: an icon that fails must not mark the automation
        # unplaced and send it round the repair sweep on every start.
        try:
            ohp.set_entity_icon_if_unset(hass, entity_id=entity_id, icon=icon)
        except Exception:  # noqa: BLE001 - an icon is cosmetic
            _LOGGER.debug("Finest: could not set the icon of %s", entity_id)
    return True


#: Every Finest automation's first step. Versions were raised with it
#: (appliance 8, doorbell 4, alarm 6, presence 4, main door blink 2) so the
#: startup repair rewrites automations written before.
MANUAL_TRIGGER_GUARD_ALIAS = "Only when one of its own triggers fired"


def guard_manual_trigger(config: dict[str, Any]) -> dict[str, Any]:
    """Make the actions run only when one of the automation's triggers fired.

    ``automation.trigger`` is an entity service, so any member who may control
    the automation entity (every "Everything" member) can run it, conditions
    skipped, even while it is switched off, and Home Assistant then runs the
    actions with no user: Finest's admin-only services took that as the
    automation itself (PIN-less disarm on arrival, false alarm pushes, rings;
    FIX-REVIEW-3, LEADS-INTEGRATION-2). A manual trigger carries no trigger
    id, so a ``condition: trigger`` step stops it.
    """
    ids = sorted(
        {
            str(t.get("id"))
            for t in config.get("triggers") or []
            if isinstance(t, dict) and t.get("id")
        }
    )
    actions = list(config.get("actions") or [])
    if not ids or not actions:
        return config
    if actions and isinstance(actions[0], dict) and actions[0].get("alias") == MANUAL_TRIGGER_GUARD_ALIAS:
        return config
    config["actions"] = [
        {"alias": MANUAL_TRIGGER_GUARD_ALIAS, "condition": "trigger", "id": ids},
        *actions,
    ]
    return config


async def _write_automation(hass, definition_: SystemAutomationDef, row: dict) -> None:
    instance = row["instance"]
    config = guard_manual_trigger(definition_.compile_automation(hass, instance))
    # A disabled instance keeps its automation on disk but must not come back
    # to life across a restart.
    config["initial_state"] = bool(row["enabled"])
    await ohp.upsert_automation_config(hass, instance.automation_id, config)
    if definition_.seed_notification is not None:
        await definition_.seed_notification(hass, instance)
    row["bound"] = await _bind_and_categorise(
        hass, instance, definition_.category_name, definition_.icon
    )
    row["provisioned_version"] = definition_.version


async def _apply_enabled_state(hass, row: dict) -> None:
    instance = row["instance"]
    service = "turn_on" if row["enabled"] else "turn_off"
    try:
        await hass.services.async_call(
            "automation",
            service,
            {"entity_id": instance.automation_entity_id},
            blocking=False,
        )
    except Exception:  # noqa: BLE001 - best effort; the YAML is the source of truth
        _LOGGER.debug(
            "Finest: could not %s %s yet", service, instance.automation_entity_id
        )


async def upsert_instance(
    hass,
    definition_id: str,
    raw_instance: dict[str, Any],
    *,
    enabled: bool | None = None,
    base: dict[str, Any] | None = None,
    create: bool = False,
) -> dict[str, Any]:
    """Create or update one instance and (re)write its automation.

    With ``base``, the instance the caller's editor was opened on, only what they
    changed is written: the household changes some of the same fields in the app
    (a doorbell's opening hours), and an editor left open put the old ones back
    (GAPS-3). With ``create`` a name already in use is refused; it replaced the
    automation that had it (GAPS-7).
    """
    definition_ = definition(definition_id)
    if definition_ is None:
        raise ValueError(f"Unknown Finest automation: {definition_id}.")

    instance = definition_.parse_instance(raw_instance or {})
    if instance is None:
        raise ValueError("Some settings are missing.")
    stored = _rows(hass).get(definition_.id, {}).get(instance.slug)
    if create and stored is not None and definition_.supports_multiple:
        raise ValueError(
            f"There is already one called {stored['instance'].name}. Choose another name."
        )
    if base is not None and stored is not None:
        instance = definition_.parse_instance(
            merge_changes(base, raw_instance, stored["instance"].as_dict())
        )
        if instance is None:
            raise ValueError("Some settings are missing.")
    if definition_.id == DEFINITION_APPLIANCE_CYCLE and not instance.power_entity_id:
        raise ValueError("A power sensor is required.")

    by_slug = _rows(hass).setdefault(definition_.id, {})
    if not definition_.supports_multiple and instance.slug not in by_slug and by_slug:
        raise ValueError("This automation can only be added once.")

    existing = by_slug.get(instance.slug)
    row = {
        "enabled": (
            bool(enabled)
            if enabled is not None
            else (existing["enabled"] if existing else True)
        ),
        "provisioned_version": 0,
        "bound": False,
        "instance": instance,
    }
    by_slug[instance.slug] = row

    await _write_automation(hass, definition_, row)
    await _persist(hass)
    _refresh_instance_cache(hass)
    await _apply_enabled_state(hass, row)
    return as_wire_row(definition_, row)


async def set_instance_enabled(
    hass, definition_id: str, slug: str, enabled: bool
) -> dict[str, Any]:
    """Turn one instance on or off, keeping its configuration and history.

    Disabling deliberately does not delete anything: re-enabling is instant, the
    running sensor keeps recording, and entity ids stay stable so a household's
    dashboards and recorder history survive being switched off for a season.
    """
    definition_ = definition(definition_id)
    if definition_ is None:
        raise ValueError(f"Unknown Finest automation: {definition_id}.")
    row = _rows(hass).get(definition_.id, {}).get(ac.normalize_slug(slug))
    if row is None:
        raise KeyError(slug)

    row["enabled"] = bool(enabled)
    await _write_automation(hass, definition_, row)
    await _persist(hass)
    await _apply_enabled_state(hass, row)
    return as_wire_row(definition_, row)


async def delete_instance(hass, definition_id: str, slug: str) -> None:
    """Remove an instance, its automation, and its sensor."""
    definition_ = definition(definition_id)
    if definition_ is None:
        raise ValueError(f"Unknown Finest automation: {definition_id}.")
    normalized = ac.normalize_slug(slug)
    by_slug = _rows(hass).get(definition_.id, {})
    row = by_slug.get(normalized)
    if row is None:
        raise KeyError(slug)

    try:
        await ohp.delete_automation_config(hass, row["instance"].automation_id)
    except KeyError:
        _LOGGER.debug("Finest: system automation %s had no config to delete", normalized)

    del by_slug[normalized]
    await _persist(hass)
    _refresh_instance_cache(hass)


async def reset_notification_text(hass, definition_id: str, slug: str) -> dict[str, Any]:
    """Put an instance's notification copy back to its configured default.

    Each definition reseeds through its own ``seed_notification``: a doorbell
    has no appliance type, so the appliance seeder cannot reset it.
    """
    definition_ = definition(definition_id)
    if definition_ is None:
        raise ValueError(f"Unknown Finest automation: {definition_id}.")
    if definition_.seed_notification is None:
        raise ValueError("This automation has no notification text to reset.")
    row = _rows(hass).get(definition_.id, {}).get(ac.normalize_slug(slug))
    if row is None:
        raise KeyError(slug)
    await definition_.seed_notification(hass, row["instance"], reset=True)
    return as_wire_row(definition_, row)


def household_field_keys(definition_: SystemAutomationDef) -> tuple[str, ...]:
    """Dotted keys a household is allowed to change."""
    return tuple(
        field.key
        for field in definition_.settings_schema
        if field.audience == AUDIENCE_HOUSEHOLD
    )


def _value_at(instance: dict[str, Any], key: str) -> Any:
    node: Any = instance
    for segment in key.split("."):
        if not isinstance(node, dict):
            return None
        node = node.get(segment)
    return node


def _set_value_at(instance: dict[str, Any], key: str, value: Any) -> None:
    segments = key.split(".")
    node = instance
    for segment in segments[:-1]:
        child = node.get(segment)
        if not isinstance(child, dict):
            child = {}
            node[segment] = child
        node = child
    node[segments[-1]] = value


def household_settings_for(
    definition_: SystemAutomationDef, instance: Any
) -> dict[str, Any]:
    """Current values of the household-owned fields, flat by dotted key."""
    raw = instance.as_dict()
    return {key: _value_at(raw, key) for key in household_field_keys(definition_)}


async def update_household_settings(
    hass, definition_id: str, slug: str, values: dict[str, Any]
) -> dict[str, Any]:
    """Apply only the fields a household owns.

    The filtering is here rather than in the app because it is the boundary, not
    a rendering detail: an app that asked to change the unlock target must be
    told no by the integration, not merely decline to draw the field.
    """
    definition_ = definition(definition_id)
    if definition_ is None:
        raise ValueError(f"Unknown Finest automation: {definition_id}.")
    row = _rows(hass).get(definition_.id, {}).get(ac.normalize_slug(slug))
    if row is None:
        raise KeyError(slug)

    allowed = set(household_field_keys(definition_))
    rejected = sorted(set(values or {}) - allowed)
    if rejected:
        raise ValueError(
            "These settings cannot be changed here: "
            + ", ".join(rejected)
        )

    raw = row["instance"].as_dict()
    for key, value in (values or {}).items():
        _set_value_at(raw, key, value)
    return await upsert_instance(hass, definition_.id, raw)


async def async_repair_provisioning(hass) -> list[str]:
    """Fix up instances that are not in the state their definition says.

    Two things bring a row here, and both are silent failures rather than
    errors, which is exactly why they need a scheduled sweep:

    * **Version drift** — the definition has been raised since this home last
      wrote its automation. This is the whole point of the household not owning
      the body: a fix reaches every home by upgrading the integration.
    * **An unbound automation** — provisioning lost the race with
      ``automation.reload``, so the entity id was never pinned and the category
      never assigned. The automation runs perfectly and is invisible in the app,
      which is a miserable thing to diagnose from a bug report.
    """
    rewritten: list[str] = []
    for definition_id, by_slug in _rows(hass).items():
        definition_ = definition(definition_id)
        if definition_ is None:
            continue
        for slug, row in by_slug.items():
            outdated = row["provisioned_version"] != definition_.version
            if not outdated and row.get("bound"):
                # Placed before automations got their icon in Home Assistant.
                try:
                    ohp.set_entity_icon_if_unset(
                        hass,
                        entity_id=row["instance"].automation_entity_id,
                        icon=definition_.icon,
                    )
                except Exception:  # noqa: BLE001 - an icon is cosmetic
                    _LOGGER.debug(
                        "Finest: could not set the icon of %s/%s",
                        definition_id,
                        slug,
                    )
                continue
            try:
                if outdated:
                    await _write_automation(hass, definition_, row)
                else:
                    # The body is current; only the registry work is missing.
                    row["bound"] = await _bind_and_categorise(
                        hass,
                        row["instance"],
                        definition_.category_name,
                        definition_.icon,
                    )
                    if not row["bound"]:
                        continue
            except Exception:
                _LOGGER.exception(
                    "Finest: could not update the Finest automation %s/%s",
                    definition_id,
                    slug,
                )
                continue
            rewritten.append(f"{definition_id}/{slug}")
            await _apply_enabled_state(hass, row)
    if rewritten:
        await _persist(hass)
    return rewritten


def async_watch_enabled_state(hass) -> Callable[[], None]:
    """Put a Finest automation back when a non-admin switches it on or off.

    ``automation.turn_off`` is an entity service: a member who controls the
    entity silenced the alarm-triggered, auto-arm or doorbell automation until
    the next restart while the panel still showed it on (``as_wire_row`` reads
    the row). Finest's own switching and Home Assistant administrators' are
    left as they are; a member's is undone.
    """
    from homeassistant.const import EVENT_STATE_CHANGED  # noqa: PLC0415
    from homeassistant.core import callback  # noqa: PLC0415

    def _row_for(entity_id: str) -> dict | None:
        for by_slug in _rows(hass).values():
            for row in by_slug.values():
                if row["instance"].automation_entity_id == entity_id:
                    return row
        return None

    async def _maybe_revert(row: dict, user_id: str) -> None:
        try:
            user = await hass.auth.async_get_user(user_id)
        except Exception:  # noqa: BLE001
            user = None
        if user is not None and bool(getattr(user, "is_admin", False)):
            return
        _LOGGER.warning(
            "Finest: %s was switched %s outside Finest by a member; put back",
            row["instance"].automation_entity_id,
            "off" if row["enabled"] else "on",
        )
        await _apply_enabled_state(hass, row)

    @callback
    def _on_state_changed(event) -> None:
        entity_id = str(event.data.get("entity_id") or "")
        if not entity_id.startswith("automation."):
            return
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if new_state is None or old_state is None:
            return
        if new_state.state not in ("on", "off") or new_state.state == old_state.state:
            return
        user_id = getattr(getattr(new_state, "context", None), "user_id", None)
        if not user_id:
            return
        row = _row_for(entity_id)
        if row is None or (new_state.state == "on") == bool(row["enabled"]):
            return
        hass.async_create_task(_maybe_revert(row, user_id))

    return hass.bus.async_listen(EVENT_STATE_CHANGED, _on_state_changed)


# --- Wire shapes -------------------------------------------------------------


def as_wire_row(definition_: SystemAutomationDef, row: dict) -> dict[str, Any]:
    instance = row["instance"]
    return {
        "definition_id": definition_.id,
        "slug": instance.slug,
        "enabled": row["enabled"],
        "provisioned_version": row["provisioned_version"],
        "definition_version": definition_.version,
        "automation_entity_id": instance.automation_entity_id,
        **(
            definition_.extra_wire_fields(instance)
            if definition_.extra_wire_fields is not None
            else {}
        ),
        "instance": instance.as_dict(),
    }


def list_wire_rows(hass) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for definition_id, by_slug in _rows(hass).items():
        definition_ = definition(definition_id)
        if definition_ is None:
            continue
        for row in by_slug.values():
            rows.append(as_wire_row(definition_, row))
    rows.sort(key=lambda row: (row["definition_id"], row["slug"]))
    return rows


def list_definitions() -> list[dict[str, Any]]:
    return [copy.deepcopy(d.as_dict()) for d in DEFINITIONS.values()]
