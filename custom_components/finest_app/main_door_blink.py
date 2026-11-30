"""Blink the lights when the main door opens while somebody is home.

The simplest system automation so far: no runtime, no notification, no
entity of its own. The whole behaviour is YAML Home Assistant runs by itself
(see ``system_automations.compile_main_door_blink_automation``): snapshot the
lights, toggle them a few times, put them back. This module owns only what a
definition needs outside its compiler -- the instance shape and its identity.

"Somebody is home" is ``binary_sensor.finest_household_occupancy`` being
``on``. Until a resident has ever reported, that sensor is unavailable and the
condition fails, so a fresh home does not blink at a cleaner letting themselves
in; see :mod:`.presence_engine` for why unavailability is read that way.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# The one normaliser every definition's slug goes through -- system_automations
# normalises with it on enable, delete and household saves, so a slug minted
# here has to survive it unchanged.
from .appliance_cycle import normalize_slug

#: Definition id (registered in ``system_automations.DEFINITIONS``).
DEFINITION_MAIN_DOOR_BLINK = "main_door_blink"

#: Household setting bounds. Two is noticeable without being an alarm.
DEFAULT_BLINKS = 2
MIN_BLINKS = 1
MAX_BLINKS = 5
#: Half a blink: the lights hold each state this long. Below ~0.4 s some
#: Zigbee bulbs skip a step; above ~1 s it reads as flicker rather than a signal.
HALF_BLINK_MS = 600


def _lights(raw: Any) -> tuple[str, ...]:
    """Lower-cased, de-duplicated, order-preserving; anything not a light is dropped."""
    if not isinstance(raw, (list, tuple)):
        return ()
    cleaned = [str(item or "").strip().lower() for item in raw]
    return tuple(dict.fromkeys(e for e in cleaned if e.startswith("light.")))


@dataclass(frozen=True)
class MainDoorBlinkInstance:
    """One door, the lights that answer it, and how many times."""

    slug: str
    name: str
    door_entity_id: str
    light_entity_ids: tuple[str, ...]
    blinks: int = DEFAULT_BLINKS

    def as_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "name": self.name,
            "door_entity_id": self.door_entity_id,
            "light_entity_ids": list(self.light_entity_ids),
            "blinks": self.blinks,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> MainDoorBlinkInstance | None:
        """Lenient on purpose: a stored row that no longer parses is dropped
        with a warning by ``system_automations.async_load`` rather than failing
        the whole store. The errors a person should read are raised by
        ``system_automations.parse_main_door_blink_instance``."""
        if not isinstance(raw, dict):
            return None
        slug = normalize_slug(raw.get("slug")) or normalize_slug(raw.get("name"))
        door = str(raw.get("door_entity_id") or "").strip().lower()
        lights = _lights(raw.get("light_entity_ids"))
        if not slug or not door.startswith("binary_sensor.") or not lights:
            return None
        # Absent means the default; zero means "too few" and is clamped below.
        raw_blinks = raw.get("blinks")
        try:
            blinks = (
                DEFAULT_BLINKS
                if raw_blinks is None or raw_blinks == ""
                else int(raw_blinks)
            )
        except (TypeError, ValueError):
            blinks = DEFAULT_BLINKS
        return cls(
            slug=slug,
            name=str(raw.get("name") or slug.replace("_", " ").title()).strip(),
            door_entity_id=door,
            light_entity_ids=lights,
            blinks=min(max(blinks, MIN_BLINKS), MAX_BLINKS),
        )

    @property
    def automation_id(self) -> str:
        return f"finest_system_main_door_blink_{self.slug}"

    @property
    def automation_entity_id(self) -> str:
        return f"automation.{self.automation_id}"

    @property
    def snapshot_scene_id(self) -> str:
        """The scene ``scene.create`` writes before blinking and ``scene.turn_on``
        restores after. Per instance, so two doors blinking the same lamp cannot
        restore each other's "before". ``scene.create`` validates this with
        ``cv.slug``, which ``normalize_slug`` output satisfies."""
        return f"finest_main_door_blink_{self.slug}_before"

    @property
    def snapshot_scene_entity_id(self) -> str:
        return f"scene.{self.snapshot_scene_id}"
