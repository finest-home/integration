"""Global voice-assistant settings, independent of any one backend.

Shaped like ``stats_settings.py``: a settings block hanging off the
``__global__`` entry of the shared config store, with a normalizer that makes
every read total so callers never reason about partial or legacy payloads.

Two fields, and the split between them is the point:

``voice_enabled``
    The master switch. The app shows *no* voice affordance at all while this is
    off -- not a disabled mic, not an entry that explains itself when tapped.
    Voice is the one feature that opens a microphone, so an integrator who has
    not turned it on should not have to explain a mic button to a household.

``voice_provider``
    Which backend runs the exchange. Home Assistant Assist is the only one;
    a stored id this build does not know (``gemini`` from before Gemini voice
    was removed, or anything else) reads as Assist, so a home that had another
    backend selected keeps a working microphone instead of a dead one.
    Provider-specific configuration belongs in that provider's own module, so
    adding a backend never edits the global block.

``voice_pipelines``
    Which Assist pipelines the app may show and run. Home Assistant lets a
    household accumulate pipelines freely -- an English default, a Serbian one,
    a scratch copy someone made while testing -- and every one of them used to
    be reachable from the app. This is the integrator's allowlist over that set.

    Three states, and the difference between the last two is the point:

    * ``None`` -- never configured. Every pipeline is allowed, which is what
      homes that predate this field upgrade into.
    * ``[]`` -- configured to allow *nothing*. Voice does not run. Unticking
      every box is a decision, not an empty form, and it is honoured literally.
    * ``[ids]`` -- exactly those, and only while they still exist.

    Only ``PROVIDER_ASSIST_PIPELINE`` reads it.

There is deliberately no runtime fallback. If the selected provider cannot run,
the app says which part is missing rather than quietly running something else
-- a household that silently got a different assistant has no way to discover
that, and neither does the integrator reading a support message.
"""

from __future__ import annotations

from . import config_storage as fcfg

#: No backend chosen yet. Enabling voice without picking one is a configuration
#: state, not an error, and is reported as such rather than guessed at.
PROVIDER_NONE = ""

#: Home Assistant's own Assist pipeline (STT -> agent -> TTS). Needs no add-on,
#: which is what makes it the answer for self-hosted installs -- but it does
#: need an STT engine, and a sealed appliance ships without one.
PROVIDER_ASSIST_PIPELINE = "assist_pipeline"

#: Every provider id this build can run. A stored id outside this set is
#: normalised to ``PROVIDER_ASSIST_PIPELINE`` -- see ``normalize_provider``.
KNOWN_PROVIDERS = (PROVIDER_ASSIST_PIPELINE,)

CONF_VOICE_ENABLED = "voice_enabled"
CONF_VOICE_PROVIDER = "voice_provider"
CONF_VOICE_PIPELINES = "voice_pipelines"

CONF_VOICE_SETTINGS = "voice_settings"
_DOMAIN = "finest_app"


def default_voice_options() -> dict:
    """A complete, safe settings block.

    Off, with nothing selected. Existing homes land here on upgrade and lose
    their voice UI until an integrator turns it on deliberately -- which is the
    intended behaviour, not an oversight: the switch means nothing if shipping
    it silently leaves it on.
    """
    return {
        CONF_VOICE_ENABLED: False,
        CONF_VOICE_PROVIDER: PROVIDER_NONE,
        # None, not []: a home that has never been configured allows every
        # pipeline, while an empty list is an integrator allowing none.
        CONF_VOICE_PIPELINES: None,
    }


def normalize_voice_options(raw: dict | None) -> dict:
    """Coerce any stored payload into a complete settings block."""
    base = default_voice_options()
    if not isinstance(raw, dict):
        return base

    base[CONF_VOICE_ENABLED] = bool(raw.get(CONF_VOICE_ENABLED, base[CONF_VOICE_ENABLED]))
    base[CONF_VOICE_PROVIDER] = normalize_provider(raw.get(CONF_VOICE_PROVIDER))
    base[CONF_VOICE_PIPELINES] = normalize_pipeline_ids(raw.get(CONF_VOICE_PIPELINES))
    return base


