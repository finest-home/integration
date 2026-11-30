"""Per-home TTS settings.

Shaped like ``voice_settings.py``: a block on the ``__global__`` entry with a
normalizer that makes every read total, so callers never reason about partial
or legacy payloads.

Deliberately only two fields. Everything that decides how a voice *sounds* --
the vendor, the model, the tuning -- lives in the cloud catalogue, because a
voice or model being retired must be one operator edit rather than an update to
every appliance in the fleet. A home stores only which catalogue entry it wants,
and an id it no longer recognises falls back to the fleet default rather than
going silent.
"""

from __future__ import annotations

from . import config_storage as fcfg

CONF_TTS_ENABLED = "tts_enabled"
CONF_TTS_VOICE = "tts_voice"

CONF_TTS_SETTINGS = "tts_settings"
_DOMAIN = "finest_app"


def default_tts_options() -> dict:
    """On, with no voice chosen -- meaning the fleet default.

    Enabled by default because selecting this engine is already the deliberate
    act: it only speaks once an operator has picked "Finest" as the pipeline's
    text-to-speech, and the cloud side answers 503 until a key and a catalogue
    exist. An extra flag on top of that, with no control to flip it, was purely
    a way to make a correctly configured home fail with "speech is turned off".

    The field stays so a panel control can disable it per home later.
    """
    return {
        CONF_TTS_ENABLED: True,
        CONF_TTS_VOICE: "",
    }


def normalize_tts_options(raw: dict | None) -> dict:
    """Coerce any stored payload into a complete settings block."""
    base = default_tts_options()
    if not isinstance(raw, dict):
        return base
    base[CONF_TTS_ENABLED] = bool(raw.get(CONF_TTS_ENABLED, base[CONF_TTS_ENABLED]))
    # Kept as-is even when unknown to this build: the catalogue lives in the
    # cloud and changes independently, so rewriting an id we happen not to
    # recognise would discard the integrator's choice. The service falls back
    # to the fleet default for an id it cannot resolve.
    base[CONF_TTS_VOICE] = str(raw.get(CONF_TTS_VOICE) or "").strip()
    return base


async def get_from_global(hass) -> dict:
    store = fcfg.get_store(hass, _DOMAIN, fcfg.STORAGE_KEY_CONFIG)
    raw = await store.async_load()
    global_entry = fcfg.get_global_entry(raw if isinstance(raw, dict) else {})
    stored = global_entry.get(CONF_TTS_SETTINGS)
    return dict(stored) if isinstance(stored, dict) else {}


async def set_on_global(hass, data: dict) -> None:
    store = fcfg.get_store(hass, _DOMAIN, fcfg.STORAGE_KEY_CONFIG)
    raw = await store.async_load()
    if not isinstance(raw, dict):
        raw = {}
    global_entry = fcfg.get_global_entry(raw)
    global_entry[CONF_TTS_SETTINGS] = data if isinstance(data, dict) else {}
    await fcfg.save_global_only(hass, _DOMAIN, global_entry)


def public_view(options: dict | None) -> dict:
    norm = normalize_tts_options(options)
    return {
        CONF_TTS_ENABLED: norm[CONF_TTS_ENABLED],
        CONF_TTS_VOICE: norm[CONF_TTS_VOICE],
    }
