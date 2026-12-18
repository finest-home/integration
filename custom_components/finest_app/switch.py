"""Switches for Finest system automations.

One per doorbell: "let the next visitor in", armed ahead of a delivery and
lapsing on its own.

It is a switch rather than a button or a service call because it is a *state*
someone can leave on and later see is still on. A button would fire and vanish,
leaving no way to answer "did I already arm it?" — which is the only question
anyone asks about this feature. The expiry is an attribute rather than a
separate entity, because an arm without its deadline is not information.

The truth lives in :class:`~.doorbell.DoorbellState`, persisted by
:mod:`.doorbell_runtime`, so an arm survives a restart and so the app, the
panel and this entity cannot disagree about whether the door is armed.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.util import dt as dt_util

from . import doorbell
from . import doorbell_runtime
from . import system_automations as sysauto

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"

_ENTITIES_KEY = "doorbell_switches"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create one pre-arm switch per doorbell, and keep up as they change."""
    known: dict[str, DoorbellPreArmSwitch] = hass.data.setdefault(
        DOMAIN, {}
    ).setdefault(_ENTITIES_KEY, {})

    @callback
    def _sync() -> None:
        instances = sysauto.doorbell_instances(hass)

        added: list[DoorbellPreArmSwitch] = []
        for slug, instance in instances.items():
            existing = known.get(slug)
            if existing is None:
                entity = DoorbellPreArmSwitch(instance)
                known[slug] = entity
                added.append(entity)
            else:
                existing.apply_instance(instance)
        if added:
            async_add_entities(added)

        for slug in [slug for slug in known if slug not in instances]:
            entity = known.pop(slug)
            hass.async_create_task(entity.async_remove(force_remove=True))

    _sync()
    entry.async_on_unload(
        async_dispatcher_connect(
            hass, doorbell.SIGNAL_DOORBELL_INSTANCES_UPDATED, _sync
        )
    )
    # A reload removes the entities; a list that still held them made none.
    entry.async_on_unload(lambda: hass.data[DOMAIN].pop(_ENTITIES_KEY, None))


class DoorbellPreArmSwitch(SwitchEntity):
    """"Let the next visitor in", for one doorbell."""

    _attr_should_poll = False
    _attr_has_entity_name = False
    _attr_icon = "mdi:door-open"
    # A setting of the doorbell automation, not a device: with a category,
    # Home Assistant does not expose it to Assist by default
    # (exposed_entities._is_default_exposed), so "turn on everything" or a
    # voice slip cannot unlock the door for the next visitor.
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, instance: doorbell.DoorbellInstance) -> None:
        self._instance = instance
        self._attr_unique_id = instance.pre_arm_unique_id
        self.entity_id = instance.pre_arm_entity_id
        self._attr_name = f"{instance.name}: let the next visitor in"
        self._unsub_expiry = None

    @callback
    def apply_instance(self, instance: doorbell.DoorbellInstance) -> None:
        self._instance = instance
        self._attr_name = f"{instance.name}: let the next visitor in"
        if self.hass is not None:
            self._refresh()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._cancel_expiry)
        # A ring consumes the arm, so the switch has to notice the door being
        # answered as well as the clock running out.
        self.async_on_remove(
            self.hass.bus.async_listen(
                doorbell_runtime.EVENT_DOORBELL_RESOLVED, self._handle_resolved
            )
        )
        # An arm made through the WebSocket command, which is the only route
        # that can carry a length. Without this the door was armed and the
        # toggle stayed off, because a switch only ever hears about itself.
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                doorbell.SIGNAL_DOORBELL_ARM_CHANGED,
                self._handle_arm_changed,
            )
        )
        self._refresh()

    # -- State ---------------------------------------------------------------

    @property
    def _armed_until(self) -> datetime | None:
        try:
            state = doorbell_runtime.state_for(self.hass, self._instance.slug)
        except Exception:  # noqa: BLE001 - a switch is never worth an error
            _LOGGER.debug("Finest doorbell: no pre-arm state", exc_info=True)
            return None
        return state.pre_armed_until

    @property
    def _armed_until_used(self) -> bool:
        try:
            state = doorbell_runtime.state_for(self.hass, self._instance.slug)
        except Exception:  # noqa: BLE001 - a switch is never worth an error
            _LOGGER.debug("Finest doorbell: no pre-arm state", exc_info=True)
            return False
        return state.pre_armed_until_used

    @property
    def is_on(self) -> bool:
        if self._armed_until_used:
            return True
        until = self._armed_until
        return until is not None and until > dt_util.now()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        until = self._armed_until
        return {
            "slug": self._instance.slug,
            # The deadline, not a remaining duration: whoever reads this may
            # have been asleep since it was armed.
            "armed_until": until.isoformat() if (until and self.is_on) else None,
            # Armed with no deadline, so there is no armed_until to show; the
            # app says "until someone rings" instead of reading it as off.
            "armed_until_used": self._armed_until_used,
            "ttl_seconds": self._instance.settings.pre_arm_ttl_seconds,
        }

    # -- Commands ------------------------------------------------------------

    async def async_turn_on(self, **kwargs: Any) -> None:
        # Arming opens the door at the next ring, so a signed-in caller needs
        # the per-person unlock permission, like finest_app/arm_doorbell
        # (SEC-11, WS-MODULES-2) and the door's lock on their device list.
        # Home Assistant lets anyone who may control the switch call this; a
        # limited member given "switches" could.
        user_id = getattr(self._context, "user_id", None) if self._context else None
        if user_id:
            from homeassistant.exceptions import Unauthorized  # noqa: PLC0415

            from .ws_system_automations import _doorbell_unlock_allowed  # noqa: PLC0415

            user = await self.hass.auth.async_get_user(user_id)
            if user is None or not await _doorbell_unlock_allowed(
                self.hass, user, self._instance
            ):
                raise Unauthorized(context=self._context)
        await doorbell_runtime.async_arm(
            self.hass, self._instance, True, armed_by_user_id=str(user_id or "")
        )
        self._refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await doorbell_runtime.async_arm(self.hass, self._instance, False)
        self._refresh()

    # -- Keeping up ----------------------------------------------------------

    @callback
    def _handle_arm_changed(self, slug: str) -> None:
        if slug != self._instance.slug:
            return
        self._refresh()

    @callback
    def _handle_resolved(self, event) -> None:
        if event.data.get("slug") != self._instance.slug:
            return
        self._refresh()

    @callback
    def _refresh(self) -> None:
        """Publish, and arrange to publish again when the arm lapses.

        Without the timer the switch would read "on" until something else
        happened to touch it, which for an arm nobody used is never.
        """
        self._cancel_expiry()
        until = self._armed_until
        if until is not None and until > dt_util.now():
            self._unsub_expiry = async_track_point_in_time(
                self.hass, self._handle_expiry, until
            )
        self.async_write_ha_state()

    @callback
    def _handle_expiry(self, _now: datetime) -> None:
        self._unsub_expiry = None
        self.async_write_ha_state()

    @callback
    def _cancel_expiry(self) -> None:
        if self._unsub_expiry is not None:
            self._unsub_expiry()
            self._unsub_expiry = None