def normalize_provider(raw) -> str:
    """Coerce a stored provider id into one this build can run, or none.

    Blank stays ``PROVIDER_NONE``: "nothing chosen yet" is a configuration
    state the app reports as such. Any other id this build does not know --
    ``gemini``, stored by integrations that still shipped Gemini voice, or a
    backend from some other version -- becomes Home Assistant Assist, the one
    backend every install has. Keeping the dead id would leave the home with
    voice switched on and an assistant that can never run.
    """
    value = str(raw or "").strip()
    if not value:
        return PROVIDER_NONE
    if value in KNOWN_PROVIDERS:
        return value
    return PROVIDER_ASSIST_PIPELINE


def normalize_pipeline_ids(raw) -> list[str] | None:
    """Coerce a stored allowlist into a clean, ordered list of ids, or None.

    None means *never configured*, and is what anything that is not a list
    becomes -- an absent key, a legacy block, a payload of the wrong shape.
    A list stays a list even when it empties out, because an integrator who
    unticked every box said something specific and this is where it survives.

    Order is preserved and duplicates dropped, because the app renders this
    list as-is: an integrator who put the household's own language first should
    see it first, and a double-click should not produce two identical rows.

    Ids are *not* checked against Home Assistant here. Whether a pipeline still
    exists is a live question this pure function cannot answer, and dropping an
    unknown id would quietly discard the integrator's choice every time the
    settings were re-saved while a pipeline was briefly unavailable.
    """
    if not isinstance(raw, (list, tuple)):
        return None
    seen: list[str] = []
    for item in raw:
        if isinstance(item, (dict, list, tuple, set)):
            continue
        value = str(item or "").strip()
        if value and value not in seen:
            seen.append(value)
    return seen


async def get_from_global(hass) -> dict:
    """Load voice settings from Finest global config store."""
    store = fcfg.get_store(hass, _DOMAIN, fcfg.STORAGE_KEY_CONFIG)
    raw = await store.async_load()
    global_entry = fcfg.get_global_entry(raw if isinstance(raw, dict) else {})
    stored = global_entry.get(CONF_VOICE_SETTINGS)
    return dict(stored) if isinstance(stored, dict) else {}


async def set_on_global(hass, data: dict) -> None:
    """Persist voice settings into Finest global config store."""
    store = fcfg.get_store(hass, _DOMAIN, fcfg.STORAGE_KEY_CONFIG)
    raw = await store.async_load()
    if not isinstance(raw, dict):
        raw = {}
    global_entry = fcfg.get_global_entry(raw)
    global_entry[CONF_VOICE_SETTINGS] = data if isinstance(data, dict) else {}
    await fcfg.save_global_only(hass, _DOMAIN, global_entry)


def public_view(options: dict | None) -> dict:
    """The settings shape safe to hand to a websocket caller.

    Provider *availability* is not here on purpose -- it needs Supervisor and
    the registry, so the websocket layer joins it on. This stays pure and
    testable without a running Home Assistant.
    """
    norm = normalize_voice_options(options)
    return {
        CONF_VOICE_ENABLED: norm[CONF_VOICE_ENABLED],
        CONF_VOICE_PROVIDER: norm[CONF_VOICE_PROVIDER],
        CONF_VOICE_PIPELINES: (
            None
            if norm[CONF_VOICE_PIPELINES] is None
            else list(norm[CONF_VOICE_PIPELINES])
        ),
    }


def merge_for_save(current: dict | None, incoming: dict) -> dict:
    """Apply a save payload to the stored block.

    Absent keys mean *unchanged*, so a panel that only sends the field it edited
    cannot clear the other one. Both fields are plain values with no secret in
    them, so there is no blank-means-unchanged rule to work around here: an
    explicitly sent empty provider really does deselect.
    """
    merged = normalize_voice_options(current)
    if CONF_VOICE_ENABLED in incoming:
        merged[CONF_VOICE_ENABLED] = bool(incoming[CONF_VOICE_ENABLED])
    if CONF_VOICE_PROVIDER in incoming:
        merged[CONF_VOICE_PROVIDER] = normalize_provider(incoming.get(CONF_VOICE_PROVIDER))
    if CONF_VOICE_PIPELINES in incoming:
        # An explicitly sent empty list allows *nothing*, and is stored as
        # such. Sending null instead is how a caller says "forget the
        # allowlist", which returns the home to allowing everything.
        merged[CONF_VOICE_PIPELINES] = normalize_pipeline_ids(
            incoming.get(CONF_VOICE_PIPELINES)
        )
    return merged
