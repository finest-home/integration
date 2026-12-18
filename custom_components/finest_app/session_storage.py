"""Guest/user storage-row helpers, config-store persistence, and the passkey
ceremony support that both the HTTP views and many WS handlers depend on.

Part of Stage 2 of the `__init__.py` decomposition (see
`integration/docs/architecture.md`). While extracting the 6 HTTP view classes,
tracing their dependencies showed they lean heavily on a shared layer that
almost every WS handler also touches -- config-store persistence
(`_persist_config_store`), guest-slot defaults/normalization/expiry, invite
people-group sync, passkey policy/rate-limit checks, and WebAuthn RP context.
That's not "HTTP view" logic in any narrow sense, so it lives in its own module
rather than being folded into `http_views.py` -- naming a 1,400-line grab-bag
of general storage-row helpers "http_views" would be misleading. `http_views.py`
imports from here for what its 6 view classes need; most of these functions are
also called directly from WS handlers still in `__init__.py`.

Grouped by what each function does:
- Owner/forge-token eligibility gates: `_username_is_configured_owner_or_co_owner`,
  `_resolve_user_storage_key_and_entry`, `_is_provisioned_invite_row`,
  `_user_may_forge_token`.
- Config-store persistence: `_persist_config_store`.
- People-shown-on-map + location-sharing slot fields: `_slot_bool_key`,
  `_eligible_people_shown_on_map`, `_sanitize_people_shown_on_map`.
- WebAuthn/origin setup: `_webauthn_rp_context`, `_warn_once_on_empty_android_origins`,
  `_passkey_home_label_for_enroll`.
- Resident/guest HA person-group sync: `_group_person_ids`, `_set_group_person_ids`,
  `_invite_slot_people_groups_from_storage`, `_group_state_exists`,
  `_sync_invite_slot_people_groups`, `_privileged_owner_person_ids`.
- Passkey ceremony policy/rate-limiting: `_passkey_policy_error`,
  `_log_passkey_environment_error`, `_passkey_rate_limit_block`.
- Guest invite/QR slot lifecycle: `_qr_has_pending_uses`, `_consume_qr_use_if_needed`,
  `_new_finest_user_storage_row`, `_read_guest_settings_for_username`,
  `_write_guest_settings_for_username`, `_guest_slot_defaults`,
  `_normalize_guest_slot`, `_slot_qr_security_active`, `_guest_slot_is_expired`.
- Session mailbox: `_clear_user_session_mailbox`.
- Invalidation-ack session matching: `_invalidation_ack_matches_user`.

`__init__.py` re-imports every name from this module so any existing direct
reference keeps working unchanged.
"""

from __future__ import annotations

import copy
import logging
import time

from . import auth_boundaries as authz
from . import config_storage as fcfg
from . import dashboard_storage as fds
from . import nestfi_access as nestfi
from . import owner_resident_storage as ors
from . import passkey_auth as pkauth
from . import permissions as fperm
from . import sync_group_storage as fsg
from . import well_known as fwellknown
from .ws_common import (
    _norm_username,
    _session_identity_candidates,
    _username_variants,
)
from .ws_auth import (
    OWNER_REQUIRED_CODE,
    _co_owner_person_ids_from_data,
    _co_owner_usernames_from_data,
    _derived_slot_username,
    _first_finest_options,
    _get_global_entry,
    _get_user_entry,
    _home_has_owner,
    _load_config_store,
    _main_owner_person_ids,
    _nestfi_access_snapshot,
    _owner_person_ids_from_data,
    _owner_usernames_from_data,
    _preferred_storage_key_for_username_identifier,
    _session_own_names,
    _resolve_qr_urls,
    _resolved_person_entity_id_for_storage_row,
    _session_logins_for_owner_matching,
    _username_matches_configured_owner_lists,
)

DOMAIN = "finest_app"
CONF_HOME_LABEL = "home_label"
_VIEW_OTHERS_KEY = "view_others_location_history"
_SHARE_SELF_KEY = "share_self_location_history"
_SHARE_SELF_LIVE_KEY = "share_self_live_location"
_PEOPLE_SHOWN_KEY = "people_shown_on_map"

_LOGGER = logging.getLogger(__name__)


def _username_is_configured_owner_or_co_owner(data: dict, hass, username: str) -> bool:
    """True when *username* matches configured owner/co-owner login ids.

    Uses the same local-part / email expansion as websocket owner checks so
    ``alice@x`` in Access settings matches app vault username ``alice``.
    """
    un = _norm_username(username)
    if not un:
        return False
    candidates = {_norm_username(v) for v in _username_variants(un) if _norm_username(v)}
    preferred = _preferred_storage_key_for_username_identifier(data, hass, un)
    # Two different emails are two people (SEC-17). The row lookup can reach
    # another email's row through a shared person slug (alice@b.com ->
    # person.alice -> the row of alice@a.com); that row's key proves nothing
    # about this login (SEC-56).
    if preferred and not ("@" in un and "@" in preferred and _norm_username(preferred) != un):
        candidates.update(
            _norm_username(v) for v in _username_variants(preferred) if _norm_username(v)
        )
    return _username_matches_configured_owner_lists(
        candidates,
        _owner_usernames_from_data(data, hass=hass),
        _co_owner_usernames_from_data(data, hass=hass),
    )


