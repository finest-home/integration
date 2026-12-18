"""What an alarm trip does beyond the siren: a picture, a push, a button.

The generated "Alarm Triggered" automation's whole body is one call to
``finest_app.alarm_triggered`` — the same move the doorbell made, for the same
reason: a snapshot capture wants a shared timeout budget with a stream
fallback, and the push body wants to name what tripped, neither of which YAML
expresses. Everything here runs *at trip time*, so per-push decisions (which
notification category, whether a picture exists) need no automation recompile.

Deliberately borrows :mod:`doorbell_runtime`'s snapshot machinery wholesale —
same in-memory token cache, same TTL, same authenticated route. A parallel
cache would be a second security surface for zero behavioural difference.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from . import doorbell_runtime as fdoorbellrt
from .doorbell import DOMAIN

_LOGGER = logging.getLogger(__name__)

#: The alarm push carries no buttons. It used to carry Disarm -- in an
#: instant variant, a lock-screen disarm over HTTP with the app's last access
#: token, which expires thirty minutes after the app was last opened, so the
#: button failed exactly when a trip found the phone in a pocket. Tapping the
#: notification opens the panel in the app, where the PIN flow lives. No
#: ``category`` is sent, so an app build that still registers the Disarm
#: categories shows no button either.

#: The capture budget for the trip snapshot. Worst case only — a camera that
#: answers promptly delays the push by well under a second, and a home with no
#: camera configured skips capture entirely. Bounded so a wedged camera can
#: never hold a break-in push hostage.
SNAPSHOT_TIMEOUT_SECONDS = 8


def default_trigger_message(hass, panel_entity_id: str) -> str:
    """The default push body: names the tripped sensors.

    Alarmo stamps ``open_sensors`` (entity -> state) on the panel entity when
    it fires; front door vs a leak sensor is exactly the difference between
    calling the police and grabbing a towel. Rendered here in Python — the
    automation body no longer carries a Jinja template for the engine to
    render — and it stays a *fallback*: a household that writes its own
    message in the notification config keeps it.
    """
    state = hass.states.get(panel_entity_id)
    open_sensors = (state.attributes.get("open_sensors") if state else None) or {}
    names: list[str] = []
    if isinstance(open_sensors, dict):
        for entity_id in open_sensors:
            sensor = hass.states.get(str(entity_id))
            friendly = ""
            if sensor is not None:
                friendly = str(
                    sensor.attributes.get("friendly_name") or ""
                ).strip()
            names.append(friendly or str(entity_id))
    if names:
        return "Triggered by " + ", ".join(names) + "."
    return "The alarm has been triggered!"


async def _home_name(hass) -> str:
    """The home's name as the owner set it, or "". Never holds the alert back."""
    from . import config_storage as fcfg  # noqa: PLC0415

    try:
        raw = await fcfg.get_store(hass, DOMAIN, fcfg.STORAGE_KEY_CONFIG).async_load()
        entry = fcfg.get_global_entry(raw if isinstance(raw, dict) else {})
        return str(entry.get("home_label") or "").strip()
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Finest alarm: no home name for the push", exc_info=True)
        return ""


async def async_handle_triggered(hass, instance) -> None:
    """Snapshot, then notify — through the service that knows about mutes.

    Capture happens before the push (doorbell precedent): the picture is only
    worth having *in* the notification, and the budget above bounds the cost.
    Message and title go out blank with fallbacks behind them so the
    household's edited copy wins, exactly as the compiled YAML action did.
    """
    camera_entity_id = str(getattr(instance, "camera_entity_id", "") or "")
    token, status = await fdoorbellrt.async_capture_snapshot_result(
        hass, camera_entity_id, SNAPSHOT_TIMEOUT_SECONDS
    )
    if camera_entity_id and not token:
        _LOGGER.warning(
            "Finest alarm: no picture from %s (%s), so the alarm notification "
            "was sent without one",
            camera_entity_id,
            status,
        )

    data: dict[str, Any] = {
        "tag": f"finest_alarm_{instance.slug}",
        "push": {
            "interruption-level": "critical",
            "sound": "default",
            "critical": 1,
            "volume": 1.0,
        },
        # Deliberately empty: see the note above SNAPSHOT_TIMEOUT_SECONDS.
        # Android renders buttons from this list, so an empty one is what
        # takes Disarm off Android too.
        "actions": [],
        # Enough for the app to route a tap straight to the panel — the push
        # may be the first this phone hears of the trip (its socket was down
        # when the sirens started).
        "finest_alarm": {
            "panel_entity_id": instance.panel_entity_id,
            "slug": instance.slug,
        },
    }
    from . import snapshot_access as fsnap  # noqa: PLC0415

    # Which home this is: every home's panel has the same entity id, and a tap
    # opened the panel of whichever home the app had open (APPG-1).
    data.update(await fsnap.async_push_home_fields(hass))
    home = await _home_name(hass)
    if home:
        data["subtitle"] = home
    if token:
        # The doorbell's convention: "image" (signed) for the notification
        # service extension, "snapshot_path" for an in-app surface. See
        # snapshot_access.
        data.update(await fsnap.async_push_image_fields(hass, token))

    await hass.services.async_call(
        DOMAIN,
        "notify",
        {
            "title": "",
            "message": "",
            "fallback_title": instance.name,
            "fallback_message": default_trigger_message(
                hass, instance.panel_entity_id
            ),
            "automation_entity_id": instance.automation_entity_id,
            # A break-in alert must not lose to the daily push cap.
            "quota_exempt": True,
            "data": data,
        },
        blocking=False,
    )

    # Strictly after the push is dispatched: a wedged valve must never
    # delay the break-in alert.
    await _run_trip_responses(hass, instance)


