"""Fine-grained per-member permissions for privileged household controls.

Roles answer "who are you"; this module answers "may *this* member do
*this*". The owner flips individual switches per person — no child role, no
tier — and the switches live as a ``feature_permissions`` map on the member's
own config-store row, so they ride every existing backup, sync and slot
lifecycle for free.

The keys gate the controls that bypass a slower, safer path: a skip-next
holds off the auto-arm. Opening a doorbell's door is not a key: it is a door
on the member's device list (``ws_system_automations._doorbell_unlock_allowed``).
Two more gate the household's shared data: seeing and
changing the family calendar (``docs/family-calendar.md``). One gates the
microphone in the app (``voice``). Reads and writes
of the map itself are owner-gated in ``ws_permissions.py``; an invite can
set it too, behind the same owner gate.

Identity comes strictly from the session (`_session_identity_candidates`) —
never from a payload field. See ``docs/roles-and-authorization.md``; the
invariant there is the reason :func:`async_user_allowed` has no ``username``
parameter, and ``tests/test_permissions.py`` pins that signature.
"""

from __future__ import annotations

import logging
import time
from typing import Any

_LOGGER = logging.getLogger(__name__)

#: Hold off the next presence auto-arm ("I'm only taking the bins out").
#: A guest leaving last must not be able to suppress arming.
PERMISSION_ALARM_SKIP_NEXT = "alarm.skip_next"

#: See the family calendar (``finest_app/calendar_list``, the subscription,
#: the .ics export and the phone push). Default-allow for guests too: the
#: app design gives them a read-only calendar. The owner can hide it from a
#: guest, at invite time or later; a resident always sees it
#: (:data:`_ROLE_FIXED`). ``docs/family-calendar.md`` explains why
#: this cannot also hide the ``calendar.finest_family`` entity in Home
#: Assistant.
PERMISSION_CALENDAR_VIEW = "calendar.view"

#: Add, change and delete family calendar events. Residents may unless the
#: owner switches it off (then their calendar is read-only); guests never may
#: ("Delete for everyone" is household-wide; :data:`_ROLE_FIXED`).
PERMISSION_CALENDAR_EDIT = "calendar.edit"

#: Use voice in the app: ``finest_app/get_voice_status`` answers
#: ``not_allowed_for_you`` without it, and the app hides the microphone.
#: Off by default for residents and guests, so a new invite has to grant it;
#: members who existed before the key did get it once at startup
#: (:func:`migrate_voice_for_existing_members`), so an update takes the
#: microphone from nobody. Home Assistant has no per-user voice switch: this
#: cannot keep someone away from Assist in Home Assistant's own app. Assist
#: acts as the speaker, so a limited member's voice controls only their
#: allowlist (``member_access.py``). See ``docs/roles-and-authorization.md``.
PERMISSION_VOICE = "voice"

#: Keys that existed and were removed. An older app may still send them
#: (``set_member_permissions``, an invite's ``feature_permissions``) and a
#: stored row may still hold them: they are accepted and ignored, never an
#: error. ``alarm.arm_bypass`` ("Arm with a door or window open") was enforced
#: nowhere (WS-MODULES-5); the owner removed it: whoever may control the alarm
#: entity may arm it, and Alarmo's own setting decides whether an open sensor
#: blocks arming. ``alarm.instant_disarm`` gated the alarm push's lock-screen
#: Disarm button, which is gone; nothing read it after that.
#: ``doorbell.unlock`` ("Unlock the door", one switch for every door) gave way
#: to doors on the device list (2026-11-29): the owner gives a member each
#: door they may open, as with any device (``docs/roles-and-authorization.md``).
RETIRED_PERMISSIONS = frozenset(
    {"alarm.arm_bypass", "alarm.instant_disarm", "doorbell.unlock"}
)

ALL_PERMISSIONS = (
    PERMISSION_ALARM_SKIP_NEXT,
    PERMISSION_CALENDAR_VIEW,
    PERMISSION_CALENDAR_EDIT,
    PERMISSION_VOICE,
)

#: What a member may do when the owner has said nothing. Residents keep
#: today's behaviour on every key except voice, which every member is given
#: by name; guests keep only the read-only calendar, and are denied
#: everything privileged.
_ROLE_DEFAULTS: dict[str, dict[str, bool]] = {
    "resident": {
        **{key: True for key in ALL_PERMISSIONS},
        PERMISSION_VOICE: False,
    },
    "guest": {
        PERMISSION_ALARM_SKIP_NEXT: False,
        PERMISSION_CALENDAR_VIEW: True,
        PERMISSION_CALENDAR_EDIT: False,
        PERMISSION_VOICE: False,
    },
}

#: ``__global__`` flag: the one-time voice grant for members who existed
#: before the ``voice`` key has run. Recorded so it never runs again — after
#: it, a member without the key is a new invite, and new invites start off.
VOICE_MIGRATION_FLAG = "voice_permission_migrated"