def _ordered_session_logins(candidates) -> list[str]:
    """A session's login names in one fixed order: the logins it signed in
    with first, then the names derived from them (alice from alice@b.com).

    Candidate sets were walked in set order, so which row an email login
    landed on when its local part was someone else's row key changed from one
    Home Assistant start to the next.
    """
    names = {_norm_username(c) for c in (candidates or ()) if _norm_username(c)}
    exact = _session_logins_for_owner_matching(names)
    return [*sorted(exact), *sorted(names - exact)]


def _session_is_configured_owner_or_co_owner(data: dict, hass, candidates) -> bool:
    """Whether a *session* is an owner or co-owner, from all its login names.

    Asked one candidate at a time, the name derived from an email (alice from
    alice@b.com) stood alone, counted as a bare login, and matched an owner
    configured as alice@a.com through the bare-name rule (SEC-56). Only the
    logins the session really holds are asked.
    """
    names = {_norm_username(c) for c in (candidates or ()) if _norm_username(c)}
    return any(
        _username_is_configured_owner_or_co_owner(data, hass, login)
        for login in sorted(_session_logins_for_owner_matching(names))
    )


def _resolve_user_storage_key_and_entry(
    data: dict, hass, username: str
) -> tuple[str, dict | None]:
    """Resolve finest/config storage key + row for a login username.

    Prefers an existing row under the person-canonical key or username variants
    so passkey login finds credentials enrolled under a sibling login id.
    """
    un = _norm_username(username)
    if not un:
        return "", None
    preferred = _preferred_storage_key_for_username_identifier(data, hass, un) or un
    ordered: list[str] = []
    for cand in (
        preferred,
        un,
        *sorted(_username_variants(preferred)),
        *sorted(_username_variants(un)),
    ):
        nc = _norm_username(cand)
        if nc and nc not in ordered:
            ordered.append(nc)
    for key in ordered:
        raw = data.get(key)
        if isinstance(raw, dict):
            return key, raw
    return preferred, None


def _user_passkey_rows(server_data: dict) -> list[tuple[str, dict]]:
    """Per-user storage rows that may hold WebAuthn credentials."""
    rows: list[tuple[str, dict]] = []
    for key in fcfg.collect_user_keys_from_merged(server_data):
        raw = server_data.get(key)
        if isinstance(raw, dict):
            rows.append((key, raw))
    return rows


def _is_provisioned_invite_row(storage_key: str, entry: dict | None) -> bool:
    """True when a storage row was created by panel/app invitation flows.

    HA-native bootstrap rows (config only, no ``user_type``) are not invitations
    and must not grant Finest app access.
    """
    if not isinstance(entry, dict):
        return False
    if ors.entry_user_type(entry) in ("guest", "resident"):
        return True
    return ors.is_guest_username(storage_key)


def _user_may_forge_token(data: dict, hass, storage_key: str, entry: dict | None) -> bool:
    """Owners/co-owners may log in without a prior row; invitees need an invite.

    Accounts that already enrolled a Finest passkey may re-authenticate even when
    username ↔ owner-list matching is fuzzy or the row predates invite fields.
    Revocation / hold still apply via ``_passkey_policy_error``.
    """
    if _username_is_configured_owner_or_co_owner(data, hass, storage_key):
        return True
    resolved_key = _norm_username(storage_key)
    resolved_entry = entry if isinstance(entry, dict) else None
    if resolved_entry is None or not pkauth.normalize_passkeys(resolved_entry):
        resolved_key, resolved_entry = _resolve_user_storage_key_and_entry(
            data, hass, storage_key
        )
    if _is_provisioned_invite_row(resolved_key, resolved_entry):
        return True
    if pkauth.normalize_passkeys(resolved_entry):
        return True
    return False


async def _persist_config_store(hass, data: dict) -> None:
    await fcfg.persist_merged(hass, DOMAIN, data)
    try:
        # As stored now: another save's changes are in there and not in ``data``.
        if isinstance(data, fcfg.LoadedConfig):
            data = await fcfg.load_merged(hass, DOMAIN)
        await _sync_invite_slot_people_groups(hass, data)
    except Exception:
        _LOGGER.debug(
            "Finest: failed to sync residents/guests groups after persist",
            exc_info=True,
        )


async def _clear_user_session_mailbox(hass, username: str) -> None:
    """Drop leftover invite-permission signals so a new login is not re-kicked."""
    un = _norm_username(username)
    if not un:
        return
    data = await _load_config_store(hass)
    box = data.get(fcfg.USER_SESSION_SIGNALS) or {}
    if not isinstance(box, dict) or un not in box:
        return
    del box[un]
    data[fcfg.USER_SESSION_SIGNALS] = box
    await _persist_config_store(hass, data)


def _slot_bool_key(slot: dict, key: str, default: bool) -> None:
    if key in slot:
        slot[key] = bool(slot[key])
    else:
        slot[key] = default