def _friendly(hass, entity_id: str) -> str:
    state = hass.states.get(str(entity_id))
    if state is not None:
        name = str(state.attributes.get("friendly_name") or "").strip()
        if name:
            return name
    return str(entity_id)


#: How long one device may take to shut off before the run goes on without it.
RESPONSE_TIMEOUT_SECONDS = 30


async def _run_trip_responses(hass, instance) -> None:
    """The owner's physical responses to this trip's cause.

    A water-leak trip closes the main valve; a smoke trip stops the
    ventilation. Rules live in the config store (`alarm_engine
    .async_get_responses`), targets execute their domain's one safe action
    concurrently, and a follow-up notice names what the house did — the
    break-in push already went, so this never delays it.
    """
    from . import alarm_engine as falarm  # noqa: PLC0415

    rules = await falarm.async_get_responses(hass)
    if not rules:
        return
    panel = hass.states.get(instance.panel_entity_id)
    open_sensors = (getattr(panel, "attributes", {}) or {}).get(
        "open_sensors"
    ) or {}
    tripped_ids = (
        [str(sensor_id).strip().lower() for sensor_id in open_sensors]
        if isinstance(open_sensors, dict)
        else []
    )
    tripped_classes: set[str] = set()
    for sensor_id in tripped_ids:
        state = hass.states.get(sensor_id)
        device_class = str(
            (getattr(state, "attributes", {}) or {}).get("device_class") or ""
        ).strip().lower()
        if device_class:
            tripped_classes.add(device_class)

    targets: list[str] = []
    for rule in rules:
        kind = rule["trigger"]["kind"]
        value = rule["trigger"]["value"]
        matched = (kind == "sensor" and value in tripped_ids) or (
            kind == "device_class" and value in tripped_classes
        )
        if not matched:
            continue
        for target in rule["targets"]:
            if target not in targets:
                targets.append(target)
    if not targets:
        return

    async def _act(entity_id: str) -> tuple[str, bool]:
        service_domain, service = falarm.RESPONSE_SAFE_ACTIONS[
            entity_id.split(".", 1)[0]
        ]
        try:
            # A device that never answers kept this run open, and the alarm's
            # next push waits for this run (INTF-18).
            async with asyncio.timeout(RESPONSE_TIMEOUT_SECONDS):
                await hass.services.async_call(
                    service_domain, service, {"entity_id": entity_id}, blocking=True
                )
            return entity_id, True
        except Exception:  # noqa: BLE001 - one stuck valve must not stop the rest
            _LOGGER.exception(
                "Finest alarm: could not turn off or close %s after the alarm went off",
                entity_id,
            )
            return entity_id, False

    results = await asyncio.gather(*(_act(target) for target in targets))
    done = [entity_id for entity_id, ok in results if ok]
    if not done:
        return
    names = ", ".join(_friendly(hass, entity_id) for entity_id in done)
    await hass.services.async_call(
        DOMAIN,
        "notify",
        {
            "title": "",
            "message": "",
            "fallback_title": instance.name,
            "fallback_message": f"Shut off: {names}.",
            "automation_entity_id": instance.automation_entity_id,
            "data": {
                "tag": f"finest_alarm_responses_{instance.slug}",
                "push": {"interruption-level": "time-sensitive", "sound": "default"},
            },
        },
        blocking=False,
    )