def normalize_feature_permissions(raw: Any) -> dict[str, bool]:
    """The stored override map: known keys only, plain bools only."""
    if not isinstance(raw, dict):
        return {}
    return {
        key: bool(value)
        for key, value in raw.items()
        if key in ALL_PERMISSIONS and isinstance(value, bool)
    }


#: What a role settles whatever an override says — the family calendar has
#: one switch per role, not two. A resident always sees the calendar; the
#: owner decides whether they may add events. A guest never adds events; the
#: owner decides whether they see it. An override stored for a settled key
#: (an invite from an older app, a backup) is kept but has no effect.
_ROLE_FIXED: dict[str, dict[str, bool]] = {
    "resident": {PERMISSION_CALENDAR_VIEW: True},
    "guest": {PERMISSION_CALENDAR_EDIT: False},
}


def _role(user_type: str) -> str:
    return user_type if user_type in _ROLE_DEFAULTS else "guest"


def default_for(user_type: str, key: str) -> bool:
    return bool(_ROLE_DEFAULTS[_role(user_type)].get(key, False))


def fixed_for(user_type: str, key: str) -> bool | None:
    """The answer ``user_type`` settles for ``key``, or None when the owner
    decides (:data:`_ROLE_FIXED`)."""
    return _ROLE_FIXED[_role(user_type)].get(key)


def allowed_for_entry(entry: dict | None, storage_key: str, key: str) -> bool:
    """One member's answer: what their role settles, else their override if
    the owner set one, else the role default. ``infer_slot_user_type`` never
    returns an empty type, and an unclassifiable row lands on guest —
    deny-by-default for anything privileged."""
    from . import owner_resident_storage as ors  # noqa: PLC0415

    raw = entry if isinstance(entry, dict) else None
    user_type = ors.infer_slot_user_type(storage_key, raw)
    fixed = fixed_for(user_type, key)
    if fixed is not None:
        return fixed
    overrides = normalize_feature_permissions(
        (raw or {}).get("feature_permissions")
    )
    if key in overrides:
        return overrides[key]
    return default_for(user_type, key)


def entry_is_inactive(entry: dict | None, *, now_ts: float | None = None) -> bool:
    """A member whose access is paused, ended or expired (SEC-60).

    Pausing or expiring a member ends the Finest app's sessions and moves them
    to Home Assistant's read-only group (SEC-30), but their login stays, and
    any other token they hold (one they minted while they were in) still
    reaches Finest's own commands. Those asked only "may a resident do this":
    a paused resident kept the family calendar, read and write, and "skip the
    next arming". ``member_access.slot_is_inactive`` is the same test on a
    normalised slot.
    """
    if not isinstance(entry, dict):
        return False
    if bool(entry.get("revoked")) or bool(entry.get("account_on_hold")):
        return True
    expires_at = entry.get("expires_at")
    if expires_at is None:
        return False
    try:
        return float(expires_at) <= (time.time() if now_ts is None else now_ts)
    except (TypeError, ValueError):
        return False


def fmember_held(hass, data: dict, user) -> bool:
    """``member_access.session_is_held_co_owner``, imported late (cycle)."""
    from .member_access import session_is_held_co_owner  # noqa: PLC0415

    return session_is_held_co_owner(hass, data, user)


async def async_user_is_inactive(hass, user) -> bool:
    """Whether this *session's* member row is paused, ended or expired.

    Owners, co-owners and Home Assistant administrators with no row are never
    inactive; a store that cannot be read counts as inactive (deny).
    """
    if user is None:
        return True

    from . import session_storage as sess  # noqa: PLC0415
    from .ws_auth import _load_config_store  # noqa: PLC0415
    from .ws_auth import _session_own_names  # noqa: PLC0415

    try:
        data = await _load_config_store(hass)
    except Exception:  # noqa: BLE001 - a broken store must deny, not crash
        return True
    candidates = await _session_own_names(hass, user)
    if sess._session_is_configured_owner_or_co_owner(
        data, hass, candidates
    ) and not fmember_held(hass, data, user):
        return False
    for candidate in sess._ordered_session_logins(candidates):
        _storage_key, entry = sess._resolve_user_storage_key_and_entry(
            data, hass, candidate
        )
        if entry is not None:
            return entry_is_inactive(entry)
    return False


