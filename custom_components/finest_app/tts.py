"""Finest cloud text-to-speech.

The integration's first entity platform. Registered as a normal Home Assistant
TTS engine, so it works everywhere HA speaks -- Assist pipelines, ``tts.speak``
from an automation, media players -- rather than only inside the Finest app.

Streaming matters here. Only three TTS integrations in Home Assistant implement
streaming input; every other one waits for the whole reply before synthesis can
start, which is exactly the delay this is meant to remove. Implementing
``async_stream_tts_audio`` means audio begins reaching the client while the
agent is still producing text.
"""

from __future__ import annotations

import logging

from homeassistant.components.tts import (
    ATTR_AUDIO_OUTPUT,
    ATTR_VOICE,
    TextToSpeechEntity,
    TtsAudioType,
    TTSAudioRequest,
    TTSAudioResponse,
    Voice,
)
from datetime import timedelta

from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import cloud_services as fcloud
from . import tts_client as ftts
from . import tts_settings as ftts_settings
from . import stats_settings as fstats

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"

#: What the service is asked for by default. mp3 because it is what the app
#: plays and what HA's tts_proxy serves without transcoding.
DEFAULT_FORMAT = "mp3_44100_128"
DEFAULT_EXTENSION = "mp3"

#: HA insists an engine declares its languages up front, before any network
#: call. Serbian is the product language; the rest are the neighbours a
#: household might reasonably use. The cloud catalogue is the real authority
#: and a voice carries its own language, so this list only gates which
#: pipelines will offer the engine at all.
SUPPORTED_LANGUAGES = ["sr", "en", "hr", "bs", "sl", "de"]
DEFAULT_LANGUAGE = "sr"

#: How often the catalogue is re-read. Matches the cloud service's own refresh
#: cadence, so a voice added on the Finest side appears here without restarting
#: Home Assistant -- the difference between "works" and "works after a reboot".
VOICE_REFRESH = timedelta(minutes=5)


_ENTITY_KEY = "tts_entity"


async def async_setup_entry(
    hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback
) -> None:
    """Add the engine while the home has hosted voice (cloud_services.py),
    and add or remove it when the account service changes that.

    Until the home has had an answer nothing changes, so a home that cannot
    reach the account service at startup keeps the engine it had."""
    root = hass.data.setdefault(DOMAIN, {})
    unique_id = f"{entry.entry_id}_tts"

    @callback
    def _sync() -> None:
        entity: FinestTtsEntity | None = root.get(_ENTITY_KEY)
        if fcloud.has_service(hass, fcloud.VOICE):
            if entity is None:
                entity = FinestTtsEntity(hass, entry)
                root[_ENTITY_KEY] = entity
                async_add_entities([entity])
            return
        if fcloud.current(hass) is None:
            return
        root.pop(_ENTITY_KEY, None)
        # Removed from the registry, so pipelines and the voice picker do not
        # keep offering an "unavailable" engine the home is not allowed to use;
        # the registry removal also takes the live entity down.
        registry = er.async_get(hass)
        registered = registry.async_get_entity_id("tts", DOMAIN, unique_id)
        if registered:
            hass.async_create_task(_async_announce_removed(hass, registered))
            registry.async_remove(registered)
        elif entity is not None:
            hass.async_create_task(entity.async_remove(force_remove=True))

    _sync()
    entry.async_on_unload(
        async_dispatcher_connect(hass, fcloud.SIGNAL_CLOUD_SERVICES, _sync)
    )

    @callback
    def _forget() -> None:
        root.pop(_ENTITY_KEY, None)

    entry.async_on_unload(_forget)


def pipelines_using(hass: HomeAssistant, engine_id: str) -> list[str]:
    """Names of the Assist pipelines whose voice is ``engine_id``."""
    try:
        from homeassistant.components.assist_pipeline import (  # noqa: PLC0415
            async_get_pipelines,
        )

        return [
            str(p.name)
            for p in async_get_pipelines(hass)
            if getattr(p, "tts_engine", None) == engine_id
        ]
    except Exception:  # noqa: BLE001 - assist_pipeline not loaded
        return []


async def _async_announce_removed(hass: HomeAssistant, engine_id: str) -> None:
    """The home no longer has Finest voice, so the engine is going. Pipelines
    that speak with it are left as they are (Finest does not edit them); the
    owner is told which ones need another voice."""
    from . import ha_changes  # noqa: PLC0415

    names = pipelines_using(hass, engine_id)
    if not names:
        ha_changes.log_entry(
            hass,
            f"Finest removed {engine_id}: this home no longer has Finest voice",
        )
        return
    await ha_changes.async_notice(
        hass,
        ha_changes.NOTICE_TTS_PIPELINES,
        "Finest voice removed",
        f"This home no longer has Finest voice, so Finest removed {engine_id}. "
        "These Assist pipelines used it and now have no voice; choose another one "
        "under Settings › Voice assistants: " + ", ".join(names) + ".",
        details=names,
    )


