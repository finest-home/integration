"""Registry of voice backends, and one way to ask whether one can run.

Adding a backend means adding a descriptor here and a settings module of its
own. Nothing else moves: the global block (``voice_settings.py``) stores only
*which* provider is selected, the websocket surface (``ws_voice.py``) is
provider-neutral, and the app branches on ``transport`` rather than on a
provider name it has to be taught.

Every availability answer is ``{"available": bool, "reason": str}`` drawn from
one shared vocabulary. That vocabulary is a contract with the app, which turns
each reason into a sentence naming the fix -- so a new backend that invents its
own reason string gets a generic "unavailable" in the UI. Reuse these, or add to
both sides together.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import HomeAssistant

from . import voice_settings as fvoice

_LOGGER = logging.getLogger(__name__)

#: How the app reaches this backend. The app has one client per transport, not
#: one per provider, which is what keeps a second add-on-based backend from
#: needing any app change at all.
TRANSPORT_ASSIST_PIPELINE = "assist_pipeline"

# --- reason vocabulary, shared with app/lib/services/voice_status.dart --------
REASON_OK = ""
REASON_DISABLED = "disabled"
REASON_NO_PROVIDER = "no_provider"
REASON_UNKNOWN_PROVIDER = "unknown_provider"
REASON_PIPELINE_UNAVAILABLE = "pipeline_unavailable"

#: Pipelines exist, but the integrator's allowlist admits none of them --
#: either every box was unticked, or the ones that were ticked are gone.
#: Distinct from pipeline_unavailable: nothing is missing from Home Assistant,
#: so the fix is in this panel rather than in the Assist configuration.
REASON_PIPELINE_NOT_ALLOWED = "pipeline_not_allowed"
REASON_STT_UNAVAILABLE = "stt_unavailable"

#: Voice is on for the home, but not for this person: an owner has not given
#: them the ``voice`` permission (``permissions.py``). Per connection user, so
#: it never comes from a provider probe and the panel never shows it for one.
#: Sent with ``enabled`` false, so an app that predates the reason simply
#: hides the microphone instead of offering one that is refused.
REASON_NOT_ALLOWED_FOR_YOU = "not_allowed_for_you"


def describe_pipeline(pipeline: Any) -> dict[str, Any]:
    """One Assist pipeline, flattened to the shape both UIs render.

    Read through ``getattr`` rather than by attribute: the pipeline dataclass
    gains fields between Home Assistant releases, and an appliance pinned to an
    older core must still answer this command.
    """
    return {
        "id": str(getattr(pipeline, "id", "") or ""),
        "name": str(getattr(pipeline, "name", "") or ""),
        "language": str(getattr(pipeline, "language", "") or ""),
        "stt_engine": str(getattr(pipeline, "stt_engine", "") or ""),
        "tts_engine": str(getattr(pipeline, "tts_engine", "") or ""),
        "conversation_engine": str(getattr(pipeline, "conversation_engine", "") or ""),
    }


async def async_assist_pipelines(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Every Assist pipeline this home has, unfiltered. Never raises.

    The allowlist is applied by callers, not here: the settings panel has to
    show the pipelines an integrator has *not* ticked, or there would be no way
    to tick them.
    """
    if "assist_pipeline" not in getattr(hass.config, "components", set()):
        return []
    try:
        # Imported lazily: assist_pipeline is not a manifest dependency, and on
        # an install without it this module must still load.
        from homeassistant.components.assist_pipeline import (  # noqa: PLC0415
            async_get_pipelines,
        )

        pipelines = list(async_get_pipelines(hass) or [])
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Assist pipeline probe failed: %s", err)
        return []
    described = [describe_pipeline(p) for p in pipelines]
    return [p for p in described if p["id"]]


def visible_pipeline_ids(
    pipelines: list[dict[str, Any]], allowed: Any
) -> list[str] | None:
    """Resolve the integrator's allowlist against the pipelines that exist.

    Returns the ids the app may show, in the order the integrator put them, or
    None when no allowlist has ever been configured and every pipeline is
    therefore allowed.

    An empty *list* is a real answer, not a missing one: the integrator allows
    nothing, so the app offers nothing. It is reached two ways -- every box
    unticked, or every ticked pipeline since deleted -- and neither is quietly
    widened back to "all of them". An allowlist that stops meaning what it says
    the moment a pipeline is removed is not an allowlist; the household is told
    voice cannot run and the integrator is told which panel to fix it in.
    """
    allow = fvoice.normalize_pipeline_ids(allowed)
    if allow is None:
        return None
    existing = {str(p.get("id") or "") for p in pipelines}
    return [pid for pid in allow if pid in existing]


def _pipelines_in_scope(
    pipelines: list[dict[str, Any]], allowed: Any
) -> list[dict[str, Any]]:
    """The pipelines the app would actually be offered. May be empty."""
    visible = visible_pipeline_ids(pipelines, allowed)
    if visible is None:
        return list(pipelines)
    allowed_ids = set(visible)
    return [p for p in pipelines if str(p.get("id") or "") in allowed_ids]