def _eligible_people_shown_on_map(
    data: dict, *, hass=None, now_ts: float | None = None
) -> set[str]:
    """``person.*`` ids that may appear in ``people_shown_on_map`` (guest slots only)."""
    ts = time.time() if now_ts is None else now_ts
    out = _privileged_owner_person_ids(data, hass=hass)
    for storage_key, entry in data.items():
        if not isinstance(storage_key, str) or not fcfg.is_user_storage_key(storage_key):
            continue
        if not isinstance(entry, dict):
            continue
        if not ors.is_user_invite_storage_row(storage_key, entry):
            continue
        pid = f"person.{_norm_username(storage_key)}"
        ut = ors.infer_slot_user_type(storage_key, entry)
        if ut == "resident":
            out.add(pid)
        elif ut == "guest" and not entry.get("revoked") and not _guest_slot_is_expired(
            ts, entry
        ):
            out.add(pid)
    return out


def _sanitize_people_shown_on_map(
    data: dict, allowed, *, hass=None, now_ts: float | None = None
) -> list:
    if not isinstance(allowed, list):
        return []
    if "__all__" in allowed:
        return ["__all__"]
    eligible = _eligible_people_shown_on_map(data, hass=hass, now_ts=now_ts)
    out: list[str] = []
    seen: set[str] = set()
    for raw in allowed:
        pid = str(raw or "").strip().lower()
        if not pid.startswith("person.") or pid not in eligible or pid in seen:
            continue
        seen.add(pid)
        out.append(pid)
    return out


def _webauthn_rp_context(hass) -> tuple[str, list[str], list[str], str]:
    """Return (rp_id, android_sha256_certs, extra_https_origins, rp_salt).

    The RP ID is ``ui.nestfi.rs`` on every home, a Finest installation or the
    owner's own Home Assistant alike. The app's ceremonies are native: the
    phone checks that the app is associated with the RP ID domain (iOS
    ``webcredentials`` entitlement, Android assetlinks at ``ui.nestfi.rs``),
    not where this server lives, so the app can sign in to a home reached over
    Home Assistant Cloud, Tailscale or only the LAN. The home's own URL is no
    longer part of the RP, and a home without a remote address can still use
    passkeys.

    Expected origins are ``https://ui.nestfi.rs`` (iOS reports the RP ID as
    the origin) plus the Android ``apk-key-hash`` facets, so there are no
    extra https origins any more; the slot stays for the callers' signature.
    """
    nest = _nestfi_access_snapshot(hass)
    rp_id = nestfi.NESTFI_PARENT_RP_ID
    access_core = str(nest.get("access_core") or "").strip().lower()
    certs = nest.get("android_sha256_certs")
    if not isinstance(certs, list):
        certs = []
    merged = fwellknown.production_android_sha256_certs(
        [str(c) for c in certs if str(c).strip()],
        include_debug=bool(nest.get("include_debug_android_certs")),
    )
    rp_salt = access_core or _own_home_webauthn_salt(hass)
    _warn_once_on_empty_android_origins(merged, rp_id)
    return rp_id, merged, [], rp_salt


def _webauthn_registration_salt(hass) -> str:
    """The user-handle salt for a new registration, pinning it on an own home."""
    access_core = str(_nestfi_access_snapshot(hass).get("access_core") or "").strip().lower()
    return access_core or _own_home_webauthn_salt(hass, pin=True)


def _own_home_webauthn_salt(hass, *, pin: bool = False) -> str:
    """User-handle salt for a home without ``access_core``.

    Installations salt with ``access_core`` (unchanged, so their passkeys keep
    their handles). Everyone else shares the RP ID too, so the salt must be per
    home and never the RP ID: the pinned home identity salt (home id, or the
    home's public key before registration), else the config entry id.
    """
    try:
        from . import home_identity as fhomeid  # noqa: PLC0415 - imports HA helpers

        salt = fhomeid.webauthn_user_salt(hass, pin=pin)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("finest_app: home identity salt unavailable", exc_info=True)
        salt = ""
    if salt:
        return salt
    try:
        entries = hass.config_entries.async_entries(DOMAIN)
        entry_id = str(getattr(entries[0], "entry_id", "") or "") if entries else ""
    except Exception:  # noqa: BLE001
        entry_id = ""
    return f"entry:{entry_id}" if entry_id else ""


_ANDROID_ORIGIN_WARNED: set[str] = set()


def _warn_once_on_empty_android_origins(certs: list[str], rp_id: str) -> None:
    """Say so, loudly, when no Android build can possibly authenticate.

    The Play certificates are built in (``DEFAULT_ANDROID_SHA256_CERTS``), so
    this is a safety net: with an empty list a home accepts iOS and rejects
    every Android device. Without this the only symptom is users reporting that login "just fails", which is
    indistinguishable from a bad passkey.
    """
    if certs:
        return
    key = rp_id or "(unset)"
    if key in _ANDROID_ORIGIN_WARNED:
        return
    _ANDROID_ORIGIN_WARNED.add(key)
    _LOGGER.warning(
        "Finest: Android phones cannot set up or use passkeys for %r, because "
        "this home has no signing certificate for the Finest Android app",
        key,
    )
    _LOGGER.debug(
        "No Android signing certificates are configured for RP ID %r, so the "
        "WebAuthn origin list contains no 'android:apk-key-hash:' facet. Add the "
        "app build's certificate SHA-256 to the 'android_sha256_certs' option; "
        "the same fingerprint must also appear in the apex assetlinks.json.",
        key,
    )


