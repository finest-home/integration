"""Provider-neutral websocket surface for voice.

Three commands, and the split of authorization between them is deliberate:

``finest_app/get_voice_status``
    Any signed-in user. This is what decides whether the app shows a microphone
    at all, so residents and guests must be able to ask it. It carries no
    secret -- an on/off flag, a provider id, and a reason string. The answer is
    the *caller's*: a member an owner has not given the ``voice`` permission
    gets ``not_allowed_for_you`` (identity from the session, never a payload).

``finest_app/get_voice_settings`` / ``finest_app/save_voice_settings``
    Manager only, like every other integrator-facing setting. Choosing the
    backend for a household is not a resident's decision.

Provider-specific configuration does not belong here. A backend that needs its
own settings brings its own commands; nothing in this file should grow an
API-key field, and a second backend will not add a command to it.
"""

from __future__ import annotations

import asyncio
import logging

import voluptuous as vol
from homeassistant.components import websocket_api

from . import cloud_services as fcloud
from . import permissions as fperm
from . import stats_settings as fstats
from . import tts_client as ftts
from . import tts_settings as ftts_settings
from . import voice_providers as fproviders
from . import voice_settings as fvoice
from .ws_auth import _authorize_qr_manager

_LOGGER = logging.getLogger(__name__)

#: Fired when the block changes so every connected app refreshes its cached
#: status. Without it a household would keep showing (or hiding) the microphone
#: until the next reconnect.
EVENT_VOICE_SETTINGS_UPDATED = "finest_app_voice_settings_updated"


def notify_member_voice_changed(hass) -> None:
    """Someone's ``voice`` permission changed: every connected app asks
    ``get_voice_status`` again, so the person gains or loses the microphone
    without reconnecting. No username in the event: it reaches every signed-in
    user, and who was changed is none of their business."""
    hass.bus.async_fire(EVENT_VOICE_SETTINGS_UPDATED, {"reason": "member_permissions"})


async def _settings_view(hass) -> dict:
    """Settings plus a probe of *every* provider, for the panel.

    The full sweep is worth its Supervisor round trips here and nowhere else:
    an integrator choosing a backend needs to see which ones can actually run
    before picking one. ``get_voice_status`` probes only the selected provider,
    because that is the only one the app is about to use.
    """
    stored = await fvoice.get_from_global(hass)
    view = fvoice.public_view(stored)

    providers = []
    for provider_id in fproviders.provider_ids():
        described = fproviders.describe(provider_id) or {}
        probe = await fproviders.async_provider_availability(hass, provider_id)
        providers.append(
            {
                **described,
                "available": bool(probe.get("available")),
                "reason": str(probe.get("reason") or ""),
                "selected": provider_id == view[fvoice.CONF_VOICE_PROVIDER],
            }
        )
    view["providers"] = providers

    # Every pipeline the home has, each flagged with whether it is currently
    # allowed. The panel needs the *unticked* ones too, or an integrator could
    # never widen an allowlist they had narrowed.
    #
    # A home that never configured an allowlist reads back as all-ticked, which
    # is both true (everything is allowed) and the state the panel should start
    # from -- unticking from there is how an integrator narrows it.
    pipelines = await fproviders.async_assist_pipelines(hass)
    visible = fproviders.visible_pipeline_ids(
        pipelines, view[fvoice.CONF_VOICE_PIPELINES]
    )
    allowed_ids = None if visible is None else set(visible)
    view["pipelines"] = [
        {
            **pipeline,
            "allowed": allowed_ids is None or pipeline["id"] in allowed_ids,
        }
        for pipeline in pipelines
    ]
    view["finest_voice"] = await _finest_voice_view(hass)
    return view


