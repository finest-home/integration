"""Shared identity-normalization helpers used across the WebSocket command surface.

This is Stage 0 of the `__init__.py` decomposition (see integration/docs/architecture.md):
the first module pulled out of the 15.7k-line `__init__.py`, containing the small,
dependency-free identity/session-normalization primitives that most authorization checks
build on. Every later stage (HTTP views, then domain-grouped WS handler modules) will
import from here rather than from `__init__.py`, so this has to land first.

Nothing here reads `hass.data`, storage, or config -- these are pure functions over
strings/sets and the one `owner_resident_storage` (`ors`) helper module. That's what made
them safe to move first: no risk of a circular import back into `__init__.py`, since
`__init__.py` doesn't need to be imported to use any of these.
"""

from __future__ import annotations

import re

from . import owner_resident_storage as ors


def _require_ha_admin(connection) -> bool:
    """True if the WS connection's HA user is an admin.

    Several `finest_app/*` handlers gate on raw HA admin (config backups, add-on
    control, TURN settings) rather than Finest's own owner/resident roles --
    these are HA-instance-level operations, not per-home ones.
    """
    ws_user = getattr(connection, "user", None)
    return ws_user is not None and bool(getattr(ws_user, "is_admin", False))


def _norm_username(v: str) -> str:
    return ors.norm_username(v)


def _normalize_invite_username(v: str) -> str:
    raw = _norm_username(v)
    if not raw:
        return ""
    raw = raw.replace(" ", "_")
    cleaned = "".join(ch for ch in raw if ch.isalnum() or ch in ("_", "-", "."))
    return cleaned


def _is_guest_person_entity_id(entity_id: str) -> bool:
    if not isinstance(entity_id, str):
        return False
    return bool(re.match(r"^person\.guest\d*$", entity_id.strip().lower()))


def _is_guest_username(username: str) -> bool:
    return ors.is_guest_username(username)


def _norm_loose_id(v: str) -> str:
    return str(v).strip().lower().replace("-", "")


def _alnum_slug(v: str) -> str:
    return "".join(ch for ch in str(v).lower() if ch.isalnum())


def _username_variants(username: str) -> set[str]:
    raw = str(username).strip().lower()
    out = {raw}
    if "@" in raw:
        local = raw.split("@", 1)[0].strip()
        if "+" in local:
            local = local.split("+", 1)[0].strip()
        if local:
            out.add(local)
    return out


def _user_login_candidates(user, provided_username: str) -> set[str]:
    """Login-name variants for *addressing a storage row*, not for proving identity.

    ``provided_username`` comes from the request payload, so the caller picks it.
    Use this only to work out which row an already-authorized request is *about*.
    For "who is this session", use :func:`_session_identity_candidates`.
    """
    out = set()
    if isinstance(provided_username, str) and provided_username.strip():
        out.update(_username_variants(provided_username))

    credentials = getattr(user, "credentials", []) or []
    for cred in credentials:
        data = getattr(cred, "data", {}) or {}
        cred_username = data.get("username")
        if isinstance(cred_username, str) and cred_username.strip():
            out.update(_username_variants(cred_username))
    return out


def _session_identity_candidates(user) -> set[str]:
    """Login names the session has actually proven, from its own credentials.

    Authorization must never consider a username taken from the request payload:
    the caller chooses it, so folding it into the session's identity set lets any
    authenticated household member assert an owner's name and be authorized as one.
    Every "who is this session" decision goes through here.
    """
    return _user_login_candidates(user, "")


def _person_id_in_co_owner_list(person_id: str, co_owners: list[str]) -> bool:
    p = str(person_id or "").strip().lower()
    if not p.startswith("person."):
        return False
    return any(p == str(c or "").strip().lower() for c in co_owners)
