"""Session/owner authorization gates and the person-entity/storage-key resolution
they depend on.

This is Stage 1 of the `__init__.py` decomposition (see
`integration/docs/architecture.md`), following Stage 0 (`ws_common.py`, the pure
identity-normalization helpers).

While tracing what the 6 HTTP views actually depend on, it turned out most of
their private-helper calls run through this same web: the `_authorize_*_or_error`
gates, and everything they in turn need to figure out "is this session an owner,
a co-owner, or a guest, and which person-entity/storage-key does it map to".
That's a materially bigger and more tangled cluster than Stage 0 -- these
functions call each other across what used to be thousands of lines of
`__init__.py` -- so this module exists as one commit: a mechanically-verified
transitive closure (every private-function call inside this cluster resolves to
either another function in this file or to `ws_common.py`; nothing here calls
back into anything still living in `__init__.py`), rather than several small
independent moves.

Grouped by what each function actually does:
- Config-store access: `_load_config_store`.
- Owner/co-owner list resolution from config-store data: `_main_owner_person_ids`,
  `_owner_person_ids_from_data`, `_co_owner_person_ids_from_data`,
  `_owner_usernames_from_data`, `_co_owner_usernames_from_data`,
  `_username_matches_configured_owner_lists`, `_normalize_usernames`,
  `_first_finest_config_entry`, `_first_finest_options`, `_get_global_entry`,
  `_get_user_entry`.
- Person-entity <-> storage-key resolution (mapping a session/user to the
  `person.*` entity and config-store row it corresponds to):
  `_preferred_storage_key_for_username_identifier`, `_person_entity_id_for_username`,
  `_storage_keys_for_person_entity_id`, `_canonical_storage_key_for_person`,
  `_person_entity_id_aliases_for_storage_row`, `_person_entity_id_matches_storage_row`,
  `_resolved_person_entity_id_for_storage_row`, `_derived_slot_username`,
  `_find_slot_storage_key_for_session`, `_find_guest_slot_person_id_for_session`,
  `_resolve_person_entity_for_session_user`, `_get_ha_user_for_username`,
  `_person_id_is_main_owner`, `_person_id_is_co_owner_only`, `_session_is_main_owner`.
- URL resolution for QR/session payloads (needed by `_mint_finest_session_tokens`):
  `_str_url`, `_ha_core_urls`, `_nestfi_access_snapshot`, `_resolve_qr_urls`.
- The authorization gates themselves and what they mint on success:
  `_authorize_owner_or_error`, `_authorize_session_user_or_error`,
  `_authorize_co_owner_access_management_or_error`, `_authorize_scene_upsert_or_error`,
  `_authorize_qr_manager`, `_resolve_scene_creator_slug_for_session`,
  `_mint_finest_session_tokens`.

`__init__.py` re-imports every name from this module so any existing direct
reference (`fi._authorize_owner_or_error(...)`, etc.) keeps working unchanged.
`tests/test_session_identity.py` patches three of these (`_load_config_store`,
`_first_finest_options`, `_resolve_person_entity_for_session_user`) via
`unittest.mock.patch.object` -- since `_authorize_owner_or_error` now calls them
as module-local names *within this file*, patching them on the `finest_integration`
package object no longer has any effect on the real call. That test now patches
`finest_integration.ws_auth` directly instead (see the test file for the fix) --
this is not a workaround, it's patching the actual module the code runs in, same
as before the move.
"""

from __future__ import annotations

import logging
import time

from homeassistant.helpers import network as ha_network

from . import config_storage as fcfg
from . import nestfi_access as nestfi
from . import owner_resident_storage as ors
from . import scene_bootstrap
from .ws_common import (
    _norm_username,
    _norm_loose_id,
    _username_variants,
    _person_id_in_co_owner_list,
    _session_identity_candidates,
)

DOMAIN = "finest_app"
CONF_OWNER_USERNAMES = "owner_usernames"
CONF_CO_OWNER_USERNAMES = "co_owner_usernames"

_LOGGER = logging.getLogger(__name__)


async def _load_config_store(hass) -> dict:
    return await fcfg.load_merged(hass, DOMAIN)


def _preferred_storage_key_for_username_identifier(data: dict, hass, username: str) -> str:
    uname = _norm_username(username)
    if not uname:
        return ""
    if isinstance(data.get(uname), dict) and fcfg.is_user_storage_key(uname):
        return uname
    pid = _person_entity_id_for_username(hass, data, uname)
    if not pid.startswith("person."):
        return uname
    keys = _storage_keys_for_person_entity_id(data, pid, hass=hass)
    if not keys:
        return uname
    person_slug = _norm_username(pid.split(".", 1)[1])
    non_slug = [k for k in keys if _norm_username(k) != person_slug]
    if len(non_slug) == 1:
        return non_slug[0]
    canonical = _canonical_storage_key_for_person(data, keys)
    return canonical or uname


def _str_url(u) -> str:
    if u is None:
        return ""
    return str(u).strip().rstrip("/")


def _ha_core_urls(hass):
    """Home Assistant Settings → Network: internal / external URL."""
    cfg = hass.config
    internal = _str_url(getattr(cfg, "internal_url", None))
    external = _str_url(getattr(cfg, "external_url", None))
    return internal, external


def _nestfi_access_snapshot(hass) -> dict:
    """Integrator nestfi options (access_core → e-/i- URLs) for QR + WebAuthn.

    ``checklist`` is the installation's setup steps; an own home gets an empty
    list (nestfi_access.checklist)."""
    try:
        from .config_flow import nestfi_options_snapshot

        snapshot = nestfi_options_snapshot(_first_finest_options(hass))
    except Exception:
        return nestfi.read_nestfi({})
    try:
        from . import install_mode  # noqa: PLC0415

        installation = install_mode.is_appliance(hass)
    except Exception:  # noqa: BLE001
        installation = True  # keep what it had
    if not installation:
        snapshot["checklist"] = nestfi.checklist(snapshot, installation=False)
    return snapshot