ANDROID_ASSETLINKS_CHECK_TIMEOUT_SEC = 10

_ASSETLINKS_CHECKED: set[str] = set()


def _passkey_home_label_for_enroll(hass, server_data: dict | None = None) -> str:
    """Human home name for WebAuthn display (password manager distinction)."""
    options = _first_finest_options(hass) or {}
    label = str(options.get(CONF_HOME_LABEL, "") or "").strip()
    if label:
        return label
    if isinstance(server_data, dict):
        global_entry = _get_global_entry(server_data)
        label = str(global_entry.get(CONF_HOME_LABEL, "") or "").strip()
        if label:
            return label
    loc = str(getattr(getattr(hass, "config", None), "location_name", "") or "").strip()
    if loc and loc.lower() not in {"home", "home assistant", "hass"}:
        return loc
    nest = _nestfi_access_snapshot(hass)
    core = str(nest.get("access_core") or "").strip().lower()
    if len(core) >= 6:
        return f"nest {core[:6]}"
    return ""


def _passkey_policy_error(
    hass,
    server_data: dict,
    storage_key: str,
    entry: dict | None,
) -> str | None:
    """Return a typed forge/login error when Finest policy blocks minting tokens.

    Someone the home does not know yet gets ``owner_required`` instead of
    ``no_invite`` while the home has no owner: nobody could have invited them,
    and the fix is the Home Assistant administrator's, not theirs. People who
    are already in (a passkey or an invitation) keep signing in.
    """
    if not _user_may_forge_token(
        server_data, hass, storage_key, entry if isinstance(entry, dict) else None
    ):
        if not _home_has_owner(server_data, hass):
            return OWNER_REQUIRED_CODE
        return "no_invite"
    if not isinstance(entry, dict):
        return None
    if ors.is_user_invite_storage_row(storage_key, entry):
        person_id = f"person.{storage_key}"
        slot = _read_guest_settings_for_username(server_data, storage_key, person_id)
        if slot.get("revoked"):
            return "account_revoked"
        if slot.get("hold_reason") == "invitation_expired" or _guest_slot_is_expired(
            time.time(), slot
        ):
            return "invitation_expired"
        if slot.get("account_on_hold") and not slot.get("revoked"):
            hold = str(slot.get("hold_reason") or "").strip()
            if hold == "invitation_expired":
                return "invitation_expired"
            return "account_paused"
    return None


def _log_passkey_environment_error(err, *, ceremony: str, rp_id: str) -> None:
    """Report a WebAuthn misconfiguration at a level the operator will see.

    These are silent-failure bugs by nature: the user just sees "login failed"
    and there is nothing on the device that names the cause. The fingerprint
    set lives in two independent places — the apex ``nestfi-wellknown`` service
    and this home's ``android_sha256_certs`` option — with nothing keeping them
    in sync, so divergence is the expected failure and the log line has to say
    exactly what to add and where.
    """
    if err.code == "origin_not_configured":
        _LOGGER.error(
            "Finest: passkey refused (%s): passkeys are not set up for %r yet, so "
            "nobody can use them on this home. Set up remote access for this "
            "home first",
            ceremony,
            rp_id or "(not set)",
        )
        _LOGGER.debug(
            "No WebAuthn origins are configured for RP ID %r. Set the nestfi "
            "remote URL, and for Android add the app signing certificate SHA-256 "
            "to the 'android_sha256_certs' option.",
            rp_id or "(unset)",
        )
        return
    if err.code == "rp_id_mismatch":
        _LOGGER.error(
            "Finest: passkey refused (%s): the passkey belongs to a different "
            "address than this home (%r)",
            ceremony,
            rp_id or "(not set)",
        )
        return
    detail = err.detail or "(unknown)"
    if detail.startswith("android:apk-key-hash:"):
        _LOGGER.error(
            "Finest: passkey refused (%s): this version of the Finest Android "
            "app (%s) is not allowed on this home yet. This is a setup problem, "
            "not a problem with the person's passkey, and it affects everyone "
            "using that app version",
            ceremony,
            detail,
        )
        _LOGGER.debug(
            "Android origin %s is missing from the 'android_sha256_certs' option "
            "(and must also be listed in the apex assetlinks.json).",
            detail,
        )
        return
    _LOGGER.error(
        "Finest: passkey refused (%s): the address %s is not allowed for %r. "
        "Add it as this home's remote address or as an extra allowed address",
        ceremony,
        detail,
        rp_id or "(not set)",
    )


def _passkey_rate_limit_block(hass, request, username: str):
    client_ip = authz.request_client_ip(request)
    allowed, retry_after = authz.forge_token_rate_limit_status(
        hass.data.setdefault(DOMAIN, {}),
        client_ip=client_ip,
        username=str(username or ""),
        norm_username=_norm_username,
    )
    if allowed:
        return None, client_ip
    return (
        {
            "error": "too_many_attempts",
            "retry_after": retry_after,
        },
        client_ip,
    )


