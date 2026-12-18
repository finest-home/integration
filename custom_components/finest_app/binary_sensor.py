"""Binary sensors for Finest system automations.

One entity per configured appliance, reporting whether a cycle is under way,
and one per doorbell, reporting whether someone is at the door right now.
All of the judgement lives in :class:`~.appliance_cycle.ApplianceCycleMachine`;
this module is the wiring — read the plug, advance the clock, publish the
verdict, and raise the bus events the generated automation triggers on.

The entity exists as well as the events because a household wants to *see*
whether the washing machine is running, and because history is worth having:
``binary_sensor.finest_appliance_<slug>_running`` is a recorded entity with a
stable id, which is why disabling a system automation leaves it in place.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN, UnitOfPower
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import (
    async_track_point_in_time,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity
from homeassistant.util import dt as dt_util

from . import appliance_cycle as ac
from . import doorbell
from . import doorbell_runtime
from . import presence_engine as presence
from . import system_automations as sysauto

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"

#: A metering plug that reports only on change goes silent the moment power
#: settles at zero — which is exactly when a stop debounce needs to expire. The
#: tick replays the last reading so time can advance the machine on its own.
TICK = timedelta(seconds=30)

_PLATFORM_ENTITIES_KEY = "appliance_binary_sensors"
_DOORBELL_ENTITIES_KEY = "doorbell_binary_sensors"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create one entity per appliance, and keep up as instances change."""
    known: dict[str, ApplianceRunningSensor] = hass.data.setdefault(
        DOMAIN, {}
    ).setdefault(_PLATFORM_ENTITIES_KEY, {})

    @callback
    def _sync() -> None:
        instances = sysauto.appliance_instances(hass)

        added: list[ApplianceRunningSensor] = []
        for slug, instance in instances.items():
            existing = known.get(slug)
            if existing is None:
                entity = ApplianceRunningSensor(instance)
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
            hass, ac.SIGNAL_APPLIANCE_INSTANCES_UPDATED, _sync
        )
    )
    # A reload removes the entities; a list that still held them made none.
    entry.async_on_unload(lambda: hass.data[DOMAIN].pop(_PLATFORM_ENTITIES_KEY, None))

    await _async_setup_doorbells(hass, entry, async_add_entities)
    await _async_setup_occupancy(hass, entry, async_add_entities)