def _finest_proxy_remote_url(hass) -> str:
    """The Finest Remote address while it serves, else "" (never raises)."""
    try:
        from . import remote_tunnel  # noqa: PLC0415

        return remote_tunnel.serving_remote_url(hass)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("finest_app: Finest Remote state not readable", exc_info=True)
        return ""


def _finest_remote_off(hass) -> bool:
    """An installation whose owner chose Off: Finest provides no remote
    access, the home's own (if any) is the remote address (never raises)."""
    try:
        from . import remote_tunnel  # noqa: PLC0415

        return remote_tunnel.installation_remote_off(hass)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("finest_app: Finest Remote mode not readable", exc_info=True)
        return False


def _own_remote_url(hass, external: str | None = None) -> tuple[str, str]:
    """The home's own remote address, as an own home's answer has it, never
    a Finest ``e-`` address: Home Assistant's external URL (``external``
    instead when given) -> ``manual_external``, else Home Assistant Link (Nabu Casa)
    through the network helper -> ``network_helper``, else ``("", "none")``."""
    from .remote_tunnel.manager import is_finest_remote_url  # noqa: PLC0415

    ext = _str_url(getattr(hass.config, "external_url", None) if external is None else external)
    if ext and not is_finest_remote_url(ext):
        return ext, "manual_external"
    for kwargs in (
        # Home Assistant's external URL first, as on an own home; if that is
        # the Finest address, Home Assistant Link (Nabu Casa) alone.
        {"allow_internal": False, "allow_external": True, "allow_cloud": True},
        {"allow_internal": False, "allow_external": False, "allow_cloud": True},
    ):
        try:
            url = _str_url(ha_network.get_url(hass, **kwargs))
        except ha_network.NoURLAvailableError:
            continue
        except Exception:
            _LOGGER.debug("finest_app: remote URL not resolved via network helper", exc_info=True)
            continue
        if url and not is_finest_remote_url(url):
            return url, "network_helper"
    return "", "none"


def _resolve_qr_urls(hass) -> tuple[str, str, dict]:
    """
    Prefer nestfi remote/local when configured on the integration.
    Otherwise Home Assistant's own addresses: the local one as set under
    Settings, System, Network, or the automatic one when it is left on
    Automatic; the remote one as set there, or Home Assistant Cloud. Either
    may be "" (a home with no address on the internet has no remote URL).
    While Finest Remote or Finest Direct serves an own home, the remote one is
    its address instead, with ``remote_source: "finest_proxy"`` in both modes
    (the app adopts the address on that value and gives it up when the home
    stops naming it).

    An installation whose owner chose Off (remote_tunnel, ``remote_mode``)
    is answered as an own home is: its own remote address (Home Assistant's
    external URL unless it is the Finest ``e-`` address, else Home Assistant
    Link, else none), never ``nestfi`` or ``finest_proxy``, and
    ``remote_mode: "off"``. The installation's names stay in
    ``_nestfi_access_snapshot`` for passkeys and the Traefik add-on.
    """
    nest = _nestfi_access_snapshot(hass)
    nest_local = _str_url(nest.get("local_url"))
    nest_remote = _str_url(nest.get("remote_url"))
    remote_off = _finest_remote_off(hass)
    if remote_off:
        ha_int, _ = _ha_core_urls(hass)
        local_url = ha_int or nest_local
        local_source = "manual_internal" if ha_int else ("nestfi" if nest_local else "none")
        if not local_url:
            try:
                local_url = _str_url(
                    ha_network.get_url(
                        hass, allow_internal=True, allow_external=False,
                        allow_cloud=False, prefer_external=False,
                    )
                )
                if local_url:
                    local_source = "automatic"
            except Exception:  # noqa: BLE001 - NoURLAvailableError among them
                pass
        remote_url, remote_source = _own_remote_url(hass)
        ext = _str_url(getattr(hass.config, "external_url", None))
        return (
            local_url,
            remote_url,
            {
                "source": "ha_core_network_settings",
                "has_internal": bool(ha_int),
                "has_local": bool(local_url),
                "local_source": local_source,
                "has_manual_external": remote_source == "manual_external" and bool(ext),
                "has_external": bool(remote_url),
                "remote_source": remote_source,
                "remote_mode": "off",
                "checklist": nest.get("checklist") or [],
            },
        )
    if nest_local and nest_remote:
        return (
            nest_local,
            nest_remote,
            {
                "source": "nestfi",
                "access_core": nest.get("access_core") or "",
                "rp_id": nest.get("rp_id") or "",
                "has_internal": True,
                "has_manual_external": True,
                "has_external": True,
                "remote_source": "nestfi",
                "checklist": nest.get("checklist") or [],
            },
        )

    ha_int, ha_ext = _ha_core_urls(hass)
    local_url = ha_int
    remote_url = ha_ext
    local_source = "manual_internal" if ha_int else "none"
    remote_source = "manual_external" if ha_ext else "none"

    if not local_url:
        # Settings, System, Network leaves the local address on Automatic on
        # most homes. Home Assistant then knows it as http://<its LAN IP>:<port>;
        # use that instead of asking the owner to type it in.
        try:
            local_url = _str_url(
                ha_network.get_url(
                    hass,
                    allow_internal=True,
                    allow_external=False,
                    allow_cloud=False,
                    prefer_external=False,
                )
            )
            if local_url:
                local_source = "automatic"
        except ha_network.NoURLAvailableError:
            pass
        except Exception:
            _LOGGER.debug(
                "finest_app: local URL not resolved via network helper",
                exc_info=True,
            )

    if not remote_url:
        try:
            remote_url = _str_url(
                ha_network.get_url(
                    hass,
                    allow_internal=False,
                    allow_external=True,
                    allow_cloud=True,
                )
            )
            if remote_url:
                remote_source = "network_helper"
        except ha_network.NoURLAvailableError:
            pass
        except Exception:
            _LOGGER.debug(
                "finest_app: remote URL not resolved via network helper",
                exc_info=True,
            )

    # Finest Remote and Finest Direct (remote_tunnel/): once the owner of an
    # own home chose one and it works (certificate present; a link waiting at
    # some site, or the Finest Direct port open), the remote address is the
    # home's e- name. Home Assistant's own external
    # URL and the local address stay as they are; ha_core reports them.
    proxy_remote = _finest_proxy_remote_url(hass)
    if proxy_remote:
        remote_url = proxy_remote
        remote_source = "finest_proxy"

    meta = {
        "source": "ha_core_network_settings",
        "has_internal": bool(ha_int),
        "has_local": bool(local_url),
        "local_source": local_source,
        "has_manual_external": bool(ha_ext),
        # True when invite/QR can use a reachable remote base URL (manual or cloud).
        "has_external": bool(remote_url),
        "remote_source": remote_source,
        "checklist": nest.get("checklist") or [],
    }
    return local_url, remote_url, meta