def _group_person_ids(hass, group_entity_id: str) -> list[str]:
    state = hass.states.get(group_entity_id)
    if not state:
        return []
    attrs = state.attributes or {}
    raw = attrs.get("entity_id")
    if raw is None:
        raw = attrs.get("entities")
    if isinstance(raw, tuple):
        raw = list(raw)
    if not isinstance(raw, list):
        return []
    out = []
    seen = set()
    for x in raw:
        s = str(x).strip()
        if s.startswith("person.") and s not in seen:
            out.append(s)
            seen.add(s)
    return out


async def _set_group_person_ids(hass, group_entity_id: str, person_ids: list[str]) -> tuple[bool, str | None]:
    if "." not in group_entity_id:
        return False, f"invalid_group_entity_id({group_entity_id})"
    object_id = group_entity_id.split(".", 1)[1]
    cleaned = []
    seen = set()
    for x in person_ids:
        s = str(x).strip()
        if not s.startswith("person."):
            continue
        if s in seen:
            continue
        cleaned.append(s)
        seen.add(s)
    try:
        await hass.services.async_call(
            "group",
            "set",
            {"object_id": object_id, "entities": cleaned},
            blocking=True,
        )
        return True, None
    except Exception as e:
        return False, str(e)


def _invite_slot_people_groups_from_storage(hass, data: dict) -> tuple[list[str], list[str]]:
    """Return ``(residents, guests)`` derived from Finest invite-slot storage.

    Residents include owners/co-owners and active resident invite slots.
    Guests include only active guest invite slots. A paused, revoked or
    expired member is in neither: occupancy observes these groups, and an
    ex-resident's last "home" kept the house occupied for good, or let their
    tracker trigger disarm on arrival (VARIANTS-3). Owners and co-owners are
    always residents.
    """
    now_ts = time.time()
    residents: set[str] = set()
    guests: set[str] = set()

    for pid in (
        *_owner_person_ids_from_data(data, hass=hass),
        *_co_owner_person_ids_from_data(data, hass=hass),
    ):
        p = str(pid or "").strip().lower()
        if p.startswith("person."):
            residents.add(p)

    for storage_key, entry in data.items():
        if not isinstance(storage_key, str) or not fcfg.is_user_storage_key(storage_key):
            continue
        if not isinstance(entry, dict):
            continue

        pid = _resolved_person_entity_id_for_storage_row(hass, data, storage_key, entry)
        if not pid.startswith("person."):
            pid = f"person.{_norm_username(storage_key)}"
        pid = str(pid or "").strip().lower()
        if not pid.startswith("person."):
            continue

        if not ors.is_user_invite_storage_row(storage_key, entry):
            residents.add(pid)
            continue

        slot = _normalize_guest_slot(pid, entry, data=data, hass=hass)
        kind = str(slot.get("user_type", "guest") or "guest").strip().lower()
        if (
            slot.get("revoked")
            or slot.get("account_on_hold")
            or _guest_slot_is_expired(now_ts, slot)
        ):
            continue
        if kind == "guest":
            guests.add(pid)
            continue
        residents.add(pid)

    guests -= residents
    return (sorted(residents), sorted(guests))


#: Finest's own person groups, kept with ``group.set`` from the invite rows.
#: Runtime only: Home Assistant forgets them at restart and Finest sets them
#: again at setup. They used to be ``group.residents`` / ``group.guests``,
#: which overwrote any group of the household's own with those ids; a
#: household's own groups are never touched now.
FINEST_RESIDENTS_GROUP = "group.finest_residents"
FINEST_GUESTS_GROUP = "group.finest_guests"
#: The ids Finest used before, still recognised in Finest-made automations
#: (owner_ha_proxy rewrites them).
LEGACY_GROUP_IDS = {
    "group.residents": FINEST_RESIDENTS_GROUP,
    "group.guests": FINEST_GUESTS_GROUP,
}


def _group_state_exists(hass, group_entity_id: str) -> bool:
    return hass.states.get(group_entity_id) is not None


async def _sync_invite_slot_people_groups(hass, data: dict) -> tuple[bool, list[str]]:
    """Sync ``group.finest_residents`` and ``group.finest_guests`` from invite slots."""
    if not isinstance(data, dict):
        return False, ["invalid_storage_data"]

    residents_next, guests_next = _invite_slot_people_groups_from_storage(hass, data)
    warnings: list[str] = []
    changed = False

    for group_entity_id, next_ids in (
        (FINEST_RESIDENTS_GROUP, residents_next),
        (FINEST_GUESTS_GROUP, guests_next),
    ):
        now_ids = _group_person_ids(hass, group_entity_id)
        if _group_state_exists(hass, group_entity_id) and now_ids == next_ids:
            continue
        ok, err = await _set_group_person_ids(hass, group_entity_id, next_ids)
        if ok:
            changed = True
        else:
            warnings.append(
                f"failed_to_update_{group_entity_id}({err or 'unknown_error'})"
            )

    return changed, warnings


def _privileged_owner_person_ids(data: dict, hass=None) -> set[str]:
    """Main owners and co-owners as normalized ``person.*`` ids."""
    out: set[str] = set()
    for pid in (
        *_main_owner_person_ids(data, hass=hass),
        *_co_owner_person_ids_from_data(data, hass=hass),
    ):
        p = str(pid or "").strip().lower()
        if p.startswith("person."):
            out.add(p)
    return out