async def _finest_voice_view(hass) -> dict:
    """Finest voice (the speech engine in tts.py): whether this home has it,
    and the voice it speaks with by default. The catalogue is only asked
    when the home has the service; a home without it gets no network call."""
    has = fcloud.has_service(hass, fcloud.VOICE)
    settings = ftts_settings.public_view(await ftts_settings.get_from_global(hass))
    voices: list[dict] = []
    if has:
        entries = await ftts.async_list_voices(hass, await fstats.get_from_global(hass))
        voices = [
            {
                "id": str(v.get("id")),
                "name": str(v.get("label") or v.get("id")),
                "language": str(v.get("language") or ""),
            }
            for v in entries
            if v.get("id")
        ]
    return {
        "available": has,
        "known": fcloud.current(hass) is not None,
        ftts_settings.CONF_TTS_VOICE: settings[ftts_settings.CONF_TTS_VOICE],
        "voices": voices,
    }


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/get_voice_status",
    }
)
@websocket_api.async_response
async def ws_get_voice_status(hass, connection, msg):
    """Whether voice is on, which backend runs it, and why it cannot.

    Total by construction: the app caches this one payload and renders the
    microphone -- or does not -- without a second round trip.
    """
    try:
        if getattr(connection, "user", None) is None:
            connection.send_error(
                msg["id"], "user_not_found", "You are not signed in."
            )
            return
        status = await fproviders.async_voice_status(hass)
        allowed = await fperm.async_user_allowed(
            hass, connection.user, fperm.PERMISSION_VOICE
        )
        connection.send_result(
            msg["id"], fproviders.apply_member_permission(status, allowed)
        )
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Finest: could not check the voice assistant")
        connection.send_error(
            msg["id"],
            "voice_status_error",
            "Could not check the voice assistant. Try again.",
        )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/subscribe_voice_settings",
    }
)
@websocket_api.async_response
async def ws_subscribe_voice_settings(hass, connection, msg):
    """``finest_app_voice_settings_updated`` for any signed-in user.

    Home Assistant's own ``subscribe_events`` refuses non-admin users every
    event type outside its short allowlist, so a resident's app could never
    hear that voice was switched on or off ("Refusing to allow <user> to
    subscribe to event finest_app_voice_settings_updated" in the log). Same
    shape as ``finest_app/subscribe_dashboard_config``.
    """
    if getattr(connection, "user", None) is None:
        connection.send_error(msg["id"], "user_not_found", "You are not signed in.")
        return

    @websocket_api.callback
    def _forward(event):
        connection.send_message(
            websocket_api.event_message(
                msg["id"],
                {
                    "event_type": EVENT_VOICE_SETTINGS_UPDATED,
                    "data": dict(event.data or {}),
                },
            )
        )

    connection.subscriptions[msg["id"]] = hass.bus.async_listen(
        EVENT_VOICE_SETTINGS_UPDATED, _forward
    )
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/get_voice_settings",
        vol.Required("username"): str,
    }
)
@websocket_api.async_response
async def ws_get_voice_settings(hass, connection, msg):
    """Return the global voice block and what each backend reports."""
    try:
        _, code, err = await _authorize_qr_manager(hass, connection, msg, msg["username"])
        if code:
            connection.send_error(msg["id"], code, err or code)
            return
        connection.send_result(msg["id"], await _settings_view(hass))
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Finest: could not load the voice settings")
        connection.send_error(
            msg["id"],
            "voice_settings_error",
            "Could not load the voice settings. Try again.",
        )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/save_voice_settings",
        vol.Required("username"): str,
        vol.Optional(fvoice.CONF_VOICE_ENABLED): bool,
        vol.Optional(fvoice.CONF_VOICE_PROVIDER): str,
        vol.Optional(fvoice.CONF_VOICE_PIPELINES): [str],
        vol.Optional(ftts_settings.CONF_TTS_VOICE): str,
    }
)
@websocket_api.async_response
async def ws_save_voice_settings(hass, connection, msg):
    """Persist the global voice block.

    An unknown provider id is stored rather than rejected. The registry differs
    between integration versions, and refusing an id this build does not know
    would make a downgrade permanently discard the integrator's choice --
    ``get_voice_status`` reports it as unknown instead, which is recoverable.

    ``voice_pipelines`` follows the same rule for the same reason: ids are
    stored as sent and resolved against Home Assistant at read time, so a
    pipeline that is briefly missing is not permanently unticked. An explicitly
    sent empty list allows *nothing* and voice stops running -- unticking every
    box is a decision, and it is stored as one.
    """
    try:
        _, code, err = await _authorize_qr_manager(hass, connection, msg, msg["username"])
        if code:
            connection.send_error(msg["id"], code, err or code)
            return

        incoming = {
            key: msg[key]
            for key in (
                fvoice.CONF_VOICE_ENABLED,
                fvoice.CONF_VOICE_PROVIDER,
                fvoice.CONF_VOICE_PIPELINES,
            )
            if key in msg
        }
        if ftts_settings.CONF_TTS_VOICE in msg:
            # Finest voice's default voice ("" = Finest's default).
            tts = ftts_settings.normalize_tts_options(await ftts_settings.get_from_global(hass))
            tts[ftts_settings.CONF_TTS_VOICE] = str(msg[ftts_settings.CONF_TTS_VOICE] or "").strip()
            await ftts_settings.set_on_global(hass, tts)
        current = await fvoice.get_from_global(hass)
        merged = fvoice.merge_for_save(current, incoming)
        await fvoice.set_on_global(hass, merged)

        hass.bus.async_fire(
            EVENT_VOICE_SETTINGS_UPDATED,
            {
                fvoice.CONF_VOICE_ENABLED: merged[fvoice.CONF_VOICE_ENABLED],
                fvoice.CONF_VOICE_PROVIDER: merged[fvoice.CONF_VOICE_PROVIDER],
                fvoice.CONF_VOICE_PIPELINES: (
                    None
                    if merged[fvoice.CONF_VOICE_PIPELINES] is None
                    else list(merged[fvoice.CONF_VOICE_PIPELINES])
                ),
            },
        )
        connection.send_result(msg["id"], await _settings_view(hass))
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Finest: could not save the voice settings")
        connection.send_error(
            msg["id"],
            "voice_settings_error",
            "Could not save the voice settings. Try again.",
        )