class FinestTtsEntity(TextToSpeechEntity):
    """Speech synthesised by the Finest cloud service."""

    _attr_has_entity_name = True
    _attr_name = "Finest"

    def __init__(self, hass: HomeAssistant, entry) -> None:
        self.hass = hass
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_tts"
        self._attr_supported_languages = SUPPORTED_LANGUAGES
        self._attr_default_language = DEFAULT_LANGUAGE
        self._voices: list[Voice] | None = None
        self._voice_languages: dict[str, str] = {}

    @property
    def supported_options(self) -> list[str]:
        # Anything read from options must be declared here or Home Assistant
        # rejects the whole request with "Invalid options found".
        return [ATTR_AUDIO_OUTPUT, ATTR_VOICE]

    async def _async_settings(self) -> tuple[dict, dict]:
        """(tts options, stats options) — the second carries URL and token."""
        tts_raw = await ftts_settings.get_from_global(self.hass)
        stats_raw = await fstats.get_from_global(self.hass)
        return ftts_settings.normalize_tts_options(tts_raw), stats_raw

    async def async_added_to_hass(self) -> None:
        """Load the catalogue once, so the getter below can stay synchronous.

        async_get_supported_voices is a @callback in the base class -- returning
        a coroutine from it does not fail loudly, it reaches the websocket layer
        and dies there as "unable to serialize to JSON".
        """
        await super().async_added_to_hass()
        await self._async_load_voices()
        self.async_on_remove(
            async_track_time_interval(
                self.hass, self._async_refresh_voices, VOICE_REFRESH
            )
        )

    async def _async_refresh_voices(self, _now) -> None:
        previous = {v.voice_id for v in self._voices or []}
        await self._async_load_voices()
        if {v.voice_id for v in self._voices or []} != previous:
            # The picker is built from this list, so it has to be told.
            self.async_write_ha_state()

    async def _async_load_voices(self) -> None:
        _, stats = await self._async_settings()
        entries = await ftts.async_list_voices(self.hass, stats)
        self._voices = [
            Voice(voice_id=str(v.get("id")), name=str(v.get("label") or v.get("id")))
            for v in entries
            if v.get("id")
        ]
        self._voice_languages = {
            str(v.get("id")): str(v.get("language") or "") for v in entries
        }

    @callback
    def async_get_supported_voices(self, language: str) -> list[Voice] | None:
        """Voices the cloud catalogue offers, filtered to this language.

        Answered from the cache loaded on add: the catalogue changes when an
        operator edits it, not per request, and a reload picks it up.
        """
        if not self._voices:
            return None
        langs = self._voice_languages
        # A voice with no declared language is offered for every language
        # rather than hidden -- the catalogue is operator-authored and an
        # omitted field should not make a voice disappear.
        return [
            v
            for v in self._voices
            if not langs.get(v.voice_id) or langs.get(v.voice_id) == language
        ]

    def _requested_format(self, options: dict | None) -> tuple[str, str]:
        """Map HA's requested container to what the service should produce."""
        wanted = str((options or {}).get(ATTR_AUDIO_OUTPUT) or "").lower()
        if wanted in ("wav", "raw"):
            # Satellites ask for wav; serving mp3 there is silence, not a
            # wrong-sounding voice, so this has to be honoured.
            return "pcm_16000", "wav"
        return DEFAULT_FORMAT, DEFAULT_EXTENSION

    async def _resolve(self, options: dict | None) -> tuple[dict, str, str, str]:
        tts_opts, stats = await self._async_settings()
        if not tts_opts[ftts_settings.CONF_TTS_ENABLED]:
            # Only reachable once something can actually turn this off; the
            # default is on, because choosing this engine in the pipeline is
            # already the deliberate act.
            raise HomeAssistantError(
                "Finest speech is turned off for this home."
            )
        voice = str((options or {}).get("voice") or "") or tts_opts[
            ftts_settings.CONF_TTS_VOICE
        ]
        audio_format, extension = self._requested_format(options)
        return stats, voice, audio_format, extension

    def async_supports_streaming_input(self) -> bool:
        return True

    async def async_stream_tts_audio(
        self, request: TTSAudioRequest
    ) -> TTSAudioResponse:
        """Stream audio for a message that may still be arriving."""
        stats, voice, audio_format, extension = await self._resolve(request.options)

        async def data_gen():
            # The request body is assembled from the whole message: the service
            # takes complete text today, and streaming the request as well
            # would need full-duplex HTTP through two proxy hops to buy nothing
            # until a streaming conversation agent exists to feed it.
            text = "".join([chunk async for chunk in request.message_gen]).strip()
            if not text:
                return
            try:
                async for chunk in ftts.async_synthesize(
                    self.hass,
                    stats,
                    text=text,
                    voice=voice,
                    audio_format=audio_format,
                ):
                    yield chunk
            except ftts.TtsUnavailable as err:
                # Raised inside the generator so the pipeline reports a tts-*
                # error code, which the app already maps to a named reason.
                raise HomeAssistantError(str(err)) from err

        return TTSAudioResponse(extension, data_gen())

    async def async_get_tts_audio(
        self, message: str, language: str, options: dict | None = None
    ) -> TtsAudioType:
        """Non-streaming fallback, for callers that want the whole clip."""
        stats, voice, audio_format, extension = await self._resolve(options)
        chunks: list[bytes] = []
        try:
            async for chunk in ftts.async_synthesize(
                self.hass, stats, text=message, voice=voice, audio_format=audio_format
            ):
                chunks.append(chunk)
        except ftts.TtsUnavailable as err:
            raise HomeAssistantError(str(err)) from err
        if not chunks:
            raise HomeAssistantError("Finest speech returned no audio.")
        return extension, b"".join(chunks)