async def async_user_allowed(hass, user, key: str) -> bool:
    """Whether this *session's* user may exercise ``key``.

    Owners and co-owners always may — the map governs members, and the owner
    editing their own lock-out would be a support call, not a security
    feature. An HA admin with no Finest slot (installer/support) also may:
    they already hold the whole appliance. Everyone else resolves to their
    config-store row; no row means no household membership, which is a
    denial.
    """
    if user is None or key not in ALL_PERMISSIONS:
        return False

    # Late imports: this module is imported by ws handlers that the package
    # __init__ pulls in — the same cycle-avoidance alarm_engine uses.
    from . import session_storage as sess  # noqa: PLC0415
    from .ws_auth import _load_config_store  # noqa: PLC0415
    from .ws_auth import _session_own_names  # noqa: PLC0415

    try:
        data = await _load_config_store(hass)
    except Exception:  # noqa: BLE001 - a broken store must deny, not crash
        _LOGGER.exception(
            "Finest: could not read the household settings, so member permissions "
            "are denied until this is fixed"
        )
        return False

    candidates = await _session_own_names(hass, user)
    if sess._session_is_configured_owner_or_co_owner(
        data, hass, candidates
    ) and not fmember_held(hass, data, user):
        return True

    for candidate in sess._ordered_session_logins(candidates):
        storage_key, entry = sess._resolve_user_storage_key_and_entry(
            data, hass, candidate
        )
        if entry is not None:
            # The role's answer stays the owner's to see and edit
            # (allowed_for_entry); a member who is paused, ended or expired
            # does not exercise it (SEC-60).
            if entry_is_inactive(entry):
                return False
            return allowed_for_entry(entry, storage_key, key)

    if getattr(user, "is_admin", False):
        return True
    return False


async def async_user_runs_household(hass, user) -> bool:
    """Whether this *session's* user is an owner or co-owner, the members
    who may decide for everyone (the family calendar's alerts for other
    people). An HA admin with no Finest slot (installer/support) counts too,
    as in :func:`async_user_allowed`. Residents and guests do not."""
    if user is None:
        return False

    from . import session_storage as sess  # noqa: PLC0415
    from .ws_auth import _load_config_store  # noqa: PLC0415
    from .ws_auth import _session_own_names  # noqa: PLC0415

    try:
        data = await _load_config_store(hass)
    except Exception:  # noqa: BLE001 - a broken store must deny, not crash
        _LOGGER.exception(
            "Finest: could not read the household settings, so owner-only "
            "choices are denied until this is fixed"
        )
        return False

    candidates = await _session_own_names(hass, user)
    if sess._session_is_configured_owner_or_co_owner(
        data, hass, candidates
    ) and not fmember_held(hass, data, user):
        return True
    for candidate in sess._ordered_session_logins(candidates):
        _storage_key, entry = sess._resolve_user_storage_key_and_entry(
            data, hass, candidate
        )
        if entry is not None:
            return False
    return bool(getattr(user, "is_admin", False))


async def async_username_allowed(hass, username: str, key: str) -> bool:
    """Whether the member behind a *stored* login name may exercise ``key``.

    For server-initiated fan-out only — the family calendar's silent phone
    push, where there is no session to ask. ``username`` must come from a
    row the server wrote (a registered push device), never from a request
    payload; request handlers use :func:`async_user_allowed`. Owners and
    co-owners always may; an unknown name may not.
    """
    if key not in ALL_PERMISSIONS or not str(username or "").strip():
        return False

    from . import session_storage as sess  # noqa: PLC0415
    from .ws_auth import _load_config_store  # noqa: PLC0415

    try:
        data = await _load_config_store(hass)
    except Exception:  # noqa: BLE001 - a broken store must deny, not crash
        _LOGGER.exception(
            "Finest: could not read the household settings, so member permissions "
            "are denied until this is fixed"
        )
        return False
    if sess._username_is_configured_owner_or_co_owner(data, hass, username):
        return True
    storage_key, entry = sess._resolve_user_storage_key_and_entry(data, hass, username)
    if entry is None or entry_is_inactive(entry):
        return False
    return allowed_for_entry(entry, storage_key, key)


def migrate_voice_for_existing_members(data: dict) -> list[str]:
    """Give ``voice`` to every member row that exists now, once.

    Before the key existed, everyone the home's voice switch reached saw the
    microphone; making the key default-off would take it away from them on
    update with nothing said. So every member row present at the first start
    with this code gets an explicit ``voice: True`` — unless the owner already
    set one (a row restored from a newer backup) — and the ``__global__`` flag
    records that the grant ran. Owner and co-owner rows are included: the map
    is ignored while they hold the role, and a later demotion keeps what they
    had.

    Mutates ``data`` in place and returns the storage keys it changed. An
    empty list with the flag newly set still needs persisting; the caller
    checks the flag itself (:func:`voice_migration_done`).
    """
    from . import config_storage as fcfg  # noqa: PLC0415

    changed: list[str] = []
    for storage_key, entry in data.items():
        if not isinstance(storage_key, str) or not fcfg.is_user_storage_key(
            storage_key
        ):
            continue
        if not isinstance(entry, dict):
            continue
        overrides = normalize_feature_permissions(entry.get("feature_permissions"))
        if PERMISSION_VOICE in overrides:
            continue
        overrides[PERMISSION_VOICE] = True
        entry["feature_permissions"] = overrides
        changed.append(storage_key)
    global_entry = data.get("__global__")
    if not isinstance(global_entry, dict):
        global_entry = {}
    global_entry[VOICE_MIGRATION_FLAG] = True
    data["__global__"] = global_entry
    return changed


def voice_migration_done(data: dict) -> bool:
    global_entry = data.get("__global__") if isinstance(data, dict) else None
    return isinstance(global_entry, dict) and bool(
        global_entry.get(VOICE_MIGRATION_FLAG)
    )
