"""Auth boundary helpers for Finest HTTP/WS endpoints."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

FORGE_TOKEN_MAX_FAILURES = 10
FORGE_TOKEN_FAILURE_WINDOW_SEC = 300
FORGE_TOKEN_LOCKOUT_SEC = 900

_RATE_DATA_KEY = "forge_token_rate_limit"


def resolve_self_device_qr_target(
    ws_user: Any,
    *,
    storage_data: dict,
    spoofed_username: str = "",
    norm_username: Callable[[str], str],
    user_login_candidates: Callable[[Any, str], set[str]],
    resolve_storage_key: Callable[[dict, set[str], str], str],
) -> tuple[str | None, str | None, str | None]:
    """Resolve the storage key for a self-only login QR.

    Returns ``(storage_key, error_code, error_message)``. Spoofed usernames that
    do not match the signed-in session are rejected; the target is always the
    session user (never another account).
    """
    if ws_user is None:
        return None, "user_not_found", "You are not signed in."
    candidates = {
        norm_username(c)
        for c in user_login_candidates(ws_user, "")
        if norm_username(c)
    }
    if not candidates:
        return None, "user_not_found", "Could not identify the signed-in account."
    spoofed = norm_username(spoofed_username) if spoofed_username else ""
    if spoofed and spoofed not in candidates:
        return None, "forbidden", "You can only create a sign-in QR code for your own account."
    preferred = spoofed if spoofed else next(iter(sorted(candidates)))
    storage_key = resolve_storage_key(storage_data, candidates, preferred)
    if not storage_key:
        return None, "user_not_found", "Could not identify the signed-in account."
    entry = storage_data.get(storage_key)
    if not isinstance(entry, dict):
        return None, "user_not_found", "This account is not set up in Finest yet."
    return storage_key, None, None


def _rate_bucket(hass_data: dict) -> dict[str, dict[str, Any]]:
    bucket = hass_data.setdefault(_RATE_DATA_KEY, {})
    if not isinstance(bucket, dict):
        bucket = {}
        hass_data[_RATE_DATA_KEY] = bucket
    return bucket


def _ip_is_trusted_proxy(remote: str) -> bool:
    """True when the direct peer is this box's own reverse proxy.

    Loopback, or the Supervisor's add-on network (``172.30.32.0/23``), where
    the Traefik add-on lives. Not every private address (SEC-14): Home
    Assistant already resolves ``X-Forwarded-For`` when ``use_x_forwarded_for``
    is on, so by the time this runs ``request.remote`` is usually the real
    client, and a LAN client at ``10.x`` or ``192.168.x`` could otherwise
    pick its own rate-limit key by sending a forged header.
    """
    host = (remote or "").strip().lower()
    if not host:
        return False
    if host in ("127.0.0.1", "::1", "localhost"):
        return True
    if host.startswith("172.30.32.") or host.startswith("172.30.33."):
        return True
    return False


def _client_ip(request) -> str:
    """Client IP for rate limits.

    Only honor ``X-Forwarded-For`` when the direct peer is the box's own
    proxy, and then take the entry nearest to it (the rightmost one that is
    not a proxy address): the proxy appends the peer it saw, while everything
    to the left is whatever the client chose to send.
    """
    remote = str(getattr(request, "remote", None) or "").strip()
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded and _ip_is_trusted_proxy(remote):
        hops = [h.strip() for h in forwarded.split(",") if h.strip()]
        for hop in reversed(hops):
            if not _ip_is_trusted_proxy(hop):
                return hop
        return remote or "unknown"
    if remote:
        return remote
    return "unknown"


def _rate_key(client_ip: str, username: str, *, norm_username: Callable[[str], str]) -> str:
    ip = client_ip or "unknown"
    user = norm_username(username) if username else ""
    return f"{ip}:{user}" if user else f"{ip}:*"


def forge_token_rate_limit_status(
    hass_data: dict,
    *,
    client_ip: str,
    username: str,
    norm_username: Callable[[str], str],
    now: float | None = None,
) -> tuple[bool, int | None]:
    """Return (allowed, retry_after_seconds)."""
    current = now if now is not None else time.time()
    bucket = _rate_bucket(hass_data)
    key = _rate_key(client_ip, username, norm_username=norm_username)
    entry = bucket.get(key)
    if not isinstance(entry, dict):
        return True, None
    locked_until = float(entry.get("locked_until") or 0)
    if locked_until > current:
        return False, max(1, int(locked_until - current))
    return True, None


def record_forge_token_failure(
    hass_data: dict,
    *,
    client_ip: str,
    username: str,
    norm_username: Callable[[str], str],
    now: float | None = None,
) -> None:
    current = now if now is not None else time.time()
    bucket = _rate_bucket(hass_data)
    key = _rate_key(client_ip, username, norm_username=norm_username)
    entry = bucket.setdefault(key, {"failures": [], "locked_until": 0.0})
    if not isinstance(entry, dict):
        entry = {"failures": [], "locked_until": 0.0}
        bucket[key] = entry
    failures = [ts for ts in entry.get("failures", []) if current - float(ts) <= FORGE_TOKEN_FAILURE_WINDOW_SEC]
    failures.append(current)
    entry["failures"] = failures
    if len(failures) >= FORGE_TOKEN_MAX_FAILURES:
        entry["locked_until"] = current + FORGE_TOKEN_LOCKOUT_SEC
    bucket[key] = entry


def clear_forge_token_failures(
    hass_data: dict,
    *,
    client_ip: str,
    username: str,
    norm_username: Callable[[str], str],
) -> None:
    bucket = _rate_bucket(hass_data)
    key = _rate_key(client_ip, username, norm_username=norm_username)
    bucket.pop(key, None)
    bucket.pop(_rate_key(client_ip, "", norm_username=norm_username), None)


def request_client_ip(request) -> str:
    return _client_ip(request)


IDENTITY_PROBE_DISTINCT_LIMIT = 12
IDENTITY_PROBE_WINDOW_SEC = 900
IDENTITY_PROBE_LOCKOUT_SEC = 900

_PROBE_DATA_KEY = "identity_probe_rate_limit"


def _probe_bucket(hass_data: dict) -> dict[str, dict[str, Any]]:
    bucket = hass_data.setdefault(_PROBE_DATA_KEY, {})
    if not isinstance(bucket, dict):
        bucket = {}
        hass_data[_PROBE_DATA_KEY] = bucket
    return bucket


def record_identity_probe(
    hass_data: dict,
    *,
    client_ip: str,
    username: str,
    norm_username: Callable[[str], str],
    now: float | None = None,
) -> tuple[bool, int | None]:
    """Budget how many *distinct* accounts one IP may ask about.

    The credential lockout only counts failures, so asking whether an account
    exists is free and unlimited — an unauthenticated caller can walk a name
    list against ``login_begin`` and learn the household roster at no cost.

    Counting distinct usernames rather than requests is what separates the two
    populations: a real device asks about one or two names and retries them,
    while enumeration is defined by breadth. That keeps this invisible to
    legitimate users, including a household sharing one NAT address, and keeps
    it independent of the credential lockout so probing cannot be used to lock
    a known account out.

    Returns ``(allowed, retry_after_seconds)``.
    """
    current = now if now is not None else time.time()
    bucket = _probe_bucket(hass_data)
    ip = client_ip or "unknown"
    entry = bucket.get(ip)
    if not isinstance(entry, dict):
        entry = {"usernames": {}, "locked_until": 0.0}

    locked_until = float(entry.get("locked_until") or 0)
    if locked_until > current:
        bucket[ip] = entry
        return False, max(1, int(locked_until - current))

    seen = entry.get("usernames")
    if not isinstance(seen, dict):
        seen = {}
    # Prune first so the window slides and the bucket cannot grow without bound.
    seen = {
        name: float(ts)
        for name, ts in seen.items()
        if current - float(ts) <= IDENTITY_PROBE_WINDOW_SEC
    }
    user = norm_username(username) if username else ""
    if user:
        seen[user] = current
    entry["usernames"] = seen
    entry["locked_until"] = 0.0

    if len(seen) > IDENTITY_PROBE_DISTINCT_LIMIT:
        entry["locked_until"] = current + IDENTITY_PROBE_LOCKOUT_SEC
        bucket[ip] = entry
        return False, IDENTITY_PROBE_LOCKOUT_SEC

    bucket[ip] = entry
    return True, None


def clear_identity_probes(hass_data: dict, *, client_ip: str) -> None:
    """Forget an IP's probe history, e.g. after it authenticates successfully."""
    _probe_bucket(hass_data).pop(client_ip or "unknown", None)