class FinestAccountDisabledError(Exception):
    """The Finest row still authorizes this login, but the HA account is disabled.

    Finest authorization and Home Assistant account state are two separate
    switches: ``_passkey_policy_error`` reads the Finest storage row (revoked,
    on hold, invite expired) and never looks at ``User.is_active``. An operator
    who disables a household member in the Home Assistant user list therefore
    changes nothing the passkey ceremony can see. Home Assistant refuses to mint
    a refresh token for an inactive user, so the block still lands here — but it
    used to land as an unhandled ``ValueError`` and a 500, which reads to the app
    as "the home is broken" rather than "this account is switched off".
    """


#: The OAuth client ids Finest's own sessions use: the passkey sign-in below,
#: and the app's "Home Assistant login" (``kHaLoginClientId`` in the app's
#: lib/services/home_auth_method.dart). "Sign out of every phone" revokes
#: refresh tokens of these clients only; a browser, the Home Assistant app or
#: a long-lived token belongs to the person, not to Finest.
FINEST_SESSION_CLIENT_ID = "https://finest-app.local"
FINEST_HA_LOGIN_CLIENT_ID = "https://account.finest.rs/app"
FINEST_CLIENT_IDS = frozenset({FINEST_SESSION_CLIENT_ID, FINEST_HA_LOGIN_CLIENT_ID})


async def _mint_finest_session_tokens(hass, username: str) -> dict | None:
    """Create HA refresh/access tokens for an already-authorized Finest user."""
    try:
        session_user = await _get_ha_user_for_username(hass, username)
    except Exception:
        return None
    if not bool(getattr(session_user, "is_active", True)):
        _LOGGER.warning(
            "Finest: %s could not sign in because their Home Assistant user is "
            "deactivated, even though their Finest invitation is still active",
            _norm_username(username),
        )
        raise FinestAccountDisabledError(_norm_username(username))
    unique_token_name = f"Finest App Connect ({int(time.time())})"
    try:
        refresh_token = await hass.auth.async_create_refresh_token(
            session_user,
            client_id=FINEST_SESSION_CLIENT_ID,
            client_name=unique_token_name,
            token_type="normal",
        )
    except ValueError as err:
        # HA raises this for an inactive user; anything else is a real fault.
        if "not active" not in str(err).lower():
            raise
        raise FinestAccountDisabledError(_norm_username(username)) from err
    access_token = hass.auth.async_create_access_token(refresh_token)
    local_url, remote_url, _ = _resolve_qr_urls(hass)
    person_entity_id = ""
    try:
        person_entity_id = await _resolve_person_entity_for_session_user(hass, session_user)
    except Exception:
        pass
    return {
        "access_token": access_token,
        "refresh_token": refresh_token.token,
        "expires_in": 1800,
        "local_url": local_url,
        "remote_url": remote_url,
        "person_entity_id": person_entity_id,
        "username": _norm_username(username),
    }


async def _get_ha_user_for_username(hass, username: str):
    """
    Still needed for refresh/access token creation because HA issues tokens per User object.
    This lookup is ONLY for token creation; config/password flags use storage_key normalization.
    """
    wanted = _norm_username(username)
    users = await hass.auth.async_get_users()

    for u in users:
        for cred in u.credentials:
            if cred.auth_provider_type != "homeassistant":
                continue
            data = getattr(cred, "data", {}) or {}
            cred_username = data.get("username")
            if isinstance(cred_username, str) and _norm_username(cred_username) == wanted:
                return u
    raise ValueError(f"There is no Home Assistant user named {username}.")


_get_global_entry = fcfg.get_global_entry


def _first_finest_config_entry(hass):
    try:
        entries = hass.config_entries.async_entries(DOMAIN)
    except Exception:
        return None
    return entries[0] if entries else None


def _first_finest_options(hass) -> dict:
    # Single implementation, shared with callers that cannot import this
    # module (stats_client/stats_cloud) — see nestfi_access.entry_options.
    return nestfi.entry_options(hass, DOMAIN)


def _update_options_fields(hass, updates: dict) -> None:
    entry = _first_finest_config_entry(hass)
    if entry is None or not isinstance(updates, dict):
        return
    try:
        opts = dict(entry.options)
        opts.update(updates)
        hass.config_entries.async_update_entry(entry, options=opts)
    except Exception:
        _LOGGER.debug("Failed updating Finest options", exc_info=True)


