"""Who may fetch a notification snapshot without a live session.

A doorbell (or alarm) push carries a picture the iOS notification service
extension downloads before the notification is shown. That extension is its
own process: it has no WebSocket, no refresh token, and only the access token
the app last left in the app group — which Home Assistant expires after thirty
minutes. A ring an hour after the app was last opened therefore arrived with no
picture, and whether you got one depended on nothing more than how recently the
app had been in the foreground.

So the push carries two things instead of relying on that token:

1. **A signed path** (Home Assistant's own ``authSig``), valid for as long as
   the snapshot itself is kept (``doorbell_runtime.SNAPSHOT_TTL_SECONDS``). It
   names one snapshot and expires with it.
2. **A device key requirement.** A signed path alone is a bearer capability —
   it travels through APNs, and anyone holding the URL for those five minutes
   could open the picture. :class:`FinestDoorbellSnapshotView` therefore refuses
   a signature-authenticated request that does not also present the key of a
   phone enrolled in this home (``X-Finest-Device-Key``).

The key is generated here, handed to the app once over the authenticated
WebSocket, and kept on the phone in the keychain as *this-device-only* — not
synced, not in backups. Only its SHA-256 is stored. Each record is tied to the
refresh token of the session that enrolled it, so signing that phone out, or
revoking the member (which removes their refresh tokens), retires the key with
no separate bookkeeping.

A request authenticated as a real person — a Bearer token from the app, which
is what the in-app drawer and Android use — needs no key: that person could
open the snapshot from the app anyway.

Storage: ``finest/snapshot_device_keys`` →
``{"scope": str, "devices": {"<user_id>:<device_id>": {...}}}``. ``scope`` is a
random per-home id the push carries so a phone in several homes can pick the
right key; it is an identifier, not a secret.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import time
from datetime import timedelta
from typing import Any

from homeassistant.helpers.storage import Store

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"

STORAGE_KEY = "finest/snapshot_device_keys"
STORAGE_VERSION = 1

_STORE_KEY = "snapshot_device_keys_store"
_MEM_KEY = "snapshot_device_keys"
_REFUSED_KEY = "snapshot_refusals_logged"

#: Why a phone was refused a ring's picture. Each wants a different fix, and
#: until these were logged a refused download left no trace anywhere: the ring
#: simply arrived without its picture.
REFUSED_NO_KEY = "no_key"
REFUSED_UNKNOWN_KEY = "unknown_key"
REFUSED_EXPIRED = "expired"

_REFUSAL_HINTS = {
    REFUSED_NO_KEY: (
        "the phone has no picture key for this home yet; it gets one the next "
        "time the Finest app opens this home"
    ),
    REFUSED_UNKNOWN_KEY: (
        "the phone's picture key is not enrolled here (it signed out, was "
        "removed, or the app was reinstalled); opening the Finest app on this "
        "home enrols it again"
    ),
    REFUSED_EXPIRED: (
        "the picture had expired (it is kept five minutes) or Home Assistant "
        "restarted after the ring, so the push reached the phone too late"
    ),
}

#: The header the notification service extension sends the key in.
DEVICE_KEY_HEADER = "X-Finest-Device-Key"

#: Push data keys. The extension reads all three under ``homeassistant``.
PUSH_IMAGE_BASES_KEY = "image_bases"
PUSH_KEY_SCOPE_KEY = "image_key_scope"


def fingerprint(key: str) -> str:
    """SHA-256 of a device key, hex. What is stored and what the app quotes."""
    return hashlib.sha256(str(key or "").encode("utf-8")).hexdigest()


def _store(hass) -> Store:
    root = hass.data.setdefault(DOMAIN, {})
    store = root.get(_STORE_KEY)
    if store is None:
        store = Store(hass, STORAGE_VERSION, STORAGE_KEY, private=True)
        root[_STORE_KEY] = store
    return store


async def _data(hass) -> dict[str, Any]:
    root = hass.data.setdefault(DOMAIN, {})
    data = root.get(_MEM_KEY)
    if isinstance(data, dict):
        return data
    loaded = await _store(hass).async_load()
    data = loaded if isinstance(loaded, dict) else {}
    if not isinstance(data.get("devices"), dict):
        data["devices"] = {}
    if not str(data.get("scope") or "").strip():
        data["scope"] = secrets.token_urlsafe(12)
        await _store(hass).async_save(data)
    root[_MEM_KEY] = data
    return data


def note_refused(hass, token: str, reason: str) -> bool:
    """Log, once per picture and reason, that a phone was refused it.

    The notification service extension asks every address of the home at
    once, so one ring's refusal arrives two or three times; one line is
    enough. Returns whether this call logged.
    """
    seen: dict[str, float] = hass.data.setdefault(DOMAIN, {}).setdefault(
        _REFUSED_KEY, {}
    )
    now = time.time()
    if len(seen) > 256:
        for k in [k for k, at in seen.items() if now - at > 600]:
            del seen[k]
    marker = f"{token}:{reason}"
    if marker in seen:
        return False
    seen[marker] = now
    _LOGGER.warning(
        "Finest doorbell: a phone was refused the picture of a ring (%s): %s",
        reason,
        _REFUSAL_HINTS.get(reason, reason),
    )
    return True


async def async_scope(hass) -> str:
    return str((await _data(hass))["scope"])


#: What one account may enrol (SEC-63).
MAX_DEVICE_ID_CHARS = 128
MAX_DEVICES_PER_USER = 24
MAX_FINGERPRINTS = 32
MAX_FINGERPRINT_CHARS = 128


async def async_register(
    hass,
    *,
    user_id: str,
    device_id: str,
    refresh_token_id: str,
    fingerprints: list[str] | None = None,
) -> dict[str, Any]:
    """Enrol this phone, returning ``{"scope", "key"}``.

    ``key`` is None when the phone already holds the current key — it quotes
    the fingerprints of the keys it has, and one matching means nothing needs
    to change. Rotating on every connect would work, but would leave a push
    sent a moment earlier unopenable.
    """
    user_id = str(user_id or "").strip()
    device_id = str(device_id or "").strip()
    if not user_id or not device_id:
        raise ValueError("The account or device is missing.")
    if len(device_id) > MAX_DEVICE_ID_CHARS:
        raise ValueError("The device id is too long.")
    data = await _data(hass)
    devices: dict[str, Any] = data["devices"]
    record_key = f"{user_id}:{device_id}"
    current = devices.get(record_key)
    held = {
        str(f or "").strip().lower()[:MAX_FINGERPRINT_CHARS]
        for f in (fingerprints or [])[:MAX_FINGERPRINTS]
    }

    if isinstance(current, dict) and current.get("key_hash") in held:
        if current.get("refresh_token_id") != refresh_token_id:
            # Signed in again on the same phone: same key, new session to
            # retire it with.
            current["refresh_token_id"] = refresh_token_id
            await _store(hass).async_save(data)
        return {"scope": data["scope"], "key": None}

    if not isinstance(current, dict):
        # A record per made-up device id, for as long as the caller's login
        # lived (SEC-63): the account's oldest make room.
        own = sorted(
            (float(rec.get("created_at") or 0), k)
            for k, rec in devices.items()
            if isinstance(rec, dict) and str(rec.get("user_id") or "") == user_id
        )
        for _created, old_key in own[: max(0, len(own) - (MAX_DEVICES_PER_USER - 1))]:
            devices.pop(old_key, None)
    key = secrets.token_urlsafe(32)
    devices[record_key] = {
        "user_id": user_id,
        "device_id": device_id,
        "refresh_token_id": refresh_token_id,
        "key_hash": fingerprint(key),
        "created_at": time.time(),
    }
    await _store(hass).async_save(data)
    return {"scope": data["scope"], "key": key}


async def async_forget_device(hass, device_id: str, *, user_id: str = "") -> bool:
    """Retire the keys this phone holds here. Called when it signs out.

    With ``user_id``, only that account's key for the phone: the install id
    alone is the caller's to choose.
    """
    device_id = str(device_id or "").strip()
    user_id = str(user_id or "").strip()
    if not device_id:
        return False
    data = await _data(hass)
    devices: dict[str, Any] = data["devices"]
    gone = [
        k
        for k, rec in devices.items()
        if isinstance(rec, dict)
        and rec.get("device_id") == device_id
        and (not user_id or str(rec.get("user_id") or "") == user_id)
    ]
    for k in gone:
        del devices[k]
    if gone:
        await _store(hass).async_save(data)
    return bool(gone)


async def async_verify(hass, presented: str | None, request=None) -> bool:
    """Whether ``presented`` is the key of a phone still signed in to this home.

    With ``request``, also whether that member may be reached from where the
    request came: an "Only at home" member's phone used to fetch ring and
    alarm pictures from anywhere on the signed path, which no Home Assistant
    check covers (LEADS-INTEGRATION-9).
    """
    presented = str(presented or "").strip()
    if not presented:
        return False
    wanted = fingerprint(presented)
    data = await _data(hass)
    match = None
    for rec in data["devices"].values():
        if isinstance(rec, dict) and hmac.compare_digest(
            str(rec.get("key_hash") or ""), wanted
        ):
            match = rec
    if match is None:
        return False
    refresh_token = hass.auth.async_get_refresh_token(
        str(match.get("refresh_token_id") or "")
    )
    if refresh_token is None:
        # Signed out, or the member was revoked: either way the session that
        # enrolled this phone is gone, and the key goes with it.
        return False
    user = refresh_token.user
    if not bool(
        user is not None
        and user.is_active
        and str(user.id) == str(match.get("user_id") or "")
    ):
        return False
    if request is not None and getattr(user, "local_only", False):
        from homeassistant.components.http.auth_util import (  # noqa: PLC0415
            async_user_not_allowed_do_auth,
        )

        if async_user_not_allowed_do_auth(hass, user, request):
            return False
    return True


def requires_device_key(hass, request) -> bool:
    """Whether this request got in on a signature rather than as a person.

    Keyed on *who* Home Assistant authenticated, not on whether ``authSig`` is
    in the query: an older app build sends its Bearer token along with the
    signed URL, and when that token is still fresh it is a household member
    asking, who needs no key.
    """
    from homeassistant.components.http.const import KEY_HASS_USER  # noqa: PLC0415

    user = request.get(KEY_HASS_USER)
    return user is None or bool(getattr(user, "system_generated", False))


def _sign(hass, path: str) -> str:
    """``path`` signed for the snapshot's lifetime, or ``path`` if it cannot be.

    Signed as Home Assistant's content user, never as whoever happens to be on
    the current WebSocket: a test ring from the owner's phone must not mint a
    URL that authenticates as the owner.
    """
    from . import doorbell_runtime as fdoorbellrt  # noqa: PLC0415

    try:
        from homeassistant.components.http.auth import (  # noqa: PLC0415
            STORAGE_KEY as HTTP_AUTH_KEY,
            async_sign_path,
        )

        if not hass.data.get(HTTP_AUTH_KEY):
            return path
        return async_sign_path(
            hass,
            path,
            timedelta(seconds=fdoorbellrt.SNAPSHOT_TTL_SECONDS),
            use_content_user=True,
        )
    except Exception:  # noqa: BLE001 - an unsigned path is today's behaviour
        _LOGGER.debug("Finest snapshot: could not sign %s", path, exc_info=True)
        return path


def _image_bases(hass) -> list[str]:
    """Where the home can be reached, remote first.

    Remote first because it works from anywhere; the LAN address only answers at
    home. The extension tries them together and keeps the first picture, so the
    order is a tie-break rather than a wait.
    """
    try:
        from .ws_auth import _resolve_qr_urls  # noqa: PLC0415

        local_url, remote_url, _ = _resolve_qr_urls(hass)
    except Exception:  # noqa: BLE001
        return []
    out: list[str] = []
    for url in (remote_url, local_url):
        url = str(url or "").strip().rstrip("/")
        if url and url not in out:
            out.append(url)
    return out


async def async_push_home_fields(hass) -> dict[str, Any]:
    """Which home a push came from, for a phone that belongs to several.

    The key scope is the id a phone already keeps on the home's row
    (``register_snapshot_device_key``), so the app opens the right home's alarm
    or ring. An empty answer never holds a push back.
    """
    try:
        return {PUSH_KEY_SCOPE_KEY: await async_scope(hass)}
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Finest snapshot: no key scope for the push", exc_info=True)
        return {}


async def async_push_image_fields(hass, token: str) -> dict[str, Any]:
    """The picture's keys for a push carrying snapshot ``token``.

    ``image`` is what the notification service extension fetches: signed, so it
    needs no session. ``snapshot_path`` stays unsigned — it is what the app
    reads once open, with its own token, and a signature that expires in five
    minutes has no business being kept by it. ``image_bases`` and the key scope
    let the extension reach the right home with the right key, rather than
    whichever home the app last had open.
    """
    from . import doorbell_runtime as fdoorbellrt  # noqa: PLC0415

    path = fdoorbellrt.snapshot_path(token)
    fields: dict[str, Any] = {"image": _sign(hass, path), "snapshot_path": path}
    bases = _image_bases(hass)
    if bases:
        fields[PUSH_IMAGE_BASES_KEY] = bases
    fields.update(await async_push_home_fields(hass))
    return fields