def _guest_slot_defaults(slot_person_entity_id: str) -> dict:
    """Build a full slot dict.

    ``slot_person_entity_id`` and ``username`` are derived from the storage key
    and injected by the read helpers — they are NOT persisted.
    """
    return {
        "person_entity_id": slot_person_entity_id,
        "username": _derived_slot_username(slot_person_entity_id),
        "user_type": "guest",
        "display_name": "",
        "invited_by": "",
        "local_access_only": False,
        _PEOPLE_SHOWN_KEY: [],
        "permissions_mode": "all",
        "allowed_domains": [],
        "allowed_entity_ids": [],
        "allowed_area_ids": [],
        # Owner-set per-member switches for privileged controls (instant
        # disarm, skip-next-arm, …); absent keys fall to role defaults.
        # See permissions.py.
        "feature_permissions": {},
        "is_indefinite_lifetime": True,
        "lifetime_unit": "days",
        "lifetime_value": 1,
        "expires_at": None,
        "revoked": False,
        "account_on_hold": False,
        "updated_at": 0,
        # When false, invitees see residents' current pins only (no movement trails / history).
        _VIEW_OTHERS_KEY: False,
        # When false, invitee only sees the inviter (+ self) in people lists / map.
        "show_resident_list": True,
        # When false, invitee does not see other guest people in lists / map.
        "show_guest_list": True,
        # Filled on create from the inviting owner's linked ``person.*`` (best-effort backfill).
        "invited_by_person_entity_id": "",
        # Whether this person's movement trails / past check-ins may appear on the
        # family map. Off until the person turns it on (the owner, 2026-11-29):
        # allowing location on the phone is not consent to share it.
        _SHARE_SELF_KEY: False,
        # Whether this person's live map pin / GPS sharing is enabled account-wide.
        # Off until the person turns it on, like history.
        _SHARE_SELF_LIVE_KEY: False,
        # Server-side primary tracker selected for this person on map/list.
        "primaryLocationDevice": "",
        # When true, Finest must not auto-pick a primary after the prior primary device
        # unregistered while other linked trackers still exist (remaining installs choose).
        "primaryLocationDeviceManualRequired": False,
        # Non-empty when access is on hold for a specific reason (e.g. "invitation_expired").
        "hold_reason": "",
        # Unix timestamp when the expiry hold began; 0.0 means not in hold / credentials purged.
        "expiry_hold_started_at": 0.0,
        "qr_max_uses": 1,
        "qr_uses_remaining": 0,
        "qr_expires_at": None,
        "qr_pin_salt": "",
        "qr_pin_verifier": "",
    }


# Fields that are persisted on the entry (excludes derived username).
_GUEST_STORAGE_FIELDS = (
    "person_entity_id",
    "user_type", "display_name", "invited_by", "invited_by_person_entity_id",
    "local_access_only",
    _PEOPLE_SHOWN_KEY, "permissions_mode", "allowed_domains",
    "allowed_entity_ids", "allowed_area_ids", "feature_permissions",
    "is_indefinite_lifetime", "lifetime_unit",
    "lifetime_value", "expires_at", "revoked", "account_on_hold", "updated_at",
    "view_others_location_history",
    "show_resident_list", "show_guest_list",
    "share_self_location_history",
    "share_self_live_location",
    "primaryLocationDevice",
    "primaryLocationDeviceManualRequired",
    "hold_reason",
    "expiry_hold_started_at",
    "qr_max_uses",
    "qr_uses_remaining",
    "qr_expires_at",
    "qr_pin_salt",
    "qr_pin_verifier",
)


def _is_doorbell_door(entity_id: str) -> bool:
    """A doorbell's ringing sensor, which stands for its door in a member's list."""
    return entity_id.startswith("binary_sensor.finest_doorbell_") and entity_id.endswith(
        "_ringing"
    )


