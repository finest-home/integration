"""The home's own key and its registration with the Finest account service.

Every home signs three kinds of statement with an Ed25519 key it generated
itself: ``finest.register`` proves it holds the
key, ``finest.link`` is what the owner's app presents to claim the home, and
``finest.device`` vouches for one app install signed in to it. The relay then
trusts the home token, and the account service trusts these statements.

The private key lives in ``.storage/finest/home_identity`` and nowhere else.
It is deliberately absent from the config-backup store list in
backup_storage: a backup that could re-create the home's signing key would
let whoever reads it register devices for the home.
"""

from __future__ import annotations

import base64
import json
import logging
import time
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from homeassistant.core import HomeAssistant
from homeassistant.helpers import instance_id
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store

from . import finest_endpoints
from . import stats_settings as fstats

_LOGGER = logging.getLogger(__name__)

DOMAIN = "finest_app"
STORAGE_KEY_HOME_IDENTITY = "finest/home_identity"
STORE_VERSION = 1

STATEMENT_LIFETIME_S = 600
REGISTER_RETRY_S = 15 * 60
_REQUEST_TIMEOUT_S = 20


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(text: str) -> bytes:
    padded = text + ("=" * (-len(text) % 4))
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _store(hass: HomeAssistant) -> Store:
    root = hass.data.setdefault(DOMAIN, {})
    store = root.get("home_identity_store")
    if store is None:
        store = Store(
            hass, STORE_VERSION, STORAGE_KEY_HOME_IDENTITY, private=True
        )
        root["home_identity_store"] = store
    return store


def _cached(hass: HomeAssistant) -> dict[str, Any] | None:
    data = hass.data.get(DOMAIN, {}).get("home_identity")
    return data if isinstance(data, dict) else None


async def async_load(hass: HomeAssistant) -> dict[str, Any]:
    """Load the identity, generating the key on first use."""
    cached = _cached(hass)
    if cached is not None:
        return cached
    raw = await _store(hass).async_load()
    data: dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}
    if not data.get("private_key"):
        key = Ed25519PrivateKey.generate()
        data = {
            "private_key": _b64url(key.private_bytes_raw()),
            "public_key": _b64url(key.public_key().public_bytes_raw()),
            "created_at": time.time(),
            "home_id": "",
            "install_type": "",
        }
        await _store(hass).async_save(data)
        _LOGGER.info("Finest: created this home's identity for the Finest account service")
    hass.data.setdefault(DOMAIN, {})["home_identity"] = data
    return data


async def _save(hass: HomeAssistant, data: dict[str, Any]) -> None:
    # Registration works on a copy taken before its network round trip; a
    # passkey salt pinned meanwhile (webauthn_user_salt) must survive it.
    pinned = (_cached(hass) or {}).get(WEBAUTHN_SALT_KEY)
    if pinned and not data.get(WEBAUTHN_SALT_KEY):
        data = {**data, WEBAUTHN_SALT_KEY: pinned}
    hass.data.setdefault(DOMAIN, {})["home_identity"] = data
    await _store(hass).async_save(data)


WEBAUTHN_SALT_KEY = "webauthn_salt"


def webauthn_user_salt(hass: HomeAssistant, *, pin: bool = False) -> str:
    """This home's passkey user-handle salt on an own home, pinned on first use.

    Every home uses the same RP ID (``ui.nestfi.rs``), so the user handle is
    what keeps "ana" on one home from replacing "ana"'s passkey for another
    home on the same phone. The salt is the account service's home id when the
    home is registered, otherwise this home's own public key (generated at
    setup, so it exists even offline). Whichever is used first is stored with
    the identity and kept from then on, so the handle never changes when
    registration finishes later or is redone. Installations do not use this:
    they keep ``access_core`` as the salt (see session_storage).

    Sync, for the WebAuthn views. Only a registration pins (``pin=True``), so
    a registered home pins its home id, not the key it had before
    registration finished. Returns "" when the identity is not loaded yet.
    """
    data = _cached(hass)
    if not data:
        return ""
    pinned = str(data.get(WEBAUTHN_SALT_KEY) or "")
    if pinned:
        return pinned
    hid = home_id(data)
    key = public_key(data)
    if hid:
        salt = f"home:{hid}"
    elif key:
        salt = f"key:{key}"
    else:
        return ""
    if not pin:
        return salt
    updated = {**data, WEBAUTHN_SALT_KEY: salt}
    hass.data.setdefault(DOMAIN, {})["home_identity"] = updated
    try:
        hass.async_create_task(_store(hass).async_save(updated))
    except Exception:  # noqa: BLE001 - still pinned in memory; saved with the next write
        _LOGGER.debug("Finest: could not save the passkey salt yet", exc_info=True)
    return salt