async def _async_setup_occupancy(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """The one household occupancy sensor, on alarm-engine homes.

    Household-wide rather than per-instance, so it skips the instance-cache
    dispatcher machinery entirely and is created here once. Gated on the
    engine toggle: presence automations are the only consumer, and a home
    without the alarm should not carry an occupancy entity for nothing.
    """
    from . import alarm_engine as falarm  # noqa: PLC0415

    if not await falarm.async_engine_enabled(hass):
        return
    store = hass.data.setdefault(DOMAIN, {})
    if store.get("household_occupancy_sensor") is not None:
        return
    entity = HouseholdOccupancySensor()
    store["household_occupancy_sensor"] = entity
    entry.async_on_unload(
        lambda: hass.data[DOMAIN].pop("household_occupancy_sensor", None)
    )
    async_add_entities([entity])


async def _async_setup_doorbells(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """One "someone is at the door" sensor per doorbell, kept in step."""
    known: dict[str, DoorbellRingingSensor] = hass.data.setdefault(
        DOMAIN, {}
    ).setdefault(_DOORBELL_ENTITIES_KEY, {})

    @callback
    def _sync() -> None:
        instances = sysauto.doorbell_instances(hass)

        added: list[DoorbellRingingSensor] = []
        for slug, instance in instances.items():
            existing = known.get(slug)
            if existing is None:
                entity = DoorbellRingingSensor(instance)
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
    entry.async_on_unload(lambda: hass.data[DOMAIN].pop(_DOORBELL_ENTITIES_KEY, None))


def _read_power(state: Any) -> float | None:
    """Watts from a power sensor state, or ``None`` when there is no reading.

    ``None`` is a first-class answer, not a failure: the machine treats it as
    absence of evidence rather than evidence the appliance stopped.
    """
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN, "", None):
        return None
    try:
        value = float(state.state)
    except (TypeError, ValueError):
        return None

    unit = str(state.attributes.get("unit_of_measurement") or "").strip()
    if unit == UnitOfPower.KILO_WATT:
        return value * 1000.0
    if unit == UnitOfPower.MILLIWATT:
        return value / 1000.0
    return value


class _MachineExtraData(ExtraStoredData):
    """Persists the cycle machine across a restart.

    Without it, a reboot midway through a wash forgets that a cycle was ever
    running, and the household is never told it finished.
    """

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def as_dict(self) -> dict[str, Any]:
        return dict(self._data)


class HouseholdOccupancySensor(BinarySensorEntity, RestoreEntity):
    """Anyone home, over the members of ``group.finest_residents``.

    The verdict the presence automations trigger on. All of the judgement —
    including holding a person's answer through tracker unavailability —
    lives in :class:`~.presence_engine.HouseholdPresenceMachine`; this is
    the wiring. Unavailable only until any member has ever produced an
    answer, so an untracked household can never read as an empty house and
    auto-arm behind someone's back.
    """

    _attr_device_class = BinarySensorDeviceClass.PRESENCE
    _attr_should_poll = False
    _attr_has_entity_name = False
    _attr_name = "Finest Household Occupancy"

    def __init__(self) -> None:
        self._attr_unique_id = presence.OCCUPANCY_UNIQUE_ID
        self.entity_id = presence.OCCUPANCY_ENTITY_ID
        self._machine = presence.HouseholdPresenceMachine()
        self._member_ids: list[str] = []
        self._unsub_members = None
        self._unsub_group = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        extra = await self.async_get_last_extra_data()
        if extra is not None:
            # A restart must not forget who was home: rebuilding from live
            # states alone would read every quiet tracker as never-seen.
            self._machine = presence.HouseholdPresenceMachine.from_dict(
                extra.as_dict()
            )
        # The roster itself moves (invites, revocations); follow the group
        # rather than caching its members at construction.
        self._unsub_group = async_track_state_change_event(
            self.hass,
            [presence.RESIDENTS_GROUP_ENTITY_ID],
            self._handle_group_event,
        )
        self.async_on_remove(self._unsubscribe_all)
        self._resubscribe_members()
        self._sweep()

    @callback
    def _handle_group_event(self, _event: Event) -> None:
        self._resubscribe_members()
        self._sweep()

    def _current_member_ids(self) -> list[str]:
        state = self.hass.states.get(presence.RESIDENTS_GROUP_ENTITY_ID)
        raw = getattr(state, "attributes", {}).get("entity_id") or []
        if not isinstance(raw, (list, tuple)):
            return []
        return [
            str(pid).strip().lower()
            for pid in raw
            if str(pid).strip().lower().startswith("person.")
        ]

    @callback
    def _resubscribe_members(self) -> None:
        members = self._current_member_ids()
        if members == self._member_ids and self._unsub_members is not None:
            return
        if self._unsub_members is not None:
            self._unsub_members()
            self._unsub_members = None
        self._member_ids = members
        self._machine.keep_only(members)
        if members:
            self._unsub_members = async_track_state_change_event(
                self.hass, members, self._handle_member_event
            )

    @callback
    def _handle_member_event(self, event: Event) -> None:
        new_state = event.data.get("new_state")
        if self._machine.observe(
            str(event.data.get("entity_id") or ""),
            getattr(new_state, "state", None),
        ):
            self.async_write_ha_state()

    @callback
    def _sweep(self) -> None:
        for pid in self._member_ids:
            state = self.hass.states.get(pid)
            self._machine.observe(pid, getattr(state, "state", None))
        self.async_write_ha_state()

    def _unsubscribe_all(self) -> None:
        if self._unsub_members is not None:
            self._unsub_members()
            self._unsub_members = None
        if self._unsub_group is not None:
            self._unsub_group()
            self._unsub_group = None

    @property
    def available(self) -> bool:
        return self._machine.anyone_home() is not None

    @property
    def is_on(self) -> bool:
        return bool(self._machine.anyone_home())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"members": list(self._member_ids), **self._machine.as_dict()}

    @property
    def extra_restore_state_data(self) -> ExtraStoredData:
        return _MachineExtraData(self._machine.as_dict())


