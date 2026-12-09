"""Ties each phone's push row to the Home Assistant session that registered it.

A push row outlived the sign-in it came from. "Log out" told the home to stop
pushing with ``finest_app/mark_device_logged_out`` and then revoked the
session's refresh token, and only the first step stopped the pushes. The mark
could be undone a moment later: the app opened a fresh socket to send it, and
that socket's start-up re-registered the push token after the mark had landed,
which wrote ``logged_out: False`` and the push keys back. The revoke still went
through, so the home was left pushing to a phone with no session at all.

So ``register_push_token`` records the refresh token of the socket it came in
on (``refresh_token_id``), and that session is the row's lifetime:

- the relay refuses to push to a row whose session is gone
  (:func:`session_gone`, checked in ``relay_client.async_send``), whatever the
  stored ``logged_out`` says;
- the integration marks the row logged out when Home Assistant revokes the
  token (a revoke callback) and, at start, for every row whose token is already
  gone (removed while the home was down, or expired for disuse).

A row from before this field is matched by its user instead: a user holding no
Finest refresh token (``FINEST_CLIENT_IDS``) has no Finest app signed in
anywhere, so none of their rows can be (:func:`user_has_finest_session`).
"""

from __future__ import annotations

from typing import Any

#: The push row field holding the registering session's refresh token id.
ROW_FIELD = "refresh_token_id"


def session_id_for(connection: Any) -> str:
    """The refresh token id of the socket a command came in on, or ''."""
    return str(getattr(connection, "refresh_token_id", "") or "").strip()


def row_session_id(row: Any) -> str:
    if not isinstance(row, dict):
        return ""
    return str(row.get(ROW_FIELD) or "").strip()


def session_gone(hass: Any, row: Any) -> bool:
    """True when the row names its session and Home Assistant no longer has it.

    A row without the field (registered before it existed) is not judged here.
    """
    rid = row_session_id(row)
    if not rid:
        return False
    try:
        return hass.auth.async_get_refresh_token(rid) is None
    except Exception:  # pragma: no cover - defensive: never block a push on a lookup error
        return False


def user_has_finest_session(user: Any, finest_client_ids: frozenset[str]) -> bool:
    """Whether ``user`` holds a refresh token of the Finest app's own clients."""
    tokens = getattr(user, "refresh_tokens", None) or {}
    values = tokens.values() if hasattr(tokens, "values") else tokens
    for rt in values:
        if str(getattr(rt, "client_id", "") or "") in finest_client_ids:
            return True
    return False