def _private_key(data: dict[str, Any]) -> Ed25519PrivateKey:
    return Ed25519PrivateKey.from_private_bytes(_b64url_decode(data["private_key"]))


def public_key(data: dict[str, Any]) -> str:
    return str(data.get("public_key") or "")


def home_id(data: dict[str, Any]) -> str:
    return str(data.get("home_id") or "")


def api_url(data: dict[str, Any] | None) -> str:
    return finest_endpoints.clean_url(
        (data or {}).get("api_url"), finest_endpoints.DEFAULT_API_URL
    )


def relay_url(data: dict[str, Any] | None) -> str:
    return finest_endpoints.clean_url(
        (data or {}).get("relay_url"), finest_endpoints.DEFAULT_RELAY_URL
    )


def sign(data: dict[str, Any], typ: str, claims: dict[str, Any], *, now: float | None = None) -> str:
    """A compact JWS, ``alg: EdDSA``, with ``iat`` and ``exp`` filled in."""
    iat = int(now if now is not None else time.time())
    payload = {"iat": iat, "exp": iat + STATEMENT_LIFETIME_S, **claims}
    header = _b64url(json.dumps({"alg": "EdDSA", "typ": typ}, separators=(",", ":")).encode())
    body = _b64url(json.dumps(payload, separators=(",", ":")).encode())
    signature = _private_key(data).sign(f"{header}.{body}".encode("ascii"))
    return f"{header}.{body}.{_b64url(signature)}"


def register_statement(data: dict[str, Any], label: str = "") -> str:
    claims: dict[str, Any] = {"key": public_key(data)}
    if label:
        claims["label"] = str(label)[:80]
    return sign(data, "finest.register", claims)


def link_statement(data: dict[str, Any], instance: str = "") -> str:
    claims: dict[str, Any] = {"home": home_id(data)}
    if instance:
        claims["instance"] = str(instance)
    return sign(data, "finest.link", claims)


def device_statement(
    data: dict[str, Any], install_id: str, member: str, instance: str = ""
) -> str:
    """``instance`` is Home Assistant's own instance uuid. It outlives this key
    (removing and re-adding the integration mints a new one), so the account
    service can tell a recreated home from a new one."""
    claims: dict[str, Any] = {"home": home_id(data), "install": install_id}
    if member:
        claims["member"] = str(member)[:100]
    if instance:
        claims["instance"] = str(instance)
    return sign(data, "finest.device", claims)


async def async_instance_id(hass: HomeAssistant) -> str:
    """Home Assistant's instance uuid (``.storage/core.uuid``), for the
    statements' ``instance`` claim. Needs no telemetry consent."""
    return str(await instance_id.async_get(hass))


async def async_home_token(hass: HomeAssistant) -> str:
    options = fstats.normalize_stats_options(await fstats.get_from_global(hass))
    return str(options.get(fstats.CONF_STATS_HOME_TOKEN) or "")


def is_registered(data: dict[str, Any] | None) -> bool:
    return bool(data and data.get("home_id"))


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


async def _request(hass: HomeAssistant, method: str, url: str, *, token: str = "", body: dict | None = None):
    session = async_get_clientsession(hass)
    headers = _headers(token) if token else {"Content-Type": "application/json", "Accept": "application/json"}
    async with session.request(method, url, headers=headers, json=body, timeout=_REQUEST_TIMEOUT_S) as resp:
        text = await resp.text()
        try:
            parsed = json.loads(text) if text else {}
        except json.JSONDecodeError:
            parsed = {"message": text[:200]}
        return resp.status, parsed


async def _async_key_lost(hass: HomeAssistant, data: dict[str, Any]) -> bool:
    """Whether Finest holds no key for this installation, or another one.

    Asked once per start, and only of an installation: an own home is its key.
    No answer is not an answer: the registration then stays as it is.
    """
    runtime = hass.data.setdefault(DOMAIN, {})
    if runtime.get("home_key_checked") or data.get("install_type") != "appliance":
        return False
    token = await async_home_token(hass)
    if not token:
        return False
    try:
        status, body = await _request(hass, "GET", f"{api_url(data)}/api/v1/homes/self", token=token)
    except Exception as exc:  # noqa: BLE001 - offline at start is normal
        _LOGGER.debug("Finest: could not check this home's key (details: %s)", exc)
        return False
    if status != 200 or "hasKey" not in body:
        return False
    runtime["home_key_checked"] = True
    if not body["hasKey"]:
        return True
    # A backend from before December 2026 does not say which key it holds.
    return bool(body.get("key")) and body["key"] != public_key(data)


