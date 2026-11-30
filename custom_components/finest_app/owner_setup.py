"""Who can be chosen as a home's owner.

A home has no owner until someone chooses one: when the integration is added
(config_flow's "Who owns this home?" step) or, for a home set up before that
step existed, under Who runs this home on the panel's Home tab. Nothing picks
one by itself -- not Home Assistant's own owner flag, not whoever installed
the integration.

Owners are stored as Finest usernames, which are the login names of Home
Assistant's username-and-password provider (``homeassistant``), so only users
who have such a login can be chosen: active, not created by the system for
an add-on or integration, and with a username to sign in with.
"""

from __future__ import annotations

from .ws_common import _norm_username

HA_AUTH_PROVIDER = "homeassistant"


def ha_login_username(user) -> str:
    """The user's username for Home Assistant's own sign-in, or ``""``."""
    for cred in getattr(user, "credentials", None) or []:
        if getattr(cred, "auth_provider_type", "") != HA_AUTH_PROVIDER:
            continue
        data = getattr(cred, "data", None) or {}
        username = _norm_username(data.get("username") or "")
        if username:
            return username
    return ""


def is_owner_candidate(user) -> bool:
    if user is None or not bool(getattr(user, "is_active", False)):
        return False
    if bool(getattr(user, "system_generated", False)):
        return False
    return bool(ha_login_username(user))


def _person_entity_ids_by_user_id(hass) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        states = hass.states.async_all("person")
    except Exception:  # noqa: BLE001 - a missing person domain lists no one
        return out
    for state in states:
        user_id = str((getattr(state, "attributes", None) or {}).get("user_id") or "")
        if user_id and user_id not in out:
            out[user_id] = str(state.entity_id).strip().lower()
    return out


async def async_owner_candidates(hass) -> list[dict]:
    """Home Assistant users who can be chosen as owner, sorted by name.

    Each row: ``username`` (what is stored as the owner), ``name`` (the
    user's display name) and ``person_entity_id`` (``""`` without a person).
    """
    users = await hass.auth.async_get_users()
    people = _person_entity_ids_by_user_id(hass)
    rows: list[dict] = []
    seen: set[str] = set()
    for user in users:
        if not is_owner_candidate(user):
            continue
        username = ha_login_username(user)
        if username in seen:
            continue
        seen.add(username)
        rows.append(
            {
                "username": username,
                "name": str(getattr(user, "name", "") or "").strip() or username,
                "person_entity_id": people.get(str(getattr(user, "id", "") or ""), ""),
            }
        )
    rows.sort(key=lambda r: (r["name"].casefold(), r["username"]))
    return rows