def _normalize_usernames(raw_values) -> list[str]:
    if not isinstance(raw_values, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_values:
        value = _norm_username(item)
        if not value or value in seen:
            continue
        seen.add(value)
        out.append(value)
    return out


def _person_entity_id_for_username(hass, data: dict, username: str) -> str:
    """Best-effort ``person.*`` for a Finest/HA login (sync; see async variant for auth lookup)."""
    uname = _norm_username(username)
    if not uname:
        return ""
    variants = {_norm_username(v) for v in _username_variants(uname) if _norm_username(v)}

    for cand in variants:
        entry = data.get(cand)
        if isinstance(entry, dict):
            stored_pid = str(entry.get("person_entity_id") or "").strip().lower()
            if stored_pid.startswith("person."):
                return stored_pid
            row_pid = _resolved_person_entity_id_for_storage_row(
                hass, data, cand, entry
            )
            if row_pid:
                return row_pid

    for key, entry in data.items():
        if not isinstance(key, str) or not fcfg.is_user_storage_key(key) or not isinstance(entry, dict):
            continue
        key_norm = _norm_username(key)
        # The row's own field only. ``config`` is the member's to write
        # (save_config), so a name in there says nothing about who they are.
        slot_username = _norm_username(str(entry.get("username") or ""))
        if key_norm not in variants and slot_username not in variants:
            continue
        row_pid = _resolved_person_entity_id_for_storage_row(hass, data, key, entry)
        if row_pid:
            return row_pid

    if hass is not None:
        for cand in variants:
            candidate = f"person.{cand}"
            if hass.states.get(candidate) is not None:
                return candidate.strip().lower()
        try:
            for state in hass.states.async_all("person"):
                suffix = _norm_username(state.entity_id.split(".", 1)[1])
                if suffix in variants:
                    return state.entity_id.strip().lower()
        except Exception:
            pass
    return ""


def _canonical_usernames(data: dict, hass, values: list[str]) -> list[str]:
    if hass is None:
        return values
    mapped: list[str] = []
    for raw in values:
        uname = _norm_username(raw)
        if not uname:
            continue
        mapped.append(
            _preferred_storage_key_for_username_identifier(data, hass, uname) or uname
        )
    return _normalize_usernames(mapped)


def _stored_role_usernames(data: dict, hass, key: str) -> list[str]:
    """One stored role list as written: entry options first, then ``__global__``."""
    if hass is not None:
        opts = _first_finest_options(hass)
        from_options = _normalize_usernames(opts.get(key))
        if from_options:
            return from_options
    return _normalize_usernames(_get_global_entry(data).get(key))


def one_owner_split(owners: list[str], co_owners: list[str]) -> tuple[list[str], list[str]]:
    """A home has exactly one owner (the owner's rule, 2026-11-29): the first
    name on a stored owner list. Anyone else on it is a co-owner, and the
    owner is never also a co-owner. ``_migrate_single_owner`` writes this back
    once; until then every read already sees one owner."""
    owner = _normalize_usernames(owners)[:1]
    co = [u for u in _normalize_usernames([*co_owners, *owners[1:]]) if u not in owner]
    return owner, co


def _role_usernames(data: dict, hass=None) -> tuple[list[str], list[str]]:
    owners = _canonical_usernames(
        data, hass, _stored_role_usernames(data, hass, CONF_OWNER_USERNAMES)
    )
    co_owners = _canonical_usernames(
        data, hass, _stored_role_usernames(data, hass, CONF_CO_OWNER_USERNAMES)
    )
    return one_owner_split(owners, co_owners)


def _owner_usernames_from_data(data: dict, hass=None) -> list[str]:
    """The owner, as a list of at most one username."""
    return _role_usernames(data, hass)[0]


#: Answer of every command that brings people in, and of sign-in, while the
#: home has no owner. Nobody is assumed to own a home: the owner is chosen
#: when the integration is added (config_flow) or on the panel's Home tab.
OWNER_REQUIRED_CODE = "owner_required"
OWNER_REQUIRED_MESSAGE = (
    "Choose this home's owner first, on the Home tab of the Finest panel."
)

#: A home has one owner. ``owner_exists``: the home has one and the request
#: would add another or replace them. ``one_owner_only``: the request names
#: more than one owner.
OWNER_EXISTS_CODE = "owner_exists"
OWNER_EXISTS_MESSAGE = (
    "This home already has an owner. Make them a co-owner instead."
)
ONE_OWNER_CODE = "one_owner_only"
ONE_OWNER_MESSAGE = "A home has one owner. Make the others co-owners."


def _home_has_owner(data: dict, hass=None) -> bool:
    """True once the owner is configured (co-owners alone do not count)."""
    return bool(_owner_usernames_from_data(data if isinstance(data, dict) else {}, hass=hass))


def _co_owner_usernames_from_data(data: dict, hass=None) -> list[str]:
    return _role_usernames(data, hass)[1]


def _login_local_part(login: str) -> str:
    local = login.split("@", 1)[0]
    return local.split("+", 1)[0].strip()


def _login_ids_match(session_login: str, configured_login: str) -> bool:
    """One login name against one configured owner line.

    Equal names match. A bare name (no ``@``) matches the local part of an
    email, in either direction, so ``owner@x`` in Settings still matches a
    vault login ``owner`` and vice versa. Two emails match only when they are
    the same email (SEC-17): ``alice@a.com`` and ``alice@b.com`` share a local
    part and used to count as one identity, which is wrong on an own
    home where logins are email addresses.
    """
    if session_login == configured_login:
        return True
    session_is_email = "@" in session_login
    configured_is_email = "@" in configured_login
    if session_is_email and configured_is_email:
        return False
    return _login_local_part(session_login) == _login_local_part(configured_login)


def _session_logins_for_owner_matching(session_candidates: set[str]) -> set[str]:
    """The session's login names, without the local parts derived from its emails.

    Candidate sets carry ``alice`` beside ``alice@b.com`` (``_username_variants``),
    which is right for finding a storage row and wrong for proving ownership:
    the derived ``alice`` would match a configured ``alice@a.com`` through the
    bare-name rule. A bare name that is a login in its own right is kept.
    """
    ids = {_norm_username(s) for s in session_candidates if _norm_username(s)}
    derived = {_login_local_part(s) for s in ids if "@" in s}
    # A bare name equal to one of the emails' local parts cannot be told from
    # one derived from it, so it counts as derived; the email itself still
    # matches a bare configured name through _login_ids_match.
    return {s for s in ids if "@" in s or s not in derived}


def _username_matches_configured_owner_lists(
    session_candidates: set[str],
    owner_usernames: list[str],
    co_owner_usernames: list[str],
) -> bool:
    if not session_candidates:
        return False
    configured = {
        _norm_username(x)
        for x in (*owner_usernames, *co_owner_usernames)
        if _norm_username(x)
    }
    session_ids = _session_logins_for_owner_matching(session_candidates)
    return any(
        _login_ids_match(s, c) for s in session_ids for c in configured
    )


def _owner_seed_key_for_session(data: dict, hass, session_user) -> str:
    """Storage key for a configured owner/co-owner who has no Finest row yet.

    Owners are chosen by Home Assistant login name, and nothing creates their
    row until they first use Finest. Sign in with Home Assistant asks who the
    session is before anything else (``list_passkeys``), so that is where a
    configured owner's row is created on first sign-in. Empty when the session
    is not a configured owner or co-owner: nobody else gets a row this way.

    The key is one of the session's own login names, because the app goes on
    to address every command by it and ``get_config`` checks it against the
    session. A configured name equal to one of them wins; otherwise the Home
    Assistant login name itself.
    """
    if session_user is None:
        return ""
    candidates = {
        _norm_username(c)
        for c in _session_identity_candidates(session_user)
        if _norm_username(c)
    }
    if not candidates:
        return ""
    owners = _owner_usernames_from_data(data, hass=hass)
    co_owners = _co_owner_usernames_from_data(data, hass=hass)
    if not _username_matches_configured_owner_lists(candidates, owners, co_owners):
        return ""
    configured = {_norm_username(x) for x in (*owners, *co_owners) if _norm_username(x)}
    ordered = sorted(c for c in candidates if c in configured)
    for cred in getattr(session_user, "credentials", []) or []:
        if getattr(cred, "auth_provider_type", "") != "homeassistant":
            continue
        login = _norm_username((getattr(cred, "data", {}) or {}).get("username") or "")
        if login and login not in ordered:
            ordered.append(login)
    ordered.extend(sorted(candidates - set(ordered)))
    for key in ordered:
        if fcfg.is_user_storage_key(key):
            return key
    return ""


def _storage_keys_for_person_entity_id(data: dict, person_entity_id: str, *, hass=None) -> list[str]:
    target = str(person_entity_id or "").strip().lower()
    if not target.startswith("person."):
        return []
    out: list[str] = []
    for key, entry in data.items():
        if not isinstance(key, str) or not fcfg.is_user_storage_key(key):
            continue
        if not isinstance(entry, dict):
            continue
        if _person_entity_id_matches_storage_row(hass, data, key, target, entry):
            out.append(_norm_username(key))
    out.sort()
    # ``person.<login>`` is only another name for a row while no row says that
    # person is its own. Login ``filip`` (person ``filip_b``) and login
    # ``filip.p`` (person ``filip``) are two people: treating them as one merged
    # their rows and dropped one (SEC-74).
    own = [
        key
        for key in out
        if _resolved_person_entity_id_for_storage_row(
            hass, data, key, _get_user_entry(data, key)
        )
        == target
    ]
    return own or out


def _canonical_storage_key_for_person(
    data: dict,
    keys: list[str],
) -> str:
    if not keys:
        return ""
    best_key = keys[0]
    best_created = float("inf")
    for key in keys:
        entry = _get_user_entry(data, key)
        created = float("inf")
        if isinstance(entry, dict):
            try:
                created = float(entry.get("created_at") or float("inf"))
            except Exception:
                created = float("inf")
        if created < best_created or (created == best_created and key < best_key):
            best_created = created
            best_key = key
    return best_key


def _derived_slot_username(slot_person_entity_id: str) -> str:
    if not isinstance(slot_person_entity_id, str) or not slot_person_entity_id.startswith("person."):
        return ""
    return slot_person_entity_id.split(".", 1)[1].strip().lower()


def _owner_person_ids_from_data(data: dict, hass=None) -> list[str]:
    owner_usernames = _owner_usernames_from_data(data, hass=hass)
    resolved: list[str] = []
    seen: set[str] = set()
    for uname in owner_usernames:
        pid = _person_entity_id_for_username(hass, data, uname)
        if not pid or pid in seen:
            continue
        seen.add(pid)
        resolved.append(pid)
    return resolved


def _co_owner_person_ids_from_data(data: dict, hass=None) -> list[str]:
    co_owner_usernames = _co_owner_usernames_from_data(data, hass=hass)
    resolved: list[str] = []
    seen: set[str] = set()
    for uname in co_owner_usernames:
        pid = _person_entity_id_for_username(hass, data, uname)
        if not pid or pid in seen:
            continue
        seen.add(pid)
        resolved.append(pid)
    return resolved


def _person_id_is_main_owner(data: dict, person_id: str, hass=None) -> bool:
    p = str(person_id or "").strip().lower()
    if not p.startswith("person."):
        return False
    return _person_id_in_co_owner_list(p, _main_owner_person_ids(data, hass=hass))


def _person_id_is_co_owner_only(data: dict, person_id: str, hass=None) -> bool:
    p = str(person_id or "").strip().lower()
    if not p.startswith("person."):
        return False
    if _person_id_is_main_owner(data, p, hass=hass):
        return False
    return _person_id_in_co_owner_list(p, _co_owner_person_ids_from_data(data, hass=hass))


async def _session_is_main_owner(hass, data: dict, session_user) -> bool:
    if session_user is None:
        return False
    if bool(getattr(session_user, "is_owner", False)) or bool(
        getattr(session_user, "is_admin", False)
    ):
        return True
    session_candidates = _session_identity_candidates(session_user)
    owner_usernames = _owner_usernames_from_data(data, hass=hass)
    if _username_matches_configured_owner_lists(session_candidates, owner_usernames, []):
        return True
    actor_person = await _resolve_person_entity_for_session_user(hass, session_user)
    if not actor_person:
        actor_person = _find_guest_slot_person_id_for_session(
            hass, data, session_user
        )
    if actor_person and _person_id_in_co_owner_list(
        actor_person, _main_owner_person_ids(data, hass=hass)
    ):
        return True
    return False


def _target_row_names(hass, data: dict, person_id: str = "", target_username: str = "") -> set[str]:
    """Every login name a command addressed to this person can land on.

    A handler finds its row with ``_find_slot_storage_key_by_person_entity_id``,
    which answers for every alias of a row: ``person.<row key>`` always, the
    row's stored person id, and the person Home Assistant resolves for it. The
    guards compared the id in the request with the owner's *resolved* person id
    only, so a co-owner who sent ``person.<owner login>`` for an owner whose
    person is ``person.<something else>`` (login ``stefan``, person
    ``person.stefan_p``; an email login; a login with a dot) passed the guard
    and still reached the owner's row (SEC-50). The guard now reads the target
    the way the handler does.
    """
    names: set[str] = set()
    uname = _norm_username(target_username) if target_username else ""
    if uname:
        names.add(uname)
    pid = str(person_id or "").strip().lower()
    if not pid.startswith("person."):
        return names
    derived = _norm_username(_derived_slot_username(pid))
    if derived:
        # Handlers fall back to this when no row matches.
        names.add(derived)
    if isinstance(data, dict):
        for key, entry in data.items():
            if not isinstance(key, str) or not isinstance(entry, dict):
                continue
            if not fcfg.is_user_storage_key(key):
                continue
            if not (
                _person_entity_id_matches_storage_row(hass, data, key, pid, entry)
                or _person_entity_id_matches_storage_row(None, data, key, pid, entry)
            ):
                continue
            names.add(_norm_username(key))
            slot_username = _norm_username(str(entry.get("username") or ""))
            if slot_username:
                names.add(slot_username)
    names.discard("")
    return names


def _target_owner_roles(
    hass, data: dict, person_id: str = "", target_username: str = ""
) -> tuple[bool, bool]:
    """(is the owner, is a co-owner and not the owner) for a command's target.

    True when the person id in the request is the owner's, or when any row the
    request can land on (``_target_row_names``) is a configured owner login.
    Names are compared the way ``_session_is_main_owner`` compares them
    (``_login_ids_match``), so the target of a command and the session that may
    run it are judged by one rule.
    """
    pid = str(person_id or "").strip().lower()
    is_main = False
    is_co = False
    if pid.startswith("person."):
        is_main = _person_id_is_main_owner(data, pid, hass=hass)
        is_co = _person_id_in_co_owner_list(
            pid, _co_owner_person_ids_from_data(data, hass=hass)
        )
    names = _target_row_names(hass, data, pid, target_username)
    if names:
        owners = {_norm_username(u) for u in _owner_usernames_from_data(data, hass=hass)}
        co_owners = {
            _norm_username(u) for u in _co_owner_usernames_from_data(data, hass=hass)
        }
        owners.discard("")
        co_owners.discard("")
        is_main = is_main or any(_login_ids_match(n, o) for n in names for o in owners)
        is_co = is_co or any(_login_ids_match(n, c) for n in names for c in co_owners)
    return is_main, (is_co and not is_main)


async def _authorize_co_owner_access_management_or_error(
    hass, data: dict, connection, msg, username: str, person_id: str
) -> tuple[str | None, str | None]:
    """Block pausing the owner; co-owners may only be managed by the owner."""
    is_main, is_co = _target_owner_roles(hass, data, person_id)
    if is_main:
        return "forbidden", "The owner cannot be paused."
    if is_co:
        ws_user = getattr(connection, "user", None)
        if not await _session_is_main_owner(hass, data, ws_user):
            return "forbidden", "Only the owner can manage co-owner access."
    return None, None


async def _authorize_owner_target_or_error(
    hass, data: dict, connection, person_id: str = "", target_username: str = ""
) -> tuple[str | None, str | None]:
    """A main owner or co-owner is acted on only by a main owner (WS-INIT-B-3).

    Co-owners get everything an owner can do except who owns the home. The
    commands that delete a person, mint their invite or owner QR or clear it
    checked only "is the caller an owner or co-owner", so a co-owner could
    delete the main owner, or take a QR for the main owner's login and sign in
    as them. A person acting on themselves always may.
    """
    ws_user = getattr(connection, "user", None)
    pid = str(person_id or "").strip().lower()
    uname = _norm_username(target_username) if target_username else ""
    is_main, is_co = _target_owner_roles(hass, data, pid, uname)
    if not (is_main or is_co):
        return None, None
    if await _session_is_main_owner(hass, data, ws_user):
        return None, None
    if is_main:
        # Not the owner's session, so not "themselves" either: an alias of the
        # owner's row is never the caller's own (SEC-50).
        return "forbidden", "Only the owner can do this for the owner."
    # A co-owner acting on themselves. Their own login names only: a name
    # derived from an email (alice from alice@b.com) is not proof of being alice.
    own_logins = _session_logins_for_owner_matching(
        {_norm_username(c) for c in _session_identity_candidates(ws_user)}
    )
    if own_logins & _target_row_names(hass, data, pid, uname):
        return None, None
    if pid and await _resolve_person_entity_for_session_user(hass, ws_user) == pid:
        return None, None
    return "forbidden", "Only the owner can manage co-owner access."


async def _resolve_person_entity_for_session_user(hass, user) -> str:
    session_user_id = _norm_loose_id(getattr(user, "id", "") or "")
    if not session_user_id:
        return ""
    try:
        person_states = hass.states.async_all("person")
    except Exception:
        person_states = []
    for state in person_states:
        pid = state.entity_id
        if not pid.startswith("person."):
            continue
        state = hass.states.get(pid)
        attrs = state.attributes or {} if state else {}
        pid_user = _norm_loose_id(attrs.get("user_id", "") or "")
        if pid_user and pid_user == session_user_id:
            return pid
    return ""


def _resolved_person_entity_id_for_storage_row(
    hass,
    data: dict,
    storage_key: str,
    entry: dict | None = None,
) -> str:
    """Best-effort ``person.*`` for a Finest login/storage row."""
    sk = _norm_username(storage_key)
    if not sk:
        return ""
    default_pid = f"person.{sk}"
    if entry is None:
        entry = _get_user_entry(data, sk) if isinstance(data, dict) else None
    if isinstance(entry, dict):
        stored = str(entry.get("person_entity_id") or "").strip().lower()
        if stored.startswith("person."):
            return stored
    if hass is not None:
        slug_pid = default_pid.strip().lower()
        try:
            if hass.states.get(slug_pid) is not None:
                return slug_pid
        except Exception:
            pass
        try:
            for state in hass.states.async_all("person"):
                suffix = _norm_username(state.entity_id.split(".", 1)[1])
                if suffix == sk:
                    return state.entity_id.strip().lower()
        except Exception:
            pass
        try:
            if hass.states.get(default_pid.strip().lower()) is not None:
                return default_pid.strip().lower()
        except Exception:
            pass
    return ""


def _person_entity_id_aliases_for_storage_row(
    hass,
    data: dict,
    storage_key: str,
    entry: dict | None = None,
) -> set[str]:
    """All ``person.*`` ids for one Finest login row (e.g. ``ana`` ↔ ``person.ana``)."""
    out: set[str] = set()
    sk = _norm_username(storage_key)
    if not sk:
        return out
    slug_pid = f"person.{sk}".strip().lower()
    out.add(slug_pid)
    if entry is None and isinstance(data, dict):
        entry = _get_user_entry(data, sk)
    if isinstance(entry, dict):
        stored = str(entry.get("person_entity_id") or "").strip().lower()
        if stored.startswith("person."):
            out.add(stored)
    if isinstance(data, dict):
        resolved = _resolved_person_entity_id_for_storage_row(hass, data, sk, entry)
        if resolved.startswith("person."):
            out.add(resolved.strip().lower())
    return out


def _person_entity_id_matches_storage_row(
    hass,
    data: dict,
    storage_key: str,
    person_entity_id: str,
    entry: dict | None = None,
) -> bool:
    target = str(person_entity_id or "").strip().lower()
    if not target.startswith("person."):
        return False
    return target in _person_entity_id_aliases_for_storage_row(
        hass, data, storage_key, entry
    )


def _find_slot_storage_key_for_session(
    hass,
    data: dict,
    session_user,
    actor_person: str = "",
) -> str:
    """Resolve the Finest storage key (e.g. ``ana``) for this websocket session.

    Deliberately takes no request-supplied username: this answers *who the session
    is*, and every answer must come from the session's own credentials or from
    Home Assistant's person-to-user link.
    """
    if session_user is None:
        return ""
    session_user_id = _norm_loose_id(getattr(session_user, "id", "") or "")
    session_candidates = {_norm_username(c) for c in _session_identity_candidates(session_user)}
    # The logins it signed in with first, then names derived from an email;
    # set order made the answer differ between restarts (SEC-56).
    exact_logins = _session_logins_for_owner_matching(session_candidates)
    for direct in (*sorted(exact_logins), *sorted(session_candidates - exact_logins)):
        if not direct:
            continue
        entry = data.get(direct) if isinstance(data, dict) else None
        if isinstance(entry, dict) and fcfg.is_user_storage_key(direct):
            return _norm_username(direct)
    actor_norm = str(actor_person or "").strip().lower()
    for storage_key, entry in data.items():
        if not isinstance(storage_key, str) or not isinstance(entry, dict):
            continue
        if not fcfg.is_user_storage_key(storage_key):
            continue
        if not ors.is_user_invite_storage_row(storage_key, entry):
            continue
        default_person_id = f"person.{_norm_username(storage_key)}"
        resolved_pid = _resolved_person_entity_id_for_storage_row(
            hass, data, storage_key, entry
        )
        slot_canon = resolved_pid if resolved_pid.startswith("person.") else default_person_id
        su = _norm_username(storage_key)
        slot_name_matches = (
            su in session_candidates
            or _norm_username(_derived_slot_username(slot_canon)) in session_candidates
        )
        person_user_matches = False
        if session_user_id and hass is not None:
            try:
                for state in hass.states.async_all("person"):
                    attrs = state.attributes or {}
                    if _norm_loose_id(attrs.get("user_id", "") or "") != session_user_id:
                        continue
                    if state.entity_id.strip().lower() == slot_canon:
                        person_user_matches = True
                        break
            except Exception:
                pass
        slot_actor_matches = bool(actor_norm and slot_canon == actor_norm)
        if slot_name_matches or person_user_matches or slot_actor_matches:
            return _norm_username(storage_key)
    return ""


def _find_guest_slot_person_id_for_session(
    hass,
    data: dict,
    session_user,
    actor_person: str = "",
) -> str:
    """Match person.* for invite/resident sessions (same rules as get_guest_access_profile).

    Co-owners promoted in storage are authorized via ``co_owner_person_ids``; that only works
    if we resolve their slot ``person.*`` here when HA's person.user_id link is missing or delayed.
    """
    storage_key = _find_slot_storage_key_for_session(
        hass, data, session_user, actor_person
    )
    if not storage_key:
        return ""
    entry = _get_user_entry(data, storage_key)
    if isinstance(entry, dict):
        return _resolved_person_entity_id_for_storage_row(
            hass, data, storage_key, entry
        )
    return f"person.{storage_key}"


def _main_owner_person_ids(data: dict, hass=None) -> list[str]:
    return _owner_person_ids_from_data(data if isinstance(data, dict) else {}, hass=hass)


def _get_user_entry(data: dict, username: str) -> dict | None:
    raw = data.get(_norm_username(username))
    return raw if isinstance(raw, dict) else None


async def _session_own_names(hass, user) -> set[str]:
    """The names a session may act under: its logins, and the name derived from
    an email login only while nobody else signs in with it.

    ``ana@b.com`` also answers to ``ana`` so that an owner or a row written
    without the domain is found. A separate member whose login is ``ana`` is
    somebody else: the derived name opened their row and got their sign-in
    code (SEC-74). When the logins cannot be read, the derived name is dropped.
    """
    names = {_norm_username(c) for c in _session_identity_candidates(user)} - {""}
    derived = names - _session_logins_for_owner_matching(names)
    if not derived:
        return names
    own_id = str(getattr(user, "id", "") or "")
    try:
        taken = {
            _norm_username((getattr(cred, "data", None) or {}).get("username", ""))
            for other in await hass.auth.async_get_users()
            if str(getattr(other, "id", "") or "") != own_id
            for cred in (getattr(other, "credentials", None) or [])
        }
    except Exception:  # noqa: BLE001 - cannot tell: the exact logins still work
        return names - derived
    return names - (derived & taken)


async def _authorize_session_user_or_error(hass, connection, msg, username: str):
    ws_user = getattr(connection, "user", None)
    if ws_user is None:
        return None, "user_not_found", "You are not signed in."
    preferred_norm = _norm_username(username)
    if not preferred_norm:
        return None, "invalid_user", "The account name is missing."
    if preferred_norm not in await _session_own_names(hass, ws_user):
        return None, "forbidden", "This request is for a different account than the one signed in."
    return ws_user, None, None


async def _authorize_owner_or_error(hass, connection, msg, username: str):
    ws_user = getattr(connection, "user", None)
    user = ws_user
    if user is None:
        return None, "user_not_found", "You are not signed in."
    try:
        data = await _load_config_store(hass)
        owner_person_ids = _main_owner_person_ids(data, hass=hass)
        co_owners = _co_owner_person_ids_from_data(data, hass=hass)
        owner_usernames = _owner_usernames_from_data(data, hass=hass)
        co_owner_usernames = _co_owner_usernames_from_data(data, hass=hass)
        actor_person = await _resolve_person_entity_for_session_user(hass, user)
        if not actor_person:
            actor_person = _find_guest_slot_person_id_for_session(hass, data, user)
        if actor_person and _person_id_in_co_owner_list(actor_person, owner_person_ids):
            return user, None, None
        from .member_access import session_is_held_co_owner  # noqa: PLC0415

        if session_is_held_co_owner(hass, data, user):
            return None, "not_owner", "Your access to this home is paused or has ended."
        if actor_person and _person_id_in_co_owner_list(actor_person, co_owners):
            return user, None, None
        if _username_matches_configured_owner_lists(
            _session_identity_candidates(user),
            owner_usernames,
            co_owner_usernames,
        ):
            return user, None, None
    except Exception:
        pass
    return None, "not_owner", "Only owners can do this."


async def _resolve_scene_creator_slug_for_session(hass, user, username: str) -> str | None:
    person_id = await _resolve_person_entity_for_session_user(hass, user)
    if person_id:
        state = hass.states.get(person_id)
        if state is not None:
            friendly = str(state.attributes.get("friendly_name") or "").strip()
            if friendly:
                slug = scene_bootstrap.normalize_scene_creator_slug(friendly)
                if slug:
                    return slug
        slug = scene_bootstrap.normalize_scene_creator_slug(
            person_id[len("person.") :]
            if person_id.startswith("person.")
            else person_id
        )
        if slug:
            return slug
    raw_username = str(username or "").strip()
    if raw_username:
        local = raw_username.split("@", 1)[0]
        plus = local.find("+")
        if plus > 0:
            local = local[:plus]
        slug = scene_bootstrap.normalize_scene_creator_slug(local)
        if slug:
            return slug
    name = str(getattr(user, "name", None) or "").strip()
    if name:
        slug = scene_bootstrap.normalize_scene_creator_slug(name)
        if slug:
            return slug
    return None


#: ``__global__`` key: custom scene id -> the Home Assistant user id that made it.
SCENE_CREATORS_KEY = "scene_creators"


def scene_creator_user_id(data: dict, scene_id: str) -> str:
    glob = data.get("__global__") if isinstance(data, dict) else None
    creators = glob.get(SCENE_CREATORS_KEY) if isinstance(glob, dict) else None
    if not isinstance(creators, dict):
        return ""
    return str(creators.get(str(scene_id or "").strip().lower()) or "")


def set_scene_creator_user_id(data: dict, scene_id: str, user_id: str | None) -> None:
    glob = data.setdefault("__global__", {})
    creators = glob.get(SCENE_CREATORS_KEY)
    if not isinstance(creators, dict):
        creators = {}
    sid = str(scene_id or "").strip().lower()
    if user_id:
        creators[sid] = str(user_id)
    else:
        creators.pop(sid, None)
    glob[SCENE_CREATORS_KEY] = creators


async def _authorize_scene_upsert_or_error(
    hass, connection, msg, username: str, scene_id: str
):
    ws_user, code, err = await _authorize_session_user_or_error(
        hass, connection, msg, username
    )
    if code:
        return None, code, err

    sid = str(scene_id or "").strip().lower()
    if scene_bootstrap.is_finest_preset_scene_config_id(sid):
        return await _authorize_owner_or_error(hass, connection, msg, username)

    if scene_bootstrap.is_finest_custom_scene_config_id(sid):
        from .permissions import async_user_is_inactive  # noqa: PLC0415

        if await async_user_is_inactive(hass, ws_user):
            return None, "forbidden", "Your access to this home is paused or has ended."
        owner_user, owner_code, owner_err = await _authorize_owner_or_error(
            hass, connection, msg, username
        )
        if not owner_code:
            return owner_user, None, None
        # Who made it, by Home Assistant user id (INJECTION-4). The id's name
        # tail is only a fallback for scenes made before that was recorded:
        # "ana" matched finest_movie_marija_ana, and a member who renamed
        # themselves took over another's scenes.
        recorded = scene_creator_user_id(await _load_config_store(hass), sid)
        if recorded:
            if recorded == str(getattr(ws_user, "id", "") or ""):
                return ws_user, None, None
            return None, "forbidden", "You can only edit your own custom scenes."
        session_creator = await _resolve_scene_creator_slug_for_session(
            hass, ws_user, username
        )
        if session_creator and scene_bootstrap.custom_scene_config_id_for_creator(
            sid, session_creator
        ):
            return ws_user, None, None
        return None, "forbidden", "You can only edit your own custom scenes."

    return None, "forbidden", "This scene no longer exists."


async def _authorize_qr_manager(hass, connection, msg, username: str):
    """HA system admins or Finest owners/co-owners may manage QR generation."""
    ws_user = getattr(connection, "user", None)
    if ws_user is None:
        return None, "user_not_found", "You are not signed in."
    if bool(getattr(ws_user, "is_admin", False)):
        return ws_user, None, None
    return await _authorize_owner_or_error(hass, connection, msg, username)