async def async_ensure_registered(hass: HomeAssistant, *, label: str = "") -> dict[str, Any]:
    """Make sure the account service knows this home and its key.

    An appliance already holds a home token: it attaches its key to the home
    the operator created. An own home has none: it registers itself and
    keeps the token it gets back. Both end with ``home_id`` stored. Failures
    are remembered for a while so a boot loop cannot hammer the service.

    An installation asks once per start whether Finest still holds its key: an
    operator may have cleared it, or someone with the old token may have
    attached theirs.
    """
    data = await async_load(hass)
    if is_registered(data) and data.get("key_attached") and await _async_key_lost(hass, data):
        data = {**data, "key_attached": False, "last_error": ""}
        await _save(hass, data)
    if is_registered(data) and data.get("key_attached"):
        return {"registered": True, "home_id": home_id(data), "install_type": data.get("install_type") or ""}
    last = float(data.get("last_attempt_at") or 0)
    if time.time() - last < REGISTER_RETRY_S and data.get("last_error"):
        return {"registered": False, "home_id": home_id(data), "error": data.get("last_error")}

    base = api_url(data)
    token = await async_home_token(hass)
    data = dict(data)
    data["last_attempt_at"] = time.time()
    try:
        if token:
            status, body = await _request(hass, "GET", f"{base}/api/v1/homes/self", token=token)
            if status == 401:
                raise RuntimeError("home_token_invalid")
            if status != 200:
                raise RuntimeError(f"self_failed_{status}")
            data["home_id"] = str(body.get("id") or "")
            data["install_type"] = str(body.get("installType") or "")
            if not body.get("hasKey"):
                status, body = await _request(
                    hass, "PUT", f"{base}/api/v1/homes/self/key", token=token,
                    body={"statement": register_statement(data, label)},
                )
                if status not in (200, 201):
                    raise RuntimeError(f"attach_key_failed_{status}_{body.get('message', '')}")
                data["home_id"] = str(body.get("homeId") or data["home_id"])
            elif body.get("key") and body["key"] != public_key(data):
                raise RuntimeError("other_key_attached")
        else:
            status, body = await _request(
                hass, "POST", f"{base}/api/v1/homes/register",
                body={"statement": register_statement(data, label)},
            )
            if status == 409:
                raise RuntimeError("key_already_registered")
            if status != 201:
                raise RuntimeError(f"register_failed_{status}_{body.get('message', '')}")
            data["home_id"] = str(body.get("id") or "")
            data["install_type"] = "customer"  # stored value for an own home
            options = fstats.normalize_stats_options(await fstats.get_from_global(hass))
            options[fstats.CONF_STATS_HOME_TOKEN] = str(body.get("token") or "")
            await fstats.set_on_global(hass, options)
        data["key_attached"] = True
        data["last_error"] = ""
        data["registered_at"] = time.time()
        await _save(hass, data)
        from . import cloud_services as fcloud  # noqa: PLC0415

        hass.async_create_task(fcloud.async_refresh(hass))
        _LOGGER.info(
            "Finest: this home is registered with the Finest account service (home %s)",
            data["home_id"][:8],
        )
        return {"registered": True, "home_id": data["home_id"], "install_type": data.get("install_type") or ""}
    except Exception as exc:  # noqa: BLE001 - every failure is remembered, not raised
        data["last_error"] = str(exc)[:200]
        await _save(hass, data)
        _LOGGER.warning(
            "Finest: could not register this home with the Finest account service. "
            "Finest tries again later (details: %s)",
            data["last_error"],
        )
        return {"registered": False, "home_id": home_id(data), "error": data["last_error"]}


async def async_cache_token(hass: HomeAssistant) -> str:
    """Keep the home token where the relay client reads it without a store hit."""
    token = await async_home_token(hass)
    hass.data.setdefault(DOMAIN, {})["home_token"] = token
    return token


async def async_setup(hass: HomeAssistant, *, label: str = "") -> None:
    """Load the key and the token, and register with the account service in the background."""
    await async_load(hass)
    await async_cache_token(hass)

    async def _register() -> None:
        await async_ensure_registered(hass, label=label)
        await async_cache_token(hass)

    hass.async_create_task(_register())


def state(hass: HomeAssistant) -> dict[str, Any]:
    """What the app and the panel may see: never the private key."""
    data = _cached(hass) or {}
    return {
        "home_id": home_id(data),
        "public_key": public_key(data),
        "install_type": str(data.get("install_type") or ""),
        "registered": is_registered(data) and bool(data.get("key_attached")),
        "last_error": str(data.get("last_error") or ""),
        "api_url": api_url(data),
        "relay_url": relay_url(data),
    }


async def async_forget_registration(hass: HomeAssistant) -> None:
    """Drop the remembered registration so the next attempt starts over (the key stays)."""
    data = dict(await async_load(hass))
    # webauthn_salt stays: passkeys enrolled so far were made with it.
    for key in ("home_id", "install_type", "key_attached", "last_error", "last_attempt_at", "registered_at"):
        data.pop(key, None)
    data["home_id"] = ""
    await _save(hass, data)
