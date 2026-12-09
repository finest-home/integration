"""Auth boundary helpers for Finest HTTP/WS endpoints."""

from __future__ import annotations

import hashlib
import ipaddress
import time
from collections.abc import Callable
from typing import Any

FORGE_TOKEN_MAX_FAILURES = 10
FORGE_TOKEN_FAILURE_WINDOW_SEC = 300
FORGE_TOKEN_LOCKOUT_SEC = 900

_RATE_DATA_KEY = "forge_token_rate_limit"

# --- What the sign-in limiters may hold (SEC-62) -----------------------------
#
# The sign-in views take no login, so everything they remember is remembered
# for a stranger. Each limiter kept a dict keyed by the caller's address and
# the name they typed: a name of any length (Home Assistant takes a 16 MiB
# body) became a key, one IPv6 /64 was 2^64 different callers, the failure map
# was cleared only by a successful sign-in, and a begin call without a name
# cost nothing at all.

#: Longer than any Home Assistant login. A longer name is refused before a
#: limiter sees it; one that reaches a key anyway is hashed.
MAX_LOGIN_NAME_CHARS = 128

#: Entries one limiter map keeps. Past it, entries with nothing left to say go
#: first, then the oldest.
MAX_LIMITER_ENTRIES = 4096

#: Unauthenticated sign-in requests one address may make. A sign-in is two; a
#: household behind one address signing every phone back in is a few dozen.
AUTH_REQUEST_LIMIT = 90
AUTH_REQUEST_WINDOW_SEC = 60

_REQUEST_DATA_KEY = "auth_request_rate_limit"


def login_name_too_long(raw: Any) -> bool:
    return len(str(raw or "")) > MAX_LOGIN_NAME_CHARS


def limiter_address(raw: Any) -> str:
    """The address a limiter counts by.

    An IPv6 caller owns their whole /64 (it is what one home or one phone is
    given), so they are counted as that network; counted by address they had
    as many separate budgets as they cared to use. IPv4 and anything that is
    not an address are kept as they are, bounded in length.
    """
    text = str(raw or "").strip().lower()
    if not text:
        return "unknown"
    try:
        address = ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return text[:64]
    if address.version == 6:
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.ip_network((address, 64), strict=False))
    return str(address)


def _limiter_name(user: str) -> str:
    if len(user) <= MAX_LOGIN_NAME_CHARS:
        return user
    return "#" + hashlib.sha256(user.encode("utf-8", "replace")).hexdigest()[:32]


def _trim_limiter(bucket: dict, current: float, live: Callable[[Any, float], bool]) -> None:
    """Keep a limiter map under :data:`MAX_LIMITER_ENTRIES`."""
    if len(bucket) <= MAX_LIMITER_ENTRIES:
        return
    for key in [k for k, entry in bucket.items() if not live(entry, current)]:
        bucket.pop(key, None)
    if len(bucket) <= MAX_LIMITER_ENTRIES:
        return
    overflow = len(bucket) - (MAX_LIMITER_ENTRIES * 3) // 4

    def _locked(entry: Any) -> bool:
        try:
            return isinstance(entry, dict) and float(entry.get("locked_until") or 0) > current
        except (TypeError, ValueError):
            return False

    # Oldest first, and a standing lockout last: filling the map must not be
    # a way to lift one.
    ordered = [k for k, e in bucket.items() if not _locked(e)] + [
        k for k, e in bucket.items() if _locked(e)
    ]
    for key in ordered[:overflow]:
        bucket.pop(key, None)


def _failure_entry_live(entry: Any, current: float) -> bool:
    if not isinstance(entry, dict):
        return False
    try:
        if float(entry.get("locked_until") or 0) > current:
            return True
        return any(
            current - float(ts) <= FORGE_TOKEN_FAILURE_WINDOW_SEC
            for ts in entry.get("failures") or []
        )
    except (TypeError, ValueError):
        return False


def _probe_entry_live(entry: Any, current: float) -> bool:
    if not isinstance(entry, dict):
        return False
    try:
        if float(entry.get("locked_until") or 0) > current:
            return True
        seen = entry.get("usernames")
        return isinstance(seen, dict) and any(
            current - float(ts) <= IDENTITY_PROBE_WINDOW_SEC for ts in seen.values()
        )
    except (TypeError, ValueError):
        return False


def record_auth_request(
    hass_data: dict, *, client_ip: str, now: float | None = None
) -> tuple[bool, int | None]:
    """Count one unauthenticated sign-in request against its address.

    Asked before the body is read. The other two limiters count failures and
    distinct names; a caller who sent no name, or never finished, was counted
    by neither while each call cost a challenge record and a parse of whatever
    they sent. Returns ``(allowed, retry_after_seconds)``.
    """
    current = now if now is not None else time.time()
    bucket = hass_data.setdefault(_REQUEST_DATA_KEY, {})
    if not isinstance(bucket, dict):
        bucket = {}
        hass_data[_REQUEST_DATA_KEY] = bucket
    ip = limiter_address(client_ip)
    entry = bucket.get(ip)
    if not isinstance(entry, dict) or current - float(entry.get("since") or 0) >= AUTH_REQUEST_WINDOW_SEC:
        entry = {"since": current, "count": 0}
    entry["count"] = int(entry.get("count") or 0) + 1
    bucket.pop(ip, None)
    bucket[ip] = entry  # newest last, so the oldest is what a full map drops
    _trim_limiter(
        bucket,
        current,
        lambda e, at: isinstance(e, dict)
        and at - float(e.get("since") or 0) < AUTH_REQUEST_WINDOW_SEC,
    )
    if entry["count"] > AUTH_REQUEST_LIMIT:
        return False, max(1, int(entry["since"] + AUTH_REQUEST_WINDOW_SEC - current))
    return True, None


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
    # The login the session signed in with, not a name derived from it:
    # sorted() put "alice" before "alice@x.com", and a separate row "alice"
    # then got this session's sign-in QR (SEC-56).
    derived = {c.split("@", 1)[0].split("+", 1)[0].strip() for c in candidates if "@" in c}
    exact = sorted(c for c in candidates if c not in derived) or sorted(candidates)
    preferred = spoofed if spoofed else exact[0]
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
                return limiter_address(hop)
        return limiter_address(remote)
    return limiter_address(remote)


def _rate_key(client_ip: str, username: str, *, norm_username: Callable[[str], str]) -> str:
    ip = limiter_address(client_ip)
    user = _limiter_name(norm_username(username)) if username else ""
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
    bucket.pop(key, None)
    bucket[key] = entry
    # Only a successful sign-in ever removed an entry, so a name that never
    # signed in stayed for good (SEC-62).
    _trim_limiter(bucket, current, _failure_entry_live)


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
    ip = limiter_address(client_ip)
    entry = bucket.get(ip)
    if not isinstance(entry, dict):
        entry = {"usernames": {}, "locked_until": 0.0}
    _trim_limiter(bucket, current, _probe_entry_live)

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
    user = _limiter_name(norm_username(username)) if username else ""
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
    _probe_bucket(hass_data).pop(limiter_address(client_ip), None)