class ApplianceRunningSensor(BinarySensorEntity, RestoreEntity):
    _attr_device_class = BinarySensorDeviceClass.RUNNING
    _attr_should_poll = False
    _attr_has_entity_name = False

    def __init__(self, instance: ac.ApplianceInstance) -> None:
        self._instance = instance
        self._machine = ac.ApplianceCycleMachine(instance.settings)
        self._attr_unique_id = instance.running_unique_id
        self.entity_id = instance.running_entity_id
        self._attr_name = instance.name
        self._unsub_power = None
        self._unsub_tick = None

    # -- Instance updates ---------------------------------------------------

    @callback
    def apply_instance(self, instance: ac.ApplianceInstance) -> None:
        """Adopt edited settings without losing an in-flight cycle."""
        power_changed = instance.power_entity_id != self._instance.power_entity_id
        self._instance = instance
        self._attr_name = instance.name
        self._machine.settings = instance.settings.validated()
        if power_changed and self.hass is not None:
            self._resubscribe_power()
        if self.hass is not None:
            self._refresh(dt_util.utcnow())

    # -- Lifecycle ----------------------------------------------------------

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()

        extra = await self.async_get_last_extra_data()
        if extra is not None:
            self._restore(extra.as_dict())

        self._resubscribe_power()
        self._unsub_tick = async_track_time_interval(self.hass, self._handle_tick, TICK)
        self.async_on_remove(self._cancel_tick)
        self._refresh(dt_util.utcnow())

    def _restore(self, data: dict[str, Any]) -> None:
        machine = ac.ApplianceCycleMachine.from_dict(self._instance.settings, data)

        # A cycle that could not possibly still be running is dropped rather
        # than resolved: announcing a wash that finished during a week-long
        # outage is worse than saying nothing. A short restart still resolves
        # normally, so "it finished while HA was rebooting" does reach the app.
        if machine.started_at is not None:
            age = (dt_util.utcnow() - machine.started_at).total_seconds()
            if age > machine.settings.max_cycle_seconds:
                _LOGGER.debug(
                    "Finest appliance %s: discarding a stale restored cycle (%.0fs old)",
                    self._instance.slug,
                    age,
                )
                machine = ac.ApplianceCycleMachine(self._instance.settings)
        self._machine = machine

    @callback
    def _cancel_tick(self) -> None:
        if self._unsub_tick is not None:
            self._unsub_tick()
            self._unsub_tick = None

    @callback
    def _resubscribe_power(self) -> None:
        if self._unsub_power is not None:
            self._unsub_power()
            self._unsub_power = None
        if not self._instance.power_entity_id:
            return
        self._unsub_power = async_track_state_change_event(
            self.hass, [self._instance.power_entity_id], self._handle_power_event
        )
        self.async_on_remove(self._unsubscribe_power)

    @callback
    def _unsubscribe_power(self) -> None:
        if self._unsub_power is not None:
            self._unsub_power()
            self._unsub_power = None

    # -- Reading --------------------------------------------------------------

    @callback
    def _handle_power_event(self, event: Event) -> None:
        self._refresh(dt_util.utcnow())

    @callback
    def _handle_tick(self, now: datetime) -> None:
        self._refresh(now)

    @callback
    def _current_power(self) -> float | None:
        if not self._instance.power_entity_id:
            return None
        return _read_power(self.hass.states.get(self._instance.power_entity_id))

    @callback
    def _refresh(self, now: datetime) -> None:
        events = self._machine.observe(self._current_power(), now)
        for event in events:
            self._fire(event)
        self.async_write_ha_state()

    @callback
    def _fire(self, event: ac.CycleEvent) -> None:
        event_type = ac.EVENT_BUS_BY_KIND.get(event.kind)
        if event_type is None:
            # EVENT_ABORTED: recorded in the log for calibration, never acted on.
            _LOGGER.debug(
                "Finest appliance %s: ignoring a %ds run below the minimum cycle",
                self._instance.slug,
                event.duration_seconds,
            )
            return
        self.hass.bus.async_fire(
            event_type,
            {
                "slug": self._instance.slug,
                "name": self._instance.name,
                "appliance_type": self._instance.appliance_type,
                "entity_id": self.entity_id,
                "power_entity_id": self._instance.power_entity_id,
                **event.as_dict(),
            },
        )

    # -- State ----------------------------------------------------------------

    @property
    def available(self) -> bool:
        return bool(self._instance.power_entity_id)

    @property
    def is_on(self) -> bool:
        return self._machine.is_running

    @property
    def icon(self) -> str:
        return {
            ac.APPLIANCE_WASHER: "mdi:washing-machine",
            ac.APPLIANCE_DRYER: "mdi:tumble-dryer",
            ac.APPLIANCE_DISHWASHER: "mdi:dishwasher",
        }.get(self._instance.appliance_type, "mdi:power-plug")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        now = dt_util.utcnow()
        machine = self._machine
        return {
            "slug": self._instance.slug,
            "appliance_type": self._instance.appliance_type,
            "cycle_state": machine.state,
            "power_w": machine.last_power,
            "power_entity_id": self._instance.power_entity_id,
            "started_at": (
                machine.started_at.isoformat() if machine.started_at else None
            ),
            "elapsed_seconds": machine.elapsed_seconds(now),
            "last_finished_at": (
                machine.last_finished_at.isoformat()
                if machine.last_finished_at
                else None
            ),
            "start_watts": machine.settings.start_watts,
            "stop_watts": machine.settings.stop_watts,
        }

    @property
    def extra_restore_state_data(self) -> ExtraStoredData:
        return _MachineExtraData(self._machine.as_dict())


