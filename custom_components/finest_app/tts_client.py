"""HTTP client for the Finest TTS service.

Reuses the home token the integration already holds for the Finest cloud, so
enabling speech needs no new credential. The vendor key never reaches the
appliance -- that is the whole reason synthesis is proxied.
"""

from __future__ import annotations

import logging
from typing import AsyncIterator

import aiohttp
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import stats_settings as fstats

_LOGGER = logging.getLogger(__name__)

#: One notch under the app's 25 s fetch deadline, so a slow vendor surfaces as
#: a named error the pipeline can report rather than the client giving up first.
SYNTH_TIMEOUT = 20

#: Voices change rarely and the catalogue is only used to render a picker.
VOICES_TIMEOUT = 10


class TtsUnavailable(Exception):
    """Synthesis could not be performed. Carries a message worth showing."""


def _endpoint(options: dict, path: str) -> tuple[str, str]:
    """Return (url, token), or raise if the home is not enrolled."""
    norm = fstats.normalize_stats_options(options)
    base = norm[fstats.CONF_STATS_BACKEND_URL].rstrip("/")
    token = norm[fstats.CONF_STATS_HOME_TOKEN]
    if not base or not token:
        # Same enrolment that backs heartbeats; if that is missing the home has
        # never been connected, which is a setup problem rather than an outage.
        raise TtsUnavailable("This home is not connected to Finest yet.")
    return f"{base}{path}", token


async def async_list_voices(hass, options: dict) -> list[dict]:
    """Voices offered to this home. Never raises -- an empty list is a usable
    answer for a picker, and the reason is already in the log."""
    try:
        url, token = _endpoint(options, "/api/v1/tts/voices")
    except TtsUnavailable:
        return []
    session = async_get_clientsession(hass)
    try:
        async with session.get(
            url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=aiohttp.ClientTimeout(total=VOICES_TIMEOUT),
        ) as resp:
            if resp.status != 200:
                _LOGGER.warning("Finest speech: could not get the list of voices")
                _LOGGER.debug("Finest TTS: voices returned %s", resp.status)
                return []
            body = await resp.json()
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Finest speech: could not get the list of voices: %s", err)
        return []
    voices = body.get("voices")
    return [v for v in voices if isinstance(v, dict)] if isinstance(voices, list) else []


async def async_synthesize(
    hass,
    options: dict,
    *,
    text: str,
    voice: str,
    audio_format: str,
) -> AsyncIterator[bytes]:
    """Stream synthesised audio.

    Chunks are yielded as they arrive so the caller can begin playback before
    the whole utterance exists.
    """
    url, token = _endpoint(options, "/api/v1/tts/synthesize")
    session = async_get_clientsession(hass)
    payload = {"text": text, "format": audio_format}
    if voice:
        payload["voice"] = voice

    try:
        async with session.post(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=aiohttp.ClientTimeout(total=SYNTH_TIMEOUT),
        ) as resp:
            if resp.status == 401:
                raise TtsUnavailable(
                    "Finest did not recognise this home. Check the home's "
                    "registration in the Finest panel."
                )
            if resp.status == 503:
                # The service is up but cannot synthesise -- no vendor key, or
                # no voice catalogue. Distinguished so the message is actionable.
                raise TtsUnavailable("Finest speech is not configured yet.")
            if resp.status >= 400:
                _LOGGER.debug("Finest speech answered %s", resp.status)
                raise TtsUnavailable(
                    "Finest speech is not available right now. Try again later."
                )
            async for chunk in resp.content.iter_chunked(16 * 1024):
                if chunk:
                    yield chunk
    except TtsUnavailable:
        raise
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Could not reach Finest speech: %s", err)
        raise TtsUnavailable(
            "Could not reach Finest speech. Check the internet connection."
        ) from err