async def _assist_pipeline_availability(hass: HomeAssistant) -> dict[str, Any]:
    """Usable only if a pipeline exists *and* it has a speech-to-text engine.

    The STT engine is the part that fails on an appliance: Home Assistant always
    has a pipeline, and it will happily be selected, but a sealed box ships no
    Whisper add-on so the pipeline has nothing to transcribe with. Reporting
    that here is what lets the app say "no speech-to-text engine" up front
    instead of opening a microphone and failing mid-turn.

    Judged over the *allowed* pipelines only. An integrator who narrowed the
    home to its Serbian pipeline has to be told when that one cannot transcribe,
    even while an English pipeline nobody can reach still could -- and told
    something different again when the allowlist admits no pipeline at all.
    """
    if "assist_pipeline" not in getattr(hass.config, "components", set()):
        return {"available": False, "reason": REASON_PIPELINE_UNAVAILABLE, "endpoint": None}

    pipelines = await async_assist_pipelines(hass)
    if not pipelines:
        return {"available": False, "reason": REASON_PIPELINE_UNAVAILABLE, "endpoint": None}

    options = await fvoice.get_from_global(hass)
    norm = fvoice.normalize_voice_options(options)
    in_scope = _pipelines_in_scope(pipelines, norm[fvoice.CONF_VOICE_PIPELINES])

    if not in_scope:
        return {
            "available": False,
            "reason": REASON_PIPELINE_NOT_ALLOWED,
            "endpoint": None,
        }
    if not any(p.get("stt_engine") for p in in_scope):
        return {"available": False, "reason": REASON_STT_UNAVAILABLE, "endpoint": None}

    return {"available": True, "reason": REASON_OK, "endpoint": {}}


#: id -> descriptor. ``name`` is a stable English label for the settings panel;
#: the app localises from the id, so renaming one here is cosmetic.
PROVIDERS: dict[str, dict[str, Any]] = {
    fvoice.PROVIDER_ASSIST_PIPELINE: {
        "id": fvoice.PROVIDER_ASSIST_PIPELINE,
        "name": "Home Assistant Assist",
        "transport": TRANSPORT_ASSIST_PIPELINE,
        "availability": _assist_pipeline_availability,
    },
}


def provider_ids() -> tuple[str, ...]:
    return tuple(PROVIDERS)


def describe(provider_id: str) -> dict[str, Any] | None:
    """Static description of a provider, without probing it."""
    entry = PROVIDERS.get(str(provider_id or "").strip())
    if not entry:
        return None
    return {"id": entry["id"], "name": entry["name"], "transport": entry["transport"]}


async def async_provider_availability(
    hass: HomeAssistant, provider_id: str
) -> dict[str, Any]:
    """Probe one provider. Never raises -- a broken probe is an unavailable one."""
    entry = PROVIDERS.get(str(provider_id or "").strip())
    if not entry:
        return {"available": False, "reason": REASON_UNKNOWN_PROVIDER, "endpoint": None}
    try:
        return await entry["availability"](hass)
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Voice provider %s probe failed: %s", provider_id, err)
        return {"available": False, "reason": REASON_UNKNOWN_PROVIDER, "endpoint": None}


async def async_voice_status(hass: HomeAssistant) -> dict[str, Any]:
    """The whole answer the app needs, in one round trip.

    Deliberately total: ``enabled``, ``provider`` and ``available`` are always
    present, so the app can cache this and render synchronously without a
    second probe. The selected provider is probed; the others are only
    described, because probing every backend on every connect would mean a
    Supervisor round trip per provider for information nothing is about to use.

    No fallback is computed here or anywhere else. If the selected provider
    cannot run, ``available`` is false and ``reason`` says which part is
    missing, and it stays that way until someone fixes it.
    """
    options = await fvoice.get_from_global(hass)
    norm = fvoice.normalize_voice_options(options)
    enabled = norm[fvoice.CONF_VOICE_ENABLED]
    provider_id = norm[fvoice.CONF_VOICE_PROVIDER]

    status: dict[str, Any] = {
        "enabled": enabled,
        "provider": provider_id,
        "transport": "",
        "available": False,
        "reason": REASON_DISABLED,
        "endpoint": None,
        "providers": [
            {**describe(pid), "selected": pid == provider_id} for pid in provider_ids()
        ],
        # Ids the app may show and run, in the integrator's order. Null means
        # no allowlist was ever configured, so every pipeline is allowed; an
        # empty list means the integrator allows none -- see
        # [visible_pipeline_ids]. Only ever populated for the Assist pipeline
        # backend.
        "allowed_pipelines": None,
    }

    if not enabled:
        return status
    if not provider_id:
        status["reason"] = REASON_NO_PROVIDER
        return status

    described = describe(provider_id)
    if described is None:
        status["reason"] = REASON_UNKNOWN_PROVIDER
        return status
    status["transport"] = described["transport"]

    probe = await async_provider_availability(hass, provider_id)
    status["available"] = bool(probe.get("available"))
    status["reason"] = str(probe.get("reason") or REASON_OK)
    status["endpoint"] = probe.get("endpoint")

    if described["transport"] == TRANSPORT_ASSIST_PIPELINE:
        # Resolved against what exists rather than sent raw: the app would
        # otherwise have to re-derive "this allowlisted pipeline was deleted",
        # and the two sides could disagree about whether the home is
        # restricted at all.
        status["allowed_pipelines"] = visible_pipeline_ids(
            await async_assist_pipelines(hass),
            norm[fvoice.CONF_VOICE_PIPELINES],
        )
    return status


def apply_member_permission(status: dict[str, Any], allowed: bool) -> dict[str, Any]:
    """Narrow the home's answer to one person's.

    ``allowed_for_you`` is always present on a home that knows the ``voice``
    permission. A person without it gets ``enabled``/``available`` false and
    :data:`REASON_NOT_ALLOWED_FOR_YOU`, unless voice is off for the whole home
    -- then the home-wide reason stays, because that is the one an owner has
    to fix first. Everything else (provider, pipelines) is left as it is: none
    of it is secret, and the app needs nothing more to hide the microphone.
    """
    out = dict(status)
    out["allowed_for_you"] = bool(allowed)
    if allowed or not out.get("enabled"):
        return out
    out["enabled"] = False
    out["available"] = False
    out["reason"] = REASON_NOT_ALLOWED_FOR_YOU
    out["endpoint"] = None
    return out
