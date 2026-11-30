"""The installer's allowlist: which entities and devices a household may see.

The one implementation of the allowlist keys and their normalizers, shared by
``__init__.py`` (dashboards, the admin settings) and ``entity_availability.py``
(the availability check in the status report). Nothing here imports Home
Assistant, so both can import it without a cycle.
"""

from __future__ import annotations

import logging

_LOGGER = logging.getLogger(__name__)

CONF_RELATED_ENTITIES_ALLOWLIST = "related_entities_allowlist"
CONF_RELATED_MANUAL_ENTITY_IDS = "related_manual_entity_ids"
CONF_RELATED_ENABLED_DEVICE_IDS = "related_enabled_device_ids"
CONF_RELATED_AUTOMATIONS_EXCLUDELIST = "related_automations_excludelist"
CONF_HELPERS_VISIBLE_ALLOWLIST = "helpers_visible_allowlist"


def _normalize_related_entity_ids(raw_values) -> list[str]:
    if not isinstance(raw_values, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_values:
        value = str(item or "").strip().lower()
        if not value:
            continue
        if "." not in value:
            continue
        domain, object_id = value.split(".", 1)
        if not domain or not object_id:
            continue
        if value in seen:
            continue
        seen.add(value)
        out.append(value)
    return out


def _finest_own_dashboard_entity_ids(hass) -> list[str]:
    """Entities Finest created that a household may put on its dashboard.

    The allowlist is the installer's list of *other people's* entities worth
    exposing. Finest's own are not other people's: the doorbell's ringing sensor
    is the only way into the doorbell's screen — the live camera, the slide to
    open, the way through to its settings — and leaving it off the list meant a
    household that had a doorbell had no way to reach it.
    """
    if hass is None:
        return []
    try:
        from . import system_automations as sysauto  # noqa: PLC0415

        # .values(): doorbell_instances returns a dict keyed by slug, and
        # iterating it yields the slugs. This read them as instances, asked a
        # str for .ringing_entity_id, and the except below turned the
        # AttributeError into an empty list on every single call.
        return [
            instance.ringing_entity_id
            for instance in sysauto.doorbell_instances(hass).values()
            if instance.ringing_entity_id
        ]
    except Exception:  # noqa: BLE001 - never fail a dashboard load over this
        # Loud: the catch is here so a dashboard still loads, not so a mistake
        # in the line above can go unnoticed for a week.
        _LOGGER.exception(
            "Finest: could not list the devices on this person's dashboard"
        )
        return []


def _merged_related_entities_allowlist(global_entry: dict, hass) -> list[str]:
    """The entities the app may put on a dashboard.

    ``hass`` is required, not optional. It was optional, and the one call site
    that mattered — ``ws_get_home_endpoints``, the only one the app actually
    reads — was the one that did not pass it. Finest's own entities were
    therefore appended to two payloads nothing consumes, and the doorbell never
    reached a single dashboard. Making it required means a future call site
    cannot quietly opt out of them.
    """
    base = _normalize_related_entity_ids(
        global_entry.get(CONF_RELATED_ENTITIES_ALLOWLIST)
    )
    manual = _normalize_related_entity_ids(
        global_entry.get(CONF_RELATED_MANUAL_ENTITY_IDS)
    )
    extra = manual + _normalize_related_entity_ids(
        _finest_own_dashboard_entity_ids(hass)
    )
    if not extra:
        return base
    seen = set(base)
    merged = list(base)
    for eid in extra:
        if eid in seen:
            continue
        seen.add(eid)
        merged.append(eid)
    return merged


def _normalize_related_device_ids(raw_values) -> list[str]:
    if not isinstance(raw_values, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_values:
        value = str(item or "").strip()
        if not value:
            continue
        folded = value.casefold()
        if folded in seen:
            continue
        seen.add(folded)
        out.append(value)
    return out


def _normalize_related_automation_ids(raw_values) -> list[str]:
    ids = _normalize_related_entity_ids(raw_values)
    return [eid for eid in ids if eid.startswith("automation.")]


_HELPER_DOMAINS = frozenset(
    {
        "input_boolean",
        "input_number",
        "input_select",
        "input_text",
        "counter",
        "timer",
        "group",
        "sun",
    }
)


def _normalize_helper_entity_ids(raw_values) -> list[str]:
    ids = _normalize_related_entity_ids(raw_values)
    out: list[str] = []
    for eid in ids:
        domain = eid.split(".", 1)[0] if "." in eid else ""
        if domain in _HELPER_DOMAINS:
            out.append(eid)
    return out