def _normalize_guest_slot(
    slot_person_entity_id: str,
    raw: dict | None,
    *,
    data: dict | None = None,
    hass=None,
) -> dict:
    slot = _guest_slot_defaults(slot_person_entity_id)
    if isinstance(raw, dict):
        slot.update(raw)
    canon = str(slot.get("person_entity_id") or slot_person_entity_id or "").strip().lower()
    if not canon.startswith("person."):
        canon = str(slot_person_entity_id or "").strip().lower()
    slot["person_entity_id"] = canon
    # An empty person id matches every row that has none: never by that.
    if not slot.get("username") and data is not None and canon.startswith("person."):
        for key, entry in data.items():
            if not isinstance(key, str) or not fcfg.is_user_storage_key(key):
                continue
            if not isinstance(entry, dict):
                continue
            row_pid = _resolved_person_entity_id_for_storage_row(
                hass, data, key, entry
            )
            if row_pid == canon:
                slot["username"] = _norm_username(key)
                break
    if not slot.get("username"):
        slot["username"] = _derived_slot_username(canon)
    storage_key = _norm_username(slot.get("username") or _derived_slot_username(canon))
    slot["user_type"] = ors.infer_slot_user_type(
        storage_key, raw if isinstance(raw, dict) else None
    )
    slot["revoked"] = bool(slot.get("revoked", False))
    slot["account_on_hold"] = bool(slot.get("account_on_hold", False))
    slot["invited_by"] = str(slot.get("invited_by", "") or "").strip()
    slot["local_access_only"] = bool(slot.get("local_access_only", False))
    if slot.get("permissions_mode") not in ("all", "scoped"):
        slot["permissions_mode"] = "all"
    if slot.get("lifetime_unit") not in ("minutes", "hours", "days"):
        slot["lifetime_unit"] = "days"
    if not isinstance(slot.get(_PEOPLE_SHOWN_KEY), list):
        slot[_PEOPLE_SHOWN_KEY] = []
    # Resident slots always see full people context at runtime; scope list is guest-only.
    if slot.get("user_type") == "resident":
        slot[_PEOPLE_SHOWN_KEY] = []
    if not isinstance(slot.get("allowed_domains"), list):
        slot["allowed_domains"] = []
    if not isinstance(slot.get("allowed_entity_ids"), list):
        slot["allowed_entity_ids"] = []
    if not isinstance(slot.get("allowed_area_ids"), list):
        slot["allowed_area_ids"] = []
    slot["feature_permissions"] = fperm.normalize_feature_permissions(
        slot.get("feature_permissions")
    )
    _slot_bool_key(slot, _VIEW_OTHERS_KEY, False)
    if isinstance(raw, dict) and "show_resident_list" in raw:
        slot["show_resident_list"] = bool(raw.get("show_resident_list"))
    elif slot.get("user_type") == "guest":
        allowed = slot.get(_PEOPLE_SHOWN_KEY) or []
        has_resident_scope = "__all__" in allowed or any(
            str(x or "").strip().startswith("person.") for x in allowed
        )
        slot["show_resident_list"] = bool(has_resident_scope)
    if isinstance(raw, dict) and "show_guest_list" in raw:
        slot["show_guest_list"] = bool(raw.get("show_guest_list"))
    elif slot.get("user_type") == "guest":
        allowed = slot.get(_PEOPLE_SHOWN_KEY) or []
        has_resident_scope = "__all__" in allowed or any(
            str(x or "").strip().startswith("person.") for x in allowed
        )
        slot["show_guest_list"] = bool(has_resident_scope)
    if slot.get("user_type") == "resident":
        # Resident invites always see full people context.
        slot["show_resident_list"] = True
        slot["show_guest_list"] = True
    _slot_bool_key(slot, _SHARE_SELF_KEY, False)
    _slot_bool_key(slot, _SHARE_SELF_LIVE_KEY, False)
    slot["invited_by_person_entity_id"] = str(
        slot.get("invited_by_person_entity_id") or ""
    ).strip()
    normalized_domains = []
    seen_domains = set()
    for d in slot.get("allowed_domains", []):
        dom = str(d or "").strip().lower()
        if not dom or dom in seen_domains:
            continue
        seen_domains.add(dom)
        normalized_domains.append(dom)
    slot["allowed_domains"] = normalized_domains
    normalized_entities = []
    seen_entities = set()
    for e in slot.get("allowed_entity_ids", []):
        ent = str(e or "").strip().lower()
        if "." not in ent or ent in seen_entities:
            continue
        domain = ent.split(".", 1)[0]
        # If entire domain is selected, persist only the domain scope. Except a
        # door: it counts only by name (_doorbell_unlock_allowed), so dropping
        # it here took away a door the owner had ticked (APPS-1).
        if domain in seen_domains and not _is_doorbell_door(ent):
            continue
        seen_entities.add(ent)
        normalized_entities.append(ent)
    slot["allowed_entity_ids"] = normalized_entities
    normalized_areas = []
    seen_areas = set()
    for a in slot.get("allowed_area_ids", []):
        area = str(a or "").strip().lower()
        if not area or area in seen_areas:
            continue
        seen_areas.add(area)
        normalized_areas.append(area)
    slot["allowed_area_ids"] = normalized_areas
    try:
        lv = int(slot.get("lifetime_value", 1))
    except Exception:
        lv = 1
    slot["lifetime_value"] = max(1, lv)
    slot["hold_reason"] = str(slot.get("hold_reason") or "").strip()
    try:
        slot["expiry_hold_started_at"] = float(slot.get("expiry_hold_started_at") or 0.0)
    except Exception:
        slot["expiry_hold_started_at"] = 0.0
    slot["primaryLocationDeviceManualRequired"] = bool(
        slot.get("primaryLocationDeviceManualRequired", False)
    )
    try:
        slot["qr_max_uses"] = max(1, min(5, int(slot.get("qr_max_uses", 1))))
    except Exception:
        slot["qr_max_uses"] = 1
    try:
        slot["qr_uses_remaining"] = max(0, int(slot.get("qr_uses_remaining", 0)))
    except Exception:
        slot["qr_uses_remaining"] = 0
    qr_exp = slot.get("qr_expires_at")
    if qr_exp is not None:
        try:
            slot["qr_expires_at"] = float(qr_exp)
        except Exception:
            slot["qr_expires_at"] = None
    slot["qr_pin_salt"] = str(slot.get("qr_pin_salt") or "").strip()
    slot["qr_pin_verifier"] = str(slot.get("qr_pin_verifier") or "").strip()
    if slot.get("user_type") == "resident":
        slot[_PEOPLE_SHOWN_KEY] = []
    elif data is not None:
        slot[_PEOPLE_SHOWN_KEY] = _sanitize_people_shown_on_map(
            data, slot.get(_PEOPLE_SHOWN_KEY) or [], hass=hass
        )
    return slot


