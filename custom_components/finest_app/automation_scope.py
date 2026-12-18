"""What an automation saved from the app may be (SEC-59).

``upsert_automation_config`` checked that the caller was an owner or co-owner
and that Home Assistant's schema accepted the config. An automation runs with
no user, so Home Assistant's permission and administrator checks never apply to
its actions: an owner or co-owner who is not a Home Assistant administrator
could save one that called ``hassio.*``, ``homeassistant.restart``, a
``shell_command`` or ``finest_app.alarm_presence_event`` (a disarm with no
PIN, which SEC-24 keeps to administrators), and could replace or delete
Finest's own ``finest_system_*`` automations, dropping their trigger guard
(SEC-32).

Two rules, both pure so they are tested without Home Assistant:

* ``finest_system_*`` ids belong to Finest. Nobody saves or deletes one
  through the automation commands; they have their own (``ws_system_automations``).
* A caller who is not a Home Assistant administrator saves only actions on
  named devices: a service of the device's own domain on explicit entity ids
  (``light.turn_on`` on ``light.kitchen``), from a fixed list of device
  domains, or ``finest_app.notify``. That is every shape the app's wizard
  writes (``automation_wizard_compiler.dart``: ``<entity domain>.<service>``
  with ``target.entity_id``, ``scene.turn_on``, ``finest_app.notify``).

A Home Assistant administrator is not limited: they can edit
``automations.yaml`` anyway.
"""

from __future__ import annotations

from typing import Any

#: Config ids Finest's own system automations use (``system_automations.py``).
SYSTEM_AUTOMATION_ID_PREFIX = "finest_system_"

#: Services with no device target that a non-administrator's automation may call.
UNTARGETED_SERVICES = frozenset({"finest_app.notify"})

#: Any-domain services that still act only on the entities named.
GENERIC_ENTITY_SERVICES = frozenset(
    {"homeassistant.turn_on", "homeassistant.turn_off", "homeassistant.toggle"}
)

#: Domains whose services act on their own entities and nothing else. Not
#: here on purpose: ``automation`` and ``script`` (they run other things, and
#: switching off a Finest automation with no user is not reverted, SEC-32),
#: ``notify`` and ``tts`` (``finest_app.notify`` is the household's), and every
#: domain that is not a device (``hassio``, ``homeassistant``, ``shell_command``,
#: ``rest_command``, ``python_script``, ``persistent_notification``, ``finest_app``).
DEVICE_DOMAINS = frozenset(
    {
        "alarm_control_panel",
        "button",
        "climate",
        "cover",
        "fan",
        "humidifier",
        "input_boolean",
        "input_button",
        "input_datetime",
        "input_number",
        "input_select",
        "input_text",
        "lawn_mower",
        "light",
        "lock",
        "media_player",
        "number",
        "remote",
        "scene",
        "select",
        "siren",
        "switch",
        "text",
        "vacuum",
        "valve",
        "water_heater",
    }
)

#: What the app's wizard writes at the top of an automation, plus the keys Home
#: Assistant adds or still accepts for the same things.
CONFIG_KEYS = frozenset(
    {
        "id",
        "alias",
        "description",
        "mode",
        "max",
        "max_exceeded",
        "initial_state",
        "trigger",
        "triggers",
        "condition",
        "conditions",
        "action",
        "actions",
    }
)

#: Keys of an action step that hold conditions or triggers, never actions.
_NOT_ACTIONS = frozenset(
    {"condition", "conditions", "if", "while", "until", "wait_for_trigger", "trigger", "triggers"}
)


def is_system_automation_id(automation_id: Any) -> bool:
    """Whether a config id is one of Finest's own system automations."""
    return str(automation_id or "").strip().lower().startswith(SYSTEM_AUTOMATION_ID_PREFIX)


def _has_template(value: Any) -> bool:
    return isinstance(value, str) and ("{{" in value or "{%" in value)


def _entity_ids(step: dict[str, Any]) -> tuple[list[str], str]:
    """The entity ids a service step names, or why they cannot be read."""
    found: list[Any] = []
    for holder in (step.get("target"), step.get("data"), step):
        if not isinstance(holder, dict):
            continue
        if holder is not step and any(
            key in holder for key in ("device_id", "area_id", "floor_id", "label_id")
        ):
            return [], "names an area or device instead of the devices themselves"
        raw = holder.get("entity_id")
        if raw is None:
            continue
        found.extend(raw if isinstance(raw, (list, tuple)) else [raw])
    ids: list[str] = []
    for raw in found:
        if not isinstance(raw, str) or _has_template(raw):
            return [], "uses a template for the device it acts on"
        for part in raw.split(","):
            part = part.strip().lower()
            if part:
                ids.append(part)
    return ids, ""


def _service_refusal(step: dict[str, Any], service: Any) -> str:
    if not isinstance(service, str) or _has_template(service):
        return "uses a template for the action it calls"
    name = service.strip().lower()
    if name in UNTARGETED_SERVICES:
        return ""
    domain, _, action = name.partition(".")
    if not domain or not action:
        return f"calls '{service}', which is not an action"
    if name not in GENERIC_ENTITY_SERVICES and domain not in DEVICE_DOMAINS:
        return f"calls {name}, which only a Home Assistant administrator can use in an automation"
    ids, problem = _entity_ids(step)
    if problem:
        return f"calls {name} and {problem}"
    if not ids:
        return f"calls {name} without naming a device"
    for entity_id in ids:
        entity_domain = entity_id.partition(".")[0]
        if entity_domain not in DEVICE_DOMAINS:
            return f"acts on {entity_id}, which only a Home Assistant administrator can automate"
        if name not in GENERIC_ENTITY_SERVICES and entity_domain != domain:
            return f"calls {name} on {entity_id}, which is a different kind of device"
    return ""


def _walk(node: Any) -> str:
    if isinstance(node, list):
        for item in node:
            reason = _walk(item)
            if reason:
                return reason
        return ""
    if not isinstance(node, dict):
        return ""
    if "service_template" in node:
        return "uses a template for the action it calls"
    if "event" in node and "trigger" not in node and "platform" not in node:
        return "fires an event"
    for key in ("action", "service"):
        value = node.get(key)
        if value is not None and not isinstance(value, (list, dict)):
            reason = _service_refusal(node, value)
            if reason:
                return reason
    for key, value in node.items():
        if key in _NOT_ACTIONS:
            continue
        if key in ("action", "service") and not isinstance(value, (list, dict)):
            continue
        if key in ("target", "data", "data_template", "variables"):
            if key == "data_template":
                return "uses a template for what the action does"
            continue
        reason = _walk(value)
        if reason:
            return reason
    return ""


def non_admin_refusal(config: Any) -> str:
    """Why a caller who is not a Home Assistant administrator may not save
    this automation, or ``""``. The text finishes "This automation ...".
    """
    if not isinstance(config, dict):
        return "is not an automation"
    if "use_blueprint" in config:
        # A blueprint runs whatever it is given as an input, and its own steps,
        # none of which are here to be checked (INTF-5).
        return "uses a blueprint, which only a Home Assistant administrator can do"
    unknown = sorted(str(key) for key in config if key not in CONFIG_KEYS)
    if unknown:
        return f"contains '{unknown[0]}', which the app does not write"
    if config.get("actions") is None and config.get("action") is None:
        return "does nothing"
    for key in ("actions", "action"):
        actions = config.get(key)
        if actions is None:
            continue
        reason = _walk(actions if isinstance(actions, list) else [actions])
        if reason:
            return reason
    return ""
