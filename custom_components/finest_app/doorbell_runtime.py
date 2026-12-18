"""Acting on a doorbell ring: the half that needs Home Assistant.

:mod:`.doorbell` decides what a ring means. This does something about it —
snapshot, notify, wait for someone to say yes, unlock, check the door actually
opened, write down that it happened.

All of it is here rather than in the generated automation because every step
wants a timeout and none of them want a fixed delay. The hand-written version
ran the snapshot in parallel with a 7-second sleep so the push would not block
on the camera; that pays 7 seconds every time and still races when the camera is
slow. ``asyncio.wait_for`` costs what it costs and no more.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time as time_module
from dataclasses import dataclass, replace as dataclass_replace
from typing import Any

from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import doorbell as db

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"

STORAGE_SUBDIR_FINEST = "finest"
STORAGE_KEY_DOORBELL_STATE = f"{STORAGE_SUBDIR_FINEST}/doorbell_state"
STORAGE_VERSION = 1

_STORE_KEY = "doorbell_state_store"
_MEM_KEY = "doorbell_state"
_WAITS_KEY = "doorbell_confirm_waits"
_SNAPSHOT_KEY = "doorbell_snapshots"
_ANSWERED_BY_KEY = "doorbell_answered_by"

#: Raised on the bus when a ring is decided, so the app can raise its drawer
#: without polling. Carries the slug, the outcome and the snapshot token.
EVENT_DOORBELL_RING = f"{DOMAIN}_doorbell_ring"
#: Raised when a ring is resolved — unlocked, or the window closed unanswered.
EVENT_DOORBELL_RESOLVED = f"{DOMAIN}_doorbell_resolved"

#: How long a captured snapshot stays fetchable. Long enough to open a push,
#: short enough that a doorbell image is not sitting in memory all day.
SNAPSHOT_TTL_SECONDS = 300

#: Least time worth handing the stream fallback. Decoding a frame off RTSP costs
#: about a second, so starting one with less than this left would arrive with
#: nothing *and* push the notification past its budget.
STREAM_FALLBACK_MIN_SECONDS = 2

#: The iOS notification category the app registers its doorbell buttons under.
#: A push carrying this identifier gets those buttons; one that does not, does
#: not — so this string is a contract with ``AppDelegate.swift``.
#:
#: Mute only. The ring used to offer Unlock from the lock screen, over HTTP
#: with the app's last access token — which expires thirty minutes after the
#: app was last opened, so the button failed for most rings. Opening the door
#: now happens in the app: tapping the notification raises the drawer. A new
#: identifier rather than ``FINEST_DOORBELL``, because app builds that register
#: Unlock under the old one would otherwise keep showing it.
NOTIFICATION_CATEGORY = "FINEST_DOORBELL_RING"

#: Action identifier for "stop telling me about this doorbell". It opens the
#: doorbell's own settings rather than muting on the spot: silencing a front
#: door is not something to do by brushing a notification, and the sheet is
#: where the household can see what else that switch governs.
ACTION_MUTE = "FINEST_DOORBELL_MUTE"



# --- Unlock policy -----------------------------------------------------------

#: The only domains a doorbell may unlock through.
#:
#: This is the first service allowlist in the integration — everything else that
#: calls a service names a fixed domain in code. A doorbell is different: the
#: installer chooses the target, so something has to bound what they can choose.
#: ``lock`` is the obvious one; ``script`` is the escape hatch for a gate behind
#: a REST call or a relay, wrapped in one line of YAML, which keeps arbitrary
#: service invocation out of an admin panel field.
UNLOCK_ALLOWED_DOMAINS = ("lock", "script")

#: What "unlock" means per domain. A script is started rather than toggled --
#: ``script.turn_on`` runs it and returns without waiting for it to finish.
_UNLOCK_SERVICE = {"lock": "unlock", "script": "turn_on"}


def validate_unlock_target(entity_id: Any) -> str:
    """Normalize an unlock target, or explain why it is not allowed.

    Enforced when the installer saves *and* again when the doorbell fires: a
    stored value that predates a tightening of this list must not still work.
    """
    target = str(entity_id or "").strip().lower()
    if not target or "." not in target:
        raise ValueError("An unlock target is required.")
    domain = target.split(".", 1)[0]
    if domain not in UNLOCK_ALLOWED_DOMAINS:
        raise ValueError(
            "A doorbell can only unlock a lock entity or run a script. "
            f"'{domain}' is not allowed. Put it in a script if you need it."
        )
    return target


async def async_unlock(hass, entity_id: str) -> None:
    target = validate_unlock_target(entity_id)
    domain = target.split(".", 1)[0]
    await hass.services.async_call(
        domain, _UNLOCK_SERVICE[domain], {"entity_id": target}, blocking=True
    )


# --- State store -------------------------------------------------------------


def _store(hass) -> Store:
    root = hass.data.setdefault(DOMAIN, {})
    store = root.get(_STORE_KEY)
    if store is None:
        store = Store(hass, STORAGE_VERSION, STORAGE_KEY_DOORBELL_STATE)
        root[_STORE_KEY] = store
    return store


def _states(hass) -> dict[str, db.DoorbellState]:
    return hass.data.setdefault(DOMAIN, {}).setdefault(_MEM_KEY, {})


async def async_load(hass) -> dict[str, db.DoorbellState]:
    raw = await _store(hass).async_load() or {}
    stored = raw.get("doorbells") if isinstance(raw, dict) else None
    states = _states(hass)
    states.clear()
    if isinstance(stored, dict):
        for slug, payload in stored.items():
            states[str(slug)] = db.DoorbellState.from_dict(payload)
    return states


async def _persist(hass) -> None:
    await _store(hass).async_save(
        {"doorbells": {slug: state.as_dict() for slug, state in _states(hass).items()}}
    )


def state_for(hass, slug: str) -> db.DoorbellState:
    states = _states(hass)
    if slug not in states:
        states[slug] = db.DoorbellState()
    return states[slug]


# --- Snapshots ---------------------------------------------------------------


@dataclass(frozen=True)
class Snapshot:
    token: str
    content_type: str
    content: bytes
    expires_at: float


def _snapshots(hass) -> dict[str, Snapshot]:
    return hass.data.setdefault(DOMAIN, {}).setdefault(_SNAPSHOT_KEY, {})


def take_snapshot_token(hass, snapshot: Snapshot) -> str:
    cache = _snapshots(hass)
    now = time_module.time()
    for token in [t for t, snap in cache.items() if snap.expires_at <= now]:
        del cache[token]
    cache[snapshot.token] = snapshot
    return snapshot.token


def get_snapshot(hass, token: str) -> Snapshot | None:
    snapshot = _snapshots(hass).get(str(token or ""))
    if snapshot is None:
        return None
    if snapshot.expires_at <= time_module.time():
        _snapshots(hass).pop(snapshot.token, None)
        return None
    return snapshot


async def _still_from_camera(
    hass, entity_id: str, timeout: int
) -> tuple[bytes, str, str]:
    """Ask the camera for a still. Returns ``(content, content_type, status)``.

    Home Assistant collapses three different failures -- the camera timed out,
    it answered with nothing, the entity is not there -- into one
    ``Unable to get image``, so there is nothing in the traceback that the
    entity id does not already say. Hence a debug line rather than an
    exception: the caller decides whether losing the picture is worth a warning,
    because it may yet get one from the stream.
    """
    try:
        # Imported here, not at module scope: homeassistant.components.camera
        # pulls in the stream component, which needs numpy.
        from homeassistant.components.camera import async_get_image  # noqa: PLC0415

        image = await asyncio.wait_for(
            async_get_image(hass, entity_id, timeout=timeout), timeout=timeout + 1
        )
    except asyncio.TimeoutError:
        return b"", "", db.SNAPSHOT_TIMEOUT
    except Exception as err:  # noqa: BLE001 - a picture is never worth failing the ring
        _LOGGER.debug("Finest doorbell: %s returned no still (%s)", entity_id, err)
        return b"", "", db.SNAPSHOT_FAILED

    content = getattr(image, "content", b"") or b""
    if not content:
        return b"", "", db.SNAPSHOT_FAILED
    return content, getattr(image, "content_type", "image/jpeg"), db.SNAPSHOT_OK


async def _still_from_stream(hass, entity_id: str, timeout: float) -> bytes:
    """Decode one frame from the camera's live video. Never raises.

    The second try, for a camera whose snapshot API refuses while its video is
    perfectly fine -- which is the ordinary case for a doorbell whose stream the
    household is about to watch anyway. UniFi Protect's sub-channel entities do
    this: ``camera.*_medium_resolution_channel`` answers ``Unable to get image``
    and streams without complaint.

    Costs an ffmpeg decode, which is why it never runs first.
    """
    if "ffmpeg" not in getattr(hass.config, "components", ()):
        return b""

    async def _grab() -> bytes:
        from homeassistant.components.camera import (  # noqa: PLC0415
            async_get_stream_source,
        )
        from homeassistant.components.ffmpeg import (  # noqa: PLC0415
            async_get_image as async_ffmpeg_image,
        )

        source = await async_get_stream_source(hass, entity_id)
        if not source:
            return b""
        return await async_ffmpeg_image(hass, source) or b""

    try:
        return await asyncio.wait_for(_grab(), timeout=timeout)
    except asyncio.TimeoutError:
        _LOGGER.debug("Finest doorbell: no stream frame from %s in time", entity_id)
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Finest doorbell: no stream frame from %s (%s)", entity_id, err)
    return b""


async def async_capture_snapshot_result(
    hass, camera_entity_id: str, timeout: int
) -> tuple[str, str]:
    """Capture a still, returning ``(token, status)``.

    Never raises and never blocks longer than ``timeout``. A doorbell push that
    arrives without a picture is a minor disappointment; one that arrives late
    because the camera was thinking is a missed visitor. Both tries share that
    one budget rather than each getting their own.

    The status exists because all the ways of having no picture -- no camera
    configured, a camera that timed out, a camera that errored -- produce the
    same empty token and want completely different fixes. And a picture that
    only arrived because the stream was decoded says the camera needs looking
    at, even though the household noticed nothing.
    """
    entity_id = str(camera_entity_id or "").strip().lower()
    if not entity_id:
        return "", db.SNAPSHOT_NO_CAMERA

    started = time_module.monotonic()
    content, content_type, status = await _still_from_camera(hass, entity_id, timeout)

    if not content:
        left = timeout - (time_module.monotonic() - started)
        if left >= STREAM_FALLBACK_MIN_SECONDS:
            frame = await _still_from_stream(hass, entity_id, left)
            if frame:
                content, content_type, status = (
                    frame,
                    "image/jpeg",
                    db.SNAPSHOT_FROM_STREAM,
                )

    if not content:
        # One line, at a level someone will see: the household is about to get a
        # doorbell notification with no picture in it, and this names the camera
        # that owes them one.
        _LOGGER.warning(
            "Finest doorbell: no picture from %s (%s), so the ring was sent "
            "without one",
            entity_id,
            status,
        )
        return "", status

    token = take_snapshot_token(
        hass,
        Snapshot(
            token=secrets.token_urlsafe(24),
            content_type=content_type,
            content=content,
            expires_at=time_module.time() + SNAPSHOT_TTL_SECONDS,
        ),
    )
    return token, status


def snapshot_path(token: str) -> str:
    return f"/api/{DOMAIN}/doorbell/snapshot/{token}"


# --- Confirm window ----------------------------------------------------------


def _waits(hass) -> dict[str, asyncio.Event]:
    return hass.data.setdefault(DOMAIN, {}).setdefault(_WAITS_KEY, {})


def _answered_by(hass) -> dict[str, str]:
    return hass.data.setdefault(DOMAIN, {}).setdefault(_ANSWERED_BY_KEY, {})


def confirm(hass, slug: str, by: str = "") -> bool:
    """Answer a ring that is waiting. Returns whether anything was waiting.

    ``by`` is who answered, for the history; the ring's own coroutine picks it
    up once the door has opened.
    """
    event = _waits(hass).get(str(slug))
    if event is None:
        return False
    _answered_by(hass)[str(slug)] = str(by or "")
    event.set()
    return True


async def async_confirm(hass, slug: str, ring_id: str = "", by: str = "") -> bool:
    """Open the door for a ring — whether or not one is still waiting.

    The confirm window exists so the *ring* ends: something has to stop the
    Lock Screen card and release the coroutine holding it open. It was never a
    reason for the household to lose the ability to open its own door, and
    telling someone who reached their phone a minute late that nobody answered
    is both useless and untrue — the lock is in the app either way, one screen
    further in.

    So a waiting ring is answered through its own coroutine, and a lapsed one
    is unlocked here. Either way this ends with the door open and every other
    phone told, which is what lets them take their cards down.

    Unlocking a *lapsed* ring requires ``ring_id``, and that is the whole of the
    cross-home protection. A slug comes from the doorbell's name, so "front
    door" means something on every home a phone belongs to; a notification from
    one home, answered while another is open, would otherwise address a real
    doorbell on the wrong one. An id this appliance issued cannot be produced by
    another. Callers that do not send one keep the older, narrower behaviour:
    they can answer a ring that is actually waiting here, which cross-home is
    nothing at all.
    """
    quoted = str(ring_id or "").strip()
    if quoted and quoted != state_for(hass, slug).last_ring_id:
        # Before the waiting ring is looked at: an old notification, or one from
        # another home with a doorbell of this name, opened the door for whoever
        # was standing there now (INTF-15).
        _LOGGER.info(
            "Finest doorbell %s: did not unlock because the request did not "
            "come from the latest ring at this home",
            slug,
        )
        return False
    if confirm(hass, slug, by):
        return True

    from . import system_automations as sysauto  # noqa: PLC0415 - circular at module scope

    instance = sysauto.doorbell_instance(hass, slug)
    if instance is None:
        return False

    if not quoted:
        # Logged, because it is otherwise a completely silent refusal: no
        # unlock, no error, and an app saying the door would not open.
        _LOGGER.info(
            "Finest doorbell %s: did not unlock because nobody has rung the "
            "doorbell recently",
            slug,
        )
        return False
    policy = db.DoorbellPolicy(instance.settings, state_for(hass, instance.slug))
    # spend=False, exactly as for a ring answered inside the window: a person
    # looking and deciding is not the house admitting a caller unattended.
    opened_at = dt_util.now()
    opened = await _unlock_and_verify(hass, instance, policy, opened_at, spend=False)
    if opened:
        # The ring this answers, found by its id: by now it may not be the
        # newest entry, and the history should show it opened, by whom, when.
        _amend_ring_by_id(
            state_for(hass, instance.slug),
            quoted,
            unlocked=True,
            opened_by=str(by or ""),
            opened_at=opened_at.isoformat(),
        )
    await _persist(hass)
    hass.bus.async_fire(
        EVENT_DOORBELL_RESOLVED,
        {"slug": instance.slug, "outcome": db.OUTCOME_ASK, "unlocked": opened},
    )
    if opened:
        await _retract_ring_notification(hass, instance, True)
    return opened


#: A ring recorded for an unlock nobody rang for.
RING_SOURCE_MANUAL = "manual"


async def async_unlock_now(hass, slug: str, by: str = "") -> bool:
    """Open the door because somebody in the app said so. No ring involved.

    Deliberately not ``async_confirm``: that answers a *ring*, and proves which
    home's ring by quoting an id the appliance issued. There is no ring here and
    nothing to quote — the request came over this home's own socket, from
    somebody looking at this home's doorbell, which is the same evidence the
    ring id stands in for when a notification is what got tapped.

    Recorded like a ring so the history says who opened the door and when, and
    deliberately outside the day's allowance: that counts times the house
    admitted somebody unattended, and this is a person deciding.
    """
    from . import system_automations as sysauto  # noqa: PLC0415 - circular at module scope

    instance = sysauto.doorbell_instance(hass, slug)
    if instance is None:
        return False

    state = state_for(hass, instance.slug)
    policy = db.DoorbellPolicy(instance.settings, state)
    now = dt_util.now()
    opened = await _unlock_and_verify(hass, instance, policy, now, spend=False)
    state.record_ring(
        db.RingRecord(
            at=now.isoformat(),
            source=RING_SOURCE_MANUAL,
            outcome=db.OUTCOME_ASK,
            reason="opened from the app, nobody rang",
            unlocked=opened,
            opened_by=str(by or "") if opened else "",
            opened_at=now.isoformat() if opened else "",
        )
    )
    await _persist(hass)
    return opened


async def _wait_for_confirmation(hass, slug: str, timeout: int) -> bool:
    """Hold the ring open for [timeout] seconds. True if someone said yes.

    Times out rather than raising, because an unanswered doorbell is an ordinary
    outcome and not an error.
    """
    waits = _waits(hass)
    event = asyncio.Event()
    waits[str(slug)] = event
    try:
        await asyncio.wait_for(event.wait(), timeout=timeout)
        return True
    except asyncio.TimeoutError:
        return False
    finally:
        waits.pop(str(slug), None)


# --- Door verification -------------------------------------------------------


async def async_wait_for_door(hass, entity_id: str, timeout: int) -> bool:
    """Wait for the door contact to open. True if it did.

    Nothing is recorded against the day's allowance unless this says yes, so a
    gate that did not actually open does not cost the household a slot. With no
    contact configured this is assumed true — the alternative is never recording
    anything in a home without one.
    """
    contact = str(entity_id or "").strip().lower()
    if not contact or timeout <= 0:
        return True

    current = hass.states.get(contact)
    if current is not None and current.state == "on":
        return True

    opened = asyncio.Event()

    def _on_change(event) -> None:
        new_state = event.data.get("new_state")
        if new_state is not None and new_state.state == "on":
            opened.set()

    unsub = async_track_state_change_event(hass, [contact], _on_change)
    try:
        await asyncio.wait_for(opened.wait(), timeout=timeout)
        return True
    except asyncio.TimeoutError:
        _LOGGER.info(
            "Finest doorbell: the door (%s) was unlocked but not opened", contact
        )
        return False
    finally:
        unsub()


# --- Notifying ---------------------------------------------------------------


async def _notify(
    hass,
    instance,
    *,
    message: str,
    interruption_level: str,
    snapshot_token: str,
    awaiting_answer: bool,
    ring_id: str,
    outcome: str,
    inline: bool = False,
) -> None:
    """Tell the household, through the service that knows about mutes.

    Message and title go out blank with a fallback behind them, exactly as the
    appliance does: the per-automation notification config is what a household
    edits, and text passed inline here would silently outrank it.

    ``inline`` is for the one push that config does not describe. It holds a
    single message, seeded with the ring's copy, so the auto-unlock record sent
    blank read "Someone is at the door." -- the same as a ring that asks --
    instead of saying the door had opened. Same reason the appliance's
    reminders keep their copy inline.
    """
    data: dict[str, Any] = {
        "tag": f"finest_doorbell_{instance.slug}",
        "push": {
            "interruption-level": interruption_level,
            # iOS finds a notification's buttons through its category, which the
            # app registers natively; the identifier is the whole contract.
            "category": NOTIFICATION_CATEGORY,
        },
        # Android builds its buttons from the payload instead, so the same
        # actions travel here for it to render. No Unlock: see
        # NOTIFICATION_CATEGORY.
        "actions": [{"action": ACTION_MUTE, "title": "Mute", "slug": instance.slug}],
        "slug": instance.slug,
        # Travels with the push so the Lock Screen button, which has no app and
        # no socket, can prove which home's ring it is answering.
        "ring_id": ring_id,
        # Enough to rebuild the ring from the push alone. A phone that was
        # asleep when the bell rang never saw the WebSocket event -- the socket
        # was down -- so tapping the notification used to open an app that knew
        # nothing about any ring. Same key names as the event, so the app parses
        # both with one function.
        "name": instance.name,
        "outcome": outcome,
        "camera_entity_id": instance.camera_entity_id,
        "confirm_window_seconds": instance.settings.confirm_window_seconds,
        "automation_entity_id": instance.automation_entity_id,
        # A ring that arrives after the window closed is noise; the relay
        # drops it instead of delivering it late.
        "ttl": int(instance.settings.confirm_window_seconds) + 60,
    }
    from . import snapshot_access as fsnap  # noqa: PLC0415

    # Which home rang, with or without a picture: two homes can each have a
    # "front door" (APPN-9).
    data.update(await fsnap.async_push_home_fields(hass))
    if snapshot_token:
        # "image" is what the notification service extension reads to attach
        # the picture -- signed, because that extension has no session of its
        # own; "snapshot_path" is what the drawer reads, with the app's token,
        # to use it as the camera's poster. See snapshot_access.
        data.update(await fsnap.async_push_image_fields(hass, snapshot_token))

    await hass.services.async_call(
        DOMAIN,
        "notify",
        {
            "title": "",
            "message": message if inline else "",
            "fallback_title": db.default_title_for(instance.name),
            "fallback_message": message,
            "automation_entity_id": instance.automation_entity_id,
            "data": data,
            # Like the alarm: somebody at the door is not what the daily
            # allowance is for, and a phone that used it up still has to ring.
            "quota_exempt": True,
            # "Everyone in the household" means everyone who may open this
            # door; others hear the bell only when named under Selected people.
            "doorbell_slug": instance.slug,
        },
        blocking=False,
    )


async def _retract_ring_notification(hass, instance, unlocked: bool) -> None:
    """Wake every phone briefly so it can take down the ring's notification.

    A silent ``doorbell_resolved`` push: a phone that never opened the app
    still stops showing "someone is at the door" for hours.

    Sent per device rather than through ``push_notifier``, which is addressed to
    one account: a ring is announced to the household, so its retraction has to
    reach the same phones.

    Best effort. A phone that stays asleep sweeps the ring away the next time it
    comes forward instead.
    """
    from . import relay_client as frelay  # noqa: PLC0415

    if not frelay.available(hass):
        return

    from . import snapshot_access as fsnap  # noqa: PLC0415

    # A slug is the doorbell's name: a phone in two homes has to know whose.
    home = await fsnap.async_push_home_fields(hass)
    tokens = hass.data.get(DOMAIN, {}).get("push_tokens", {}) or {}
    seen: set[str] = set()
    for row in tokens.values():
        if not isinstance(row, dict) or row.get("logged_out"):
            continue
        install = str(row.get("device_id") or "").strip()
        if not install or install in seen or not frelay.device_ready(row):
            continue
        seen.add(install)
        try:
            # Android too: renderDataOnlyPush already clears a ring on
            # doorbell_resolved, so the same silent push serves both.
            await frelay.async_send(
                hass,
                row,
                "",
                "",
                {
                    "silent": True,
                    "push": {"content-available": 1},
                    "doorbell_resolved": instance.slug,
                    "unlocked": unlocked,
                    **home,
                },
                kind="background",
                urgency="high",
                ttl=120,
            )
        except Exception:  # noqa: BLE001 - the sweep on resume is the fallback
            _LOGGER.debug(
                "Finest doorbell: could not retract one card", exc_info=True
            )


# --- The ring ----------------------------------------------------------------


#: Source recorded for a ring the panel staged rather than a caller pressing
#: the button. Kept distinct so a test never looks like real traffic in the
#: history, and so "it has never actually rung" stays a readable answer.
RING_SOURCE_TEST = "test"


def _observed_ring(hass, instance, now, *, force: bool = False) -> tuple[Any, Any]:
    """The (state, event_type) pair to judge, per trigger source."""
    if force:
        # A staged ring has no entity behind it, and must not be mistaken for
        # the replay of one: the current instant is an identity no earlier ring
        # can have claimed.
        return now.isoformat(), db.RING_EVENT_TYPE

    if instance.trigger_source == db.TRIGGER_WEBHOOK:
        # A POST is the event. There is no entity to read and nothing to
        # replay, so the arrival time is its identity.
        return now.isoformat(), db.RING_EVENT_TYPE

    state = hass.states.get(instance.event_entity_id)
    if state is None:
        return None, None
    return state.state, state.attributes.get("event_type")


async def async_handle_ring(
    hass,
    instance,
    *,
    force: bool = False,
    skip_unlock: bool = False,
    source: str = "",
) -> str:
    """Answer one ring. Returns the outcome, for logging and tests.

    ``force`` stages a ring that no caller pressed, for the panel's test
    button; ``skip_unlock`` runs every surface but leaves the door shut, which
    is what makes that button safe to press. Both default off, so the path a
    real ring takes is the one everything else exercises.
    """
    state = state_for(hass, instance.slug)
    policy = db.DoorbellPolicy(instance.settings, state)
    now = dt_util.now()

    await _drop_arm_its_setter_may_no_longer_keep(hass, instance, policy, now)
    observed_state, event_type = _observed_ring(hass, instance, now, force=force)
    decision = policy.decide(
        now=now, new_state=observed_state, event_type=event_type
    )

    record = db.RingRecord(
        at=now.isoformat(),
        source=source or instance.trigger_source,
        state="" if observed_state is None else str(observed_state),
        event_type="" if event_type is None else str(event_type),
        outcome=decision.outcome,
        reason=decision.reason,
    )
    # Written even when the ring is ignored, and *especially* then: a doorbell
    # that power-cycles produces a stream of replays, and "ignored -- not a new
    # ring" twenty times over is the diagnosis rather than the noise.
    state.record_ring(record)

    if decision.outcome == db.OUTCOME_IGNORED:
        _LOGGER.debug(
            "Finest doorbell %s: ignoring (%s)", instance.slug, decision.reason
        )
        await _persist(hass)
        return decision.outcome

    # Persist before doing anything slow. A crash between here and the unlock
    # must not leave the ring replayable.
    await _persist(hass)

    if decision.outcome == db.OUTCOME_SILENT:
        return decision.outcome

    # Issued per ring and quoted back by whatever asks to unlock. See
    # DoorbellState.last_ring_id: it is what stops a notification from one home
    # opening a same-named door on another.
    ring_id = secrets.token_urlsafe(12)
    record = _amend_ring(state, record, ring_id=ring_id)

    copy_ = instance.messages(getattr(hass.config, "language", None))
    snapshot_token, snapshot_status = await async_capture_snapshot_result(
        hass, instance.camera_entity_id, instance.settings.snapshot_timeout_seconds
    )
    record = _amend_ring(state, record, snapshot=snapshot_status)
    if snapshot_token:
        # Kept for the history ("who rang on Tuesday?"); the in-memory copy
        # behind the push's URL is gone in five minutes.
        from . import ring_snapshots as fringsnap  # noqa: PLC0415

        kept = get_snapshot(hass, snapshot_token)
        if kept is not None and await fringsnap.async_save(
            hass, instance.slug, ring_id, kept.content
        ):
            record = _amend_ring(state, record, has_picture=True)

    # Only now, when phones hear of it: while the picture was taken, somebody
    # answering the ring before this one was refused for quoting its id.
    state.last_ring_id = ring_id
    hass.bus.async_fire(
        EVENT_DOORBELL_RING,
        {
            "slug": instance.slug,
            "name": instance.name,
            "outcome": decision.outcome,
            "camera_entity_id": instance.camera_entity_id,
            "snapshot_token": snapshot_token,
            "snapshot_path": snapshot_path(snapshot_token) if snapshot_token else "",
            "confirm_window_seconds": instance.settings.confirm_window_seconds,
            "automation_entity_id": instance.automation_entity_id,
            "ring_id": ring_id,
        },
    )

    unlocked = False
    if decision.unlocks_immediately:
        # The one notification a household may genuinely not want: the door
        # opened without anyone being asked, and this is the record of it. The
        # ring that *asks* is never optional — see DoorbellPolicy.decide.
        if instance.settings.notify_on_auto_unlock:
            await _notify(
                hass,
                instance,
                message=copy_["auto_unlocked"],
                # Passive: the door is already open, so this is a record of
                # what happened rather than something anyone must act on.
                interruption_level="passive",
                snapshot_token=snapshot_token,
                awaiting_answer=False,
                ring_id=ring_id,
                outcome=decision.outcome,
                inline=True,
            )
            record = _amend_ring(state, record, notified=True)
        if not skip_unlock:
            unlocked = await _unlock_and_verify(
                hass, instance, policy, now, spend=True
            )
    else:
        await _notify(
            hass,
            instance,
            message=copy_["ring"],
            interruption_level="time-sensitive",
            snapshot_token=snapshot_token,
            awaiting_answer=True,
            ring_id=ring_id,
            outcome=decision.outcome,
        )
        record = _amend_ring(state, record, notified=True)
        confirmed = await _wait_for_confirmation(
            hass, instance.slug, instance.settings.confirm_window_seconds
        )
        answered_by = _answered_by(hass).pop(instance.slug, "")
        if confirmed and not skip_unlock:
            opened_at = dt_util.now()
            unlocked = await _unlock_and_verify(
                hass,
                instance,
                policy,
                opened_at,
                # Someone looked and said yes. That is not the house admitting a
                # caller unattended, so it does not spend the day's allowance.
                spend=False,
            )
            if unlocked:
                record = _amend_ring(
                    state,
                    record,
                    opened_by=answered_by,
                    opened_at=opened_at.isoformat(),
                )

    hass.bus.async_fire(
        EVENT_DOORBELL_RESOLVED,
        {
            "slug": instance.slug,
            "outcome": decision.outcome,
            "unlocked": unlocked,
        },
    )
    if not decision.unlocks_immediately:
        # Only rings that asked someone to answer need one taken down.
        await _retract_ring_notification(hass, instance, unlocked)
    _amend_ring(state, record, unlocked=unlocked)
    await _persist(hass)
    return decision.outcome


def _amend_ring_by_id(state, ring_id: str, **changes) -> None:
    """Amend the history entry for ``ring_id``, wherever it now sits."""
    if not ring_id:
        return
    for index, existing in enumerate(state.recent_rings):
        if existing.ring_id == ring_id:
            state.recent_rings[index] = dataclass_replace(existing, **changes)
            return


def _amend_ring(state, record, **changes) -> db.RingRecord:
    """Update the history entry for a ring still in progress.

    The record is written when the ring is classified rather than when it
    finishes, so that a ring nobody answers -- which can sit open for ten
    minutes -- is visible while it is happening. Amending in place keeps that
    without writing the same ring twice.
    """
    updated = dataclass_replace(record, **changes)
    if state.recent_rings and state.recent_rings[0] is record:
        state.recent_rings[0] = updated
    return updated


async def _unlock_and_verify(hass, instance, policy, now, *, spend: bool) -> bool:
    """Fire the unlock. True if it ran — not whether anyone then walked in.

    These are two questions and they were one answer, wrongly. Whether the lock
    released is a fact about the unlock; whether the door swung within five
    seconds is a fact about the visitor, who may still be reaching for it. A
    person who has just slid to open was being told "could not open" about a
    door that had in fact opened for them, after a five-second wait for the
    contact — the wait itself reading as a hang.

    So the contact keeps the job it exists for, deciding whether the day's
    allowance was spent, and does it in the background where nobody is waiting
    on it.
    """
    try:
        await async_unlock(hass, instance.unlock_entity_id)
    except ValueError as exc:
        # Re-validated at call time, not just on save: a target stored before
        # this list was tightened must stop working, not keep working.
        _LOGGER.error("Finest doorbell %s: could not unlock: %s", instance.slug, exc)
        return False
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Finest doorbell %s: could not unlock", instance.slug)
        return False

    # Recorded now, whatever the visitor does next. Waiting for the door first
    # left "let the next visitor in" on when they took longer than the few
    # seconds it waits, and the next person who rang was let in too (INTF-4).
    was_armed = policy.is_pre_armed(now)
    policy.record_unlock(now, spend_allowance=spend)
    if was_armed:
        _announce_arm_changed(hass, instance.slug)
    if (
        spend
        and instance.door_contact_entity_id
        and instance.settings.door_open_timeout_seconds > 0
    ):
        hass.async_create_task(_async_give_back_unless_opened(hass, instance, policy, now))
    return True


#: How long the door has to open before the day's allowance is given back. Much
#: longer than the lock stays released: the question is whether they came in.
DOOR_USED_SECONDS = 60


async def _async_give_back_unless_opened(hass, instance, policy, now) -> None:
    """Give the day's allowance back if nobody walked in. Never raises.

    Runs detached: the household has already been told the lock released, and
    a gate that nobody walked through should not cost them a slot.
    """
    try:
        opened = await async_wait_for_door(
            hass,
            instance.door_contact_entity_id,
            max(instance.settings.door_open_timeout_seconds, DOOR_USED_SECONDS),
        )
        if opened:
            return
        policy.give_back_unlock(now)
        await _persist(hass)
    except Exception:  # noqa: BLE001
        _LOGGER.exception(
            "Finest doorbell %s: could not record the unlock", instance.slug
        )


# --- Arming ------------------------------------------------------------------


async def _drop_arm_its_setter_may_no_longer_keep(hass, instance, policy, now) -> bool:
    """Clear an arm whose setter may no longer open this door (SEC-61).

    "Let the next visitor in" was a bare flag: nobody's, with no deadline when
    armed "until used". A guest with the door on their list armed it, their
    access ended, and weeks later the door still opened by itself for whoever
    rang next. The arm now names who set it, and it stands only while that
    person could arm it again now: the same gate as arming
    (``_doorbell_unlock_allowed``: the door on their list, not paused, ended
    or expired, not read-only in Home Assistant, the login still there). The
    ring is then asked like any other. An arm nobody set is left alone.
    """
    armer = str(getattr(policy.state, "pre_armed_by_user_id", "") or "").strip()
    if not armer or not policy.is_pre_armed(now):
        return False
    allowed = False
    try:
        from .ws_system_automations import _doorbell_unlock_allowed  # noqa: PLC0415

        user = await hass.auth.async_get_user(armer)
        allowed = (
            user is not None
            and bool(getattr(user, "is_active", True))
            and await _doorbell_unlock_allowed(hass, user, instance)
        )
    except Exception:  # noqa: BLE001 - cannot tell: the door stays shut and someone is asked
        _LOGGER.exception(
            "Finest: could not check who armed the %s doorbell, so this ring is asked",
            instance.slug,
        )
    if allowed:
        return False
    policy.disarm()
    await _persist(hass)
    _announce_arm_changed(hass, instance.slug)
    _LOGGER.warning(
        "Finest: \"let the next visitor in\" on the %s doorbell was cleared: the "
        "person who set it may no longer open that door",
        instance.slug,
    )
    return True


async def async_arm(
    hass,
    instance,
    armed: bool,
    seconds: int | None = None,
    *,
    until_used: bool = False,
    armed_by_user_id: str = "",
):
    """Arm or clear "let the next visitor in". Returns when it lapses.

    None when cleared, and also when armed ``until_used`` — that arm has no
    deadline to return.
    """
    policy = db.DoorbellPolicy(instance.settings, state_for(hass, instance.slug))
    until = (
        policy.arm(
            dt_util.now(),
            seconds,
            until_used=until_used,
            armed_by_user_id=armed_by_user_id,
        )
        if armed
        else None
    )
    if not armed:
        policy.disarm()
    await _persist(hass)
    # Told, not assumed. The switch entity is what the app's toggle reads, and
    # it can only see the arms it made itself — a change through the WebSocket
    # command left it publishing "off" over a door that was armed.
    _announce_arm_changed(hass, instance.slug)
    return until


def _announce_arm_changed(hass, slug: str) -> None:
    """Tell the pre-arm switch to re-read the arm."""
    from homeassistant.helpers.dispatcher import (  # noqa: PLC0415
        async_dispatcher_send,
    )

    async_dispatcher_send(hass, db.SIGNAL_DOORBELL_ARM_CHANGED, slug)


# --- Diagnostics -------------------------------------------------------------
#
# Everything above is the doorbell working. This is the doorbell explaining
# itself, which is a separate job and the one that matters during an install:
# a doorbell whose event entity reports the wrong type, a home where no phone
# is set up for notifications, and a webhook nobody has pointed anything at
# all fail the same silent way.


def push_surface_counts(hass) -> dict[str, Any]:
    """How many phones this home could reach, by surface.

    Not per-ring -- this is a property of the home.
    """
    tokens = hass.data.get(DOMAIN, {}).get("push_tokens", {}) or {}
    apns: set[str] = set()
    for row in tokens.values():
        if not isinstance(row, dict):
            continue
        token = str(row.get("apns_token") or "").strip()
        if token:
            apns.add(token)
    return {"devices": len(apns)}


def _last_webhook_at(state: db.DoorbellState) -> str:
    """When something last posted to this doorbell's webhook.

    Derived from the ring history rather than tracked separately: a POST is
    only ever observed by handling it, so the record of handling one *is* the
    record of receiving one.
    """
    for record in state.recent_rings:
        if record.source == db.TRIGGER_WEBHOOK:
            return record.at
    return ""


def collect_doorbell_status(hass, instance) -> dict[str, Any]:
    """Everything the panel needs to say whether this doorbell works.

    Never raises: a diagnostic that fails is worse than useless, because it
    reads as the thing it was meant to diagnose.
    """
    try:
        state = state_for(hass, instance.slug)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Finest doorbell: no state to report", exc_info=True)
        state = db.DoorbellState()

    entity_state = None
    event_type = None
    event_types: Any = None
    if instance.event_entity_id:
        try:
            found = hass.states.get(instance.event_entity_id)
        except Exception:  # noqa: BLE001
            found = None
        if found is not None:
            entity_state = found.state
            attributes = getattr(found, "attributes", {}) or {}
            event_type = attributes.get("event_type")
            event_types = attributes.get("event_types")

    trigger = db.evaluate_trigger(
        trigger_source=instance.trigger_source,
        event_entity_id=instance.event_entity_id,
        state=entity_state,
        event_type=event_type,
        event_types=event_types,
        webhook_id=instance.webhook_id,
        last_webhook_at=_last_webhook_at(state),
    )

    now = dt_util.now()
    policy = db.DoorbellPolicy(instance.settings, state)
    return {
        "slug": instance.slug,
        "name": instance.name,
        "trigger": trigger,
        "webhook_path": (
            f"/api/webhook/{instance.webhook_id}" if instance.webhook_id else ""
        ),
        "recent_rings": [
            record.as_dict()
            for record in state.recent_rings[: db.DIAGNOSTIC_RING_COUNT]
        ],
        "pre_armed_until": (
            state.pre_armed_until.isoformat() if state.pre_armed_until else None
        ),
        "pre_armed_until_used": state.pre_armed_until_used,
        "unlocks_today": policy.unlocks_today(now),
        "allowance_remaining": policy.allowance_remaining(now),
        "camera_entity_id": instance.camera_entity_id,
        "unlock_entity_id": instance.unlock_entity_id,
        "door_contact_entity_id": instance.door_contact_entity_id,
        "surfaces": push_surface_counts(hass),
    }