def _slot_qr_security_active(slot: dict) -> bool:
    return bool(str(slot.get("qr_pin_verifier") or "").strip())


def _qr_has_pending_uses(slot: dict) -> bool:
    if not _slot_qr_security_active(slot):
        return False
    try:
        return int(slot.get("qr_uses_remaining", 0)) > 0
    except Exception:
        return False


async def _consume_qr_use_if_needed(
    hass,
    server_data: dict,
    storage_key: str,
    person_id: str,
    slot: dict,
) -> None:
    if not _qr_has_pending_uses(slot):
        return
    try:
        remaining = int(slot.get("qr_uses_remaining", 0))
    except Exception:
        return
    if remaining <= 0:
        return
    slot["qr_uses_remaining"] = remaining - 1
    slot["updated_at"] = time.time()
    if _write_guest_settings_for_username(server_data, storage_key, slot):
        await _persist_config_store(hass, server_data)


def _new_finest_user_storage_row(*, privileged: bool = False) -> dict:
    """Shell row for a Finest user profile in ``finest/config`` storage.

    New rows must only be created from owner/co-owner session bootstrap
    (``get_config`` / ``save_config`` when privileged) or
    ``_materialize_invite_slot_row`` (guest / resident invitation flow). Other
    endpoints must update existing rows only — never auto-create for arbitrary
    Home Assistant users.

    ``privileged=True`` for owner/co-owner bootstrap rows (resident slot fields included).
    """
    row = {
        "config": copy.deepcopy(fds.BASE_CONFIG),
        "dashboard_layout": fsg.default_layout_root(),
        "created_at": time.time(),
    }
    if privileged:
        row.update(ors.privileged_profile_defaults())
        row["updated_at"] = time.time()
    return row


def _read_guest_settings_for_username(
    data: dict, username: str, slot_person_entity_id: str, *, hass=None
) -> dict:
    sk = _norm_username(username)
    entry = _get_user_entry(data, sk)
    resolved_pid = slot_person_entity_id
    if isinstance(entry, dict):
        resolved_pid = _resolved_person_entity_id_for_storage_row(
            hass, data, sk, entry
        )
    if isinstance(entry, dict):
        raw = {k: entry[k] for k in _GUEST_STORAGE_FIELDS if k in entry}
        # The row key is the login. Working it out from the person id named
        # somebody else, or nobody, for a linked login whose person is called
        # differently (filip.p with person.filip): its expiry was never
        # applied, and ending or deleting could reach another row (SEC-74).
        raw["username"] = sk
        return _normalize_guest_slot(
            resolved_pid, raw, data=data, hass=hass
        )
    return _normalize_guest_slot(resolved_pid, None, data=data, hass=hass)


def _write_guest_settings_for_username(data: dict, username: str, slot: dict) -> bool:
    """Persist guest/resident slot fields. Requires an existing storage row.

    Invitation handlers must call ``_materialize_invite_slot_row`` before the first write.
    Returns False if the row is missing (data corruption or caller bug).
    """
    sk = _norm_username(username)
    entry = _get_user_entry(data, sk)
    if not isinstance(entry, dict):
        _LOGGER.error(
            "Finest: could not save the settings for guest %r because their "
            "invitation no longer exists. Invite them again",
            sk,
        )
        return False
    person_entity_id = str(slot.get("person_entity_id") or f"person.{username}")
    normalized = _normalize_guest_slot(person_entity_id, slot)
    # Write only persisted fields flat on the entry (not derived ones).
    for field in _GUEST_STORAGE_FIELDS:
        if field in normalized:
            entry[field] = normalized[field]
    entry.pop("username", None)
    entry["updated_at"] = time.time()
    cfg = entry.get("config")
    if not isinstance(cfg, dict):
        entry["config"] = copy.deepcopy(fds.BASE_CONFIG)
    entry.setdefault("dashboard_layout", fsg.default_layout_root())
    data[sk] = entry
    return True


def _guest_slot_is_expired(now_ts: float, slot: dict) -> bool:
    # A resident has no end date. Older rows can still hold one (APPS-7).
    if str(slot.get("user_type") or "").strip().lower() == "resident":
        return False
    expires_at = slot.get("expires_at")
    if expires_at is None:
        return False
    try:
        exp = float(expires_at)
    except Exception:
        return False
    return exp <= now_ts


_EXPIRY_PURGE_DELAY_SECONDS = 7 * 24 * 3600  # 7 days


async def _invalidation_ack_matches_user(hass, expected_norm_username: str, ws_user) -> bool:
    expected = _norm_username(expected_norm_username)
    return bool(expected) and expected in await _session_own_names(hass, ws_user)