class DoorbellRingingSensor(BinarySensorEntity):
    """Whether someone is at the door right now.

    Driven by the ring events rather than by any doorbell entity, because the
    thing worth showing is not "the button was pressed" -- which is an instant
    -- but "there is a ring waiting for an answer", which has a duration and is
    what a person looking at their phone wants to know.

    Deliberately not a :class:`RestoreEntity`: a ring that was open when Home
    Assistant restarted is over, and restoring it as still open would show a
    door being answered that nobody is standing at.
    """

    _attr_device_class = BinarySensorDeviceClass.OCCUPANCY
    _attr_should_poll = False
    _attr_has_entity_name = False

    @property
    def icon(self) -> str:
        """A doorbell, not the occupancy sensor it is built out of.

        The device class decides where the card files itself and how the state
        reads; without an icon of its own the tile borrows occupancy's, which
        is a person walking. Set here rather than in the app so the Home
        Assistant UI shows the same thing.
        """
        return (
            "mdi:doorbell-video"
            if self._instance.camera_entity_id
            else "mdi:doorbell"
        )

    def __init__(self, instance: doorbell.DoorbellInstance) -> None:
        self._instance = instance
        self._attr_unique_id = instance.ringing_unique_id
        self.entity_id = instance.ringing_entity_id
        self._attr_name = instance.name
        self._ringing = False
        self._outcome = ""
        self._expires_at: datetime | None = None
        self._unsub_expiry = None

    @callback
    def apply_instance(self, instance: doorbell.DoorbellInstance) -> None:
        self._instance = instance
        self._attr_name = instance.name
        if self.hass is not None:
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self.hass.bus.async_listen(
                doorbell_runtime.EVENT_DOORBELL_RING, self._handle_ring
            )
        )
        self.async_on_remove(
            self.hass.bus.async_listen(
                doorbell_runtime.EVENT_DOORBELL_RESOLVED, self._handle_resolved
            )
        )
        self.async_on_remove(self._cancel_expiry)

    @property
    def is_on(self) -> bool:
        return self._ringing

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """What the app's card needs without a second round trip.

        ``camera_entity_id`` in particular: the card is a live feed for a home
        that has a camera and a glyph for one that does not, and that is the
        only difference between them.
        """
        last = self._last_ring()
        return {
            "slug": self._instance.slug,
            "outcome": self._outcome,
            "expires_at": (
                self._expires_at.isoformat() if self._expires_at else None
            ),
            # The most recent ring, so the app's card can say "last rang at
            # 14:03, opened automatically" without a round trip and without a
            # command of its own. A household that has never had a ring gets
            # empty strings, which is the honest answer.
            "last_ring_at": last.at if last else "",
            "last_ring_outcome": last.outcome if last else "",
            "last_ring_unlocked": bool(last.unlocked) if last else False,
            "camera_entity_id": self._instance.camera_entity_id,
            "unlock_entity_id": self._instance.unlock_entity_id,
            "door_contact_entity_id": self._instance.door_contact_entity_id,
            "pre_arm_entity_id": self._instance.pre_arm_entity_id,
            "automation_entity_id": self._instance.automation_entity_id,
        }

    def _last_ring(self):
        """The newest history entry, or ``None``. Never raises."""
        try:
            rings = doorbell_runtime.state_for(
                self.hass, self._instance.slug
            ).recent_rings
        except Exception:  # noqa: BLE001 - an attribute is not worth an error
            _LOGGER.debug("Finest doorbell: no ring history", exc_info=True)
            return None
        # A real ring, not the newest entry: opening the door from the app,
        # an ignored replay, or the installer's test ring would otherwise be
        # reported as the bell having rung.
        return next((r for r in rings if doorbell.is_real_ring(r)), None)

    @callback
    def _handle_ring(self, event: Event) -> None:
        if event.data.get("slug") != self._instance.slug:
            return
        self._ringing = True
        self._outcome = str(event.data.get("outcome") or "")
        window = event.data.get("confirm_window_seconds")
        seconds = window if isinstance(window, (int, float)) else 60
        self._expires_at = dt_util.utcnow() + timedelta(seconds=seconds)
        self._schedule_expiry()
        self.async_write_ha_state()

    @callback
    def _handle_resolved(self, event: Event) -> None:
        if event.data.get("slug") != self._instance.slug:
            return
        self._clear()

    def _schedule_expiry(self) -> None:
        """Fall back to off on our own if no resolution ever arrives.

        An automatic unlock resolves in milliseconds and an answered ring
        resolves when someone answers, but a ring nobody answers is resolved by
        the runtime only if the runtime is still alive to do it. This is what
        keeps a reload from leaving the sensor stuck on.
        """
        self._cancel_expiry()
        if self._expires_at is None:
            return
        self._unsub_expiry = async_track_point_in_time(
            self.hass, self._handle_expiry, self._expires_at
        )

    @callback
    def _handle_expiry(self, _now: datetime) -> None:
        self._unsub_expiry = None
        self._clear()

    @callback
    def _cancel_expiry(self) -> None:
        if self._unsub_expiry is not None:
            self._unsub_expiry()
            self._unsub_expiry = None

    @callback
    def _clear(self) -> None:
        self._cancel_expiry()
        self._ringing = False
        self._outcome = ""
        self._expires_at = None
        self.async_write_ha_state()
