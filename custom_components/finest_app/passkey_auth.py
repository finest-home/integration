"""Platform WebAuthn passkeys for Finest app login (hard cutover from app Ed25519)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any

from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import bytes_to_base64url, base64url_to_bytes
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

CHALLENGE_TTL_SEC = 300
ENROLLMENT_TICKET_DEFAULT_USES = 1
MAX_PASSKEYS_PER_USER = 25
PASSKEYS_KEY = "passkeys"
ENROLLMENT_TICKETS_KEY = "enrollment_tickets"
CHALLENGES_DATA_KEY = "passkey_challenges"
RP_NAME = "Finest"


class PasskeyEnvironmentError(Exception):
    """Verification failed for a reason that is not credential guessing.

    An origin or RP-ID mismatch means this home does not recognise the calling
    app build — typically because the Android signing certificate is missing
    from ``android_sha256_certs`` or the apex assetlinks and this home's list
    have diverged. Every legitimate user on that build fails identically and
    repeatedly, so counting these toward the credential-guessing lockout locks
    out exactly the people who did nothing wrong. Callers must treat this as an
    operator misconfiguration: log it loudly, do not record a failure.
    """

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def client_data_origin(credential: Any) -> str:
    """Origin from ``response.clientDataJSON``, or "" if it cannot be read.

    Returning "" on anything unexpected is deliberate: a malformed payload is
    not evidence of a configuration problem, so it falls through to the normal
    verification path and is judged there.
    """
    if not isinstance(credential, dict):
        return ""
    response = credential.get("response")
    if not isinstance(response, dict):
        return ""
    raw = response.get("clientDataJSON")
    if not isinstance(raw, str) or not raw.strip():
        return ""
    try:
        parsed = json.loads(base64url_to_bytes(raw).decode("utf-8"))
    except Exception:
        return ""
    if not isinstance(parsed, dict):
        return ""
    return str(parsed.get("origin") or "").strip()


def _assert_origin_configured_and_allowed(
    credential: Any,
    origins: list[str],
    *,
    rp_id: str,
) -> None:
    """Raise :class:`PasskeyEnvironmentError` for misconfiguration, not guessing.

    Checked here rather than by inspecting py_webauthn's exception text, which
    is an unversioned implementation detail.
    """
    if not origins:
        raise PasskeyEnvironmentError("origin_not_configured", rp_id)
    origin = client_data_origin(credential)
    if not origin:
        return
    allowed = {str(o).strip().rstrip("/") for o in origins}
    if origin.rstrip("/") not in allowed:
        raise PasskeyEnvironmentError("origin_not_allowed", origin)


def _reraise_rp_id_mismatch(err: Exception, rp_id: str) -> None:
    """Promote an RP-ID hash mismatch to a configuration error.

    Unlike the origin, the RP ID is only recoverable from the authenticator
    data hash, so this one case does depend on py_webauthn's message. It is a
    narrow, additive check: an unrecognised message simply stays a credential
    failure.
    """
    if "unexpected rp id" in str(err).lower():
        raise PasskeyEnvironmentError("rp_id_mismatch", rp_id) from err


def passkey_registration_labels(
    username: str,
    *,
    home_label: str = "",
) -> tuple[str, str, str]:
    """Return ``(rp_name, user_name, user_display_name)`` for WebAuthn create.

    All nestfi homes share RP ID ``ui.nestfi.rs``. Putting the home label into
    ``rp.name`` and ``user.displayName`` is what password managers show so two
    homes do not look identical.
    """
    user = str(username or "").strip().lower()
    home = " ".join(str(home_label or "").split())
    if len(home) > 48:
        home = home[:48].rstrip()
    if user and home:
        return (f"{RP_NAME} · {home}", user, f"{user} · {home}")
    if home:
        return (f"{RP_NAME} · {home}", user, home)
    return (RP_NAME, user, user)


def new_enrollment_token() -> str:
    return secrets.token_urlsafe(32)


def hash_enrollment_token(token: str) -> str:
    digest = hashlib.sha256(token.strip().encode("utf-8")).digest()
    return base64.b64encode(digest).decode("ascii")


def enrollment_ticket_public_id(token_hash_b64: str) -> str:
    """Stable, opaque handle for a pending ticket, safe to hand to a client.

    A pending enrollment ticket has no id of its own — it is stored as the hash
    of a token only the QR carries. The app needs *something* to name when it
    asks to cancel one, so derive it: a second hash, domain-separated, so the
    handle cannot be walked back to the stored digest and a client that has the
    handle still cannot enrol with it.
    """
    digest = hashlib.sha256(
        b"finest:enrollment-ticket:" + token_hash_b64.strip().encode("utf-8")
    ).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")[:22]


def enrollment_token_matches(token: str, token_hash_b64: str) -> bool:
    try:
        expected = base64.b64decode(token_hash_b64.encode("ascii"))
    except Exception:
        return False
    actual = hashlib.sha256(token.strip().encode("utf-8")).digest()
    return hmac.compare_digest(actual, expected)


def b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def b64decode(text: str) -> bytes:
    s = (text or "").strip()
    pad = "=" * ((4 - len(s) % 4) % 4)
    return base64.urlsafe_b64decode((s + pad).encode("ascii"))


def android_apk_key_hash_origin(sha256_fingerprint: str) -> str:
    """Convert colon-hex SHA-256 cert fingerprint to WebAuthn android origin."""
    cleaned = (
        str(sha256_fingerprint or "")
        .strip()
        .replace(":", "")
        .replace(" ", "")
        .lower()
    )
    raw = bytes.fromhex(cleaned)
    return "android:apk-key-hash:" + base64.urlsafe_b64encode(raw).decode("ascii").rstrip(
        "="
    )


def expected_origins(
    rp_id: str,
    android_sha256_certs: list[str] | None = None,
    extra_https_origins: list[str] | None = None,
) -> list[str]:
    """Origins accepted during WebAuthn verify.

    Includes ``https://{rp_id}`` (what iOS reports for a native ceremony),
    any ``extra_https_origins`` (none in production since the RP ID became
    ``ui.nestfi.rs`` on every home), and Android ``apk-key-hash`` facets.
    """
    origins: list[str] = []
    seen: set[str] = set()

    def _add(origin: str) -> None:
        value = str(origin or "").strip().rstrip("/")
        if not value or value in seen:
            return
        seen.add(value)
        origins.append(value)

    host = str(rp_id or "").strip().lower()
    if host:
        _add(f"https://{host}")
    for raw in extra_https_origins or []:
        text = str(raw or "").strip()
        if not text:
            continue
        if "://" not in text:
            text = f"https://{text}"
        _add(text)
    for fp in android_sha256_certs or []:
        try:
            _add(android_apk_key_hash_origin(fp))
        except Exception:
            continue
    return origins


def user_handle_bytes(username: str, *, rp_salt: str = "") -> bytes:
    """Stable opaque handle (≤64 bytes).

    ``rp_salt`` is per home (``access_core`` on Finest installations, the
    pinned home identity salt on own homes) so the same login name on two
    homes does not share a discoverable-credential user id under the RP ID
    ``ui.nestfi.rs`` that every home uses. A shared handle would let enrolling
    on one home replace the phone's passkey for the other.
    """
    user = username.strip().lower()
    salt = str(rp_salt or "").strip().lower()
    material = f"{user}\0{salt}".encode("utf-8")
    return hashlib.sha256(material).digest()


def normalize_passkeys(entry: dict | None) -> list[dict[str, Any]]:
    if not isinstance(entry, dict):
        return []
    raw = entry.get(PASSKEYS_KEY)
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("credential_id") or "").strip()
        pk = str(item.get("public_key") or "").strip()
        if not cid or not pk:
            continue
        try:
            sign_count = int(item.get("sign_count") or 0)
        except Exception:
            sign_count = 0
        out.append(
            {
                "credential_id": cid,
                "public_key": pk,
                "sign_count": max(0, sign_count),
                "created_at": float(item.get("created_at") or 0),
                "device_label": str(item.get("device_label") or "").strip(),
                "device_id": str(item.get("device_id") or "").strip()[:64],
                "transports": [
                    str(t).strip()
                    for t in (item.get("transports") or [])
                    if str(t).strip()
                ],
            }
        )
    return out


def normalize_enrollment_tickets(entry: dict | None) -> list[dict[str, Any]]:
    if not isinstance(entry, dict):
        return []
    raw = entry.get(ENROLLMENT_TICKETS_KEY)
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    now = time.time()
    for item in raw:
        if not isinstance(item, dict):
            continue
        token_hash = str(item.get("token_hash") or "").strip()
        if not token_hash:
            continue
        try:
            uses = int(item.get("uses_remaining", 0))
        except Exception:
            uses = 0
        try:
            expires_at = float(item.get("expires_at") or 0)
        except Exception:
            expires_at = 0.0
        try:
            created_at = float(item.get("created_at") or 0)
        except Exception:
            created_at = 0.0
        if uses <= 0:
            continue
        if expires_at and expires_at < now:
            continue
        out.append(
            {
                "token_hash": token_hash,
                "uses_remaining": uses,
                "expires_at": expires_at,
                # Absent on tickets minted before this field existed; callers
                # that want a creation time fall back to the expiry.
                "created_at": created_at,
            }
        )
    return out


def set_passkeys(entry: dict, passkeys: list[dict[str, Any]]) -> None:
    entry[PASSKEYS_KEY] = list(passkeys)


def set_enrollment_tickets(entry: dict, tickets: list[dict[str, Any]]) -> None:
    entry[ENROLLMENT_TICKETS_KEY] = list(tickets)


def mint_enrollment_ticket(
    entry: dict,
    *,
    uses: int = ENROLLMENT_TICKET_DEFAULT_USES,
    valid_seconds: int = 15 * 60,
    now: float | None = None,
    replace_existing: bool = True,
) -> str:
    """Mint a ticket on ``entry`` and return the plaintext token for the QR.

    By default replaces prior tickets so regenerating a QR invalidates older
    enrollment tokens (invite model: new QR kills the previous invite).
    """
    current = now if now is not None else time.time()
    token = new_enrollment_token()
    tickets: list[dict[str, Any]] = (
        [] if replace_existing else normalize_enrollment_tickets(entry)
    )
    tickets.append(
        {
            "token_hash": hash_enrollment_token(token),
            "uses_remaining": max(1, min(5, int(uses))),
            "expires_at": current + max(60, int(valid_seconds)),
            "created_at": current,
        }
    )
    set_enrollment_tickets(entry, tickets)
    return token


def revoke_enrollment_ticket(entry: dict, ticket_id: str) -> bool:
    """Drop the pending ticket named by [ticket_id]. True when one was dropped.

    Cancelling an unclaimed QR is the whole point of listing pending invites, so
    this is the counterpart to [mint_enrollment_ticket]: after it returns True
    the token in that QR enrols nothing, whether or not it has expired yet.
    """
    wanted = str(ticket_id or "").strip()
    if not wanted:
        return False
    tickets = normalize_enrollment_tickets(entry)
    remaining = [
        ticket
        for ticket in tickets
        if enrollment_ticket_public_id(ticket["token_hash"]) != wanted
    ]
    if len(remaining) == len(tickets):
        return False
    set_enrollment_tickets(entry, remaining)
    return True


def consume_enrollment_ticket(entry: dict, token: str) -> bool:
    tickets = normalize_enrollment_tickets(entry)
    matched = False
    remaining: list[dict[str, Any]] = []
    for ticket in tickets:
        if not matched and enrollment_token_matches(token, ticket["token_hash"]):
            matched = True
            uses = int(ticket["uses_remaining"]) - 1
            if uses > 0:
                ticket = dict(ticket)
                ticket["uses_remaining"] = uses
                remaining.append(ticket)
            continue
        remaining.append(ticket)
    if not matched:
        return False
    set_enrollment_tickets(entry, remaining)
    return True


def find_passkey(entry: dict | None, credential_id: str) -> dict[str, Any] | None:
    wanted = str(credential_id or "").strip()
    if not wanted:
        return None
    for item in normalize_passkeys(entry):
        if item.get("credential_id") == wanted:
            return item
    return None


def credential_ids_from_entries(entries: list[dict | None]) -> list[str]:
    """Deduped credential ids across user rows, for a home-wide login_begin."""
    seen: set[str] = set()
    out: list[str] = []
    for entry in entries:
        for item in normalize_passkeys(entry):
            cid = str(item.get("credential_id") or "").strip()
            if not cid or cid in seen:
                continue
            seen.add(cid)
            out.append(cid)
    return out


def find_passkey_among_users(
    users: list[tuple[str, dict | None]],
    credential_id: str,
) -> tuple[str, dict, dict[str, Any]] | None:
    """Locate a credential on any user row. Used when login_begin had no username."""
    wanted = str(credential_id or "").strip()
    if not wanted:
        return None
    for key, entry in users:
        if not isinstance(entry, dict):
            continue
        found = find_passkey(entry, wanted)
        if found is not None:
            return str(key), entry, found
    return None


def upsert_passkey(
    entry: dict,
    *,
    credential_id: str,
    public_key: str,
    device_label: str = "",
    device_id: str = "",
    sign_count: int = 0,
    transports: list[str] | None = None,
    now: float | None = None,
) -> None:
    current = now if now is not None else time.time()
    keys = normalize_passkeys(entry)
    keys = [k for k in keys if k["credential_id"] != credential_id]
    keys.append(
        {
            "credential_id": credential_id,
            "public_key": public_key,
            "sign_count": max(0, int(sign_count)),
            "created_at": current,
            "device_label": (device_label or "").strip()[:80],
            "device_id": (device_id or "").strip()[:64],
            "transports": list(transports or []),
        }
    )
    # Drop oldest when over the per-user cap (storage / ops DoS bound).
    if len(keys) > MAX_PASSKEYS_PER_USER:
        keys.sort(key=lambda item: float(item.get("created_at") or 0))
        keys = keys[-MAX_PASSKEYS_PER_USER:]
    set_passkeys(entry, keys)


def update_passkey_sign_count(entry: dict, credential_id: str, sign_count: int) -> None:
    keys = normalize_passkeys(entry)
    updated = False
    for item in keys:
        if item["credential_id"] == credential_id:
            item["sign_count"] = max(0, int(sign_count))
            updated = True
            break
    if updated:
        set_passkeys(entry, keys)


def clear_passkeys(entry: dict) -> None:
    set_passkeys(entry, [])


def revoke_passkey(entry: dict, credential_id: str) -> bool:
    before = normalize_passkeys(entry)
    after = [k for k in before if k["credential_id"] != credential_id]
    if len(after) == len(before):
        return False
    set_passkeys(entry, after)
    return True


def set_passkey_device_id(entry: dict, credential_id: str, device_id: str) -> bool:
    wanted = str(credential_id or "").strip()
    did = str(device_id or "").strip()[:64]
    if not wanted or not did:
        return False
    keys = normalize_passkeys(entry)
    updated = False
    for item in keys:
        if item["credential_id"] == wanted:
            item["device_id"] = did
            updated = True
            break
    if updated:
        set_passkeys(entry, keys)
    return updated


def attach_passkey_device_id(
    entry: dict, *, device_id: str, device_label: str = ""
) -> bool:
    """Best-effort: stamp Finest install id onto a passkey that lacks one."""
    did = str(device_id or "").strip()[:64]
    if not did:
        return False
    keys = normalize_passkeys(entry)
    if any(str(k.get("device_id") or "").strip() == did for k in keys):
        return False
    unlabeled = [k for k in keys if not str(k.get("device_id") or "").strip()]
    if not unlabeled:
        return False
    label = (device_label or "").strip().casefold()
    if label:
        matches = [
            k
            for k in unlabeled
            if str(k.get("device_label") or "").strip().casefold() == label
        ]
        if len(matches) == 1:
            matches[0]["device_id"] = did
            set_passkeys(entry, keys)
            return True
    if len(unlabeled) == 1:
        unlabeled[0]["device_id"] = did
        set_passkeys(entry, keys)
        return True
    return False


def revoke_passkeys_for_device(
    entry: dict, *, device_id: str, device_label: str = ""
) -> int:
    """Revoke passkeys for an install. Prefer device_id; else unique label match."""
    did = str(device_id or "").strip()
    keys = normalize_passkeys(entry)
    if not keys:
        return 0
    drop: set[str] = set()
    if did:
        drop = {
            k["credential_id"]
            for k in keys
            if str(k.get("device_id") or "").strip() == did
        }
    if not drop:
        label = (device_label or "").strip().casefold()
        if label:
            labeled = [
                k
                for k in keys
                if str(k.get("device_label") or "").strip().casefold() == label
            ]
            if len(labeled) == 1:
                drop = {labeled[0]["credential_id"]}
    if not drop:
        return 0
    after = [k for k in keys if k["credential_id"] not in drop]
    set_passkeys(entry, after)
    return len(keys) - len(after)


def challenge_store(hass_data: dict) -> dict[str, dict[str, Any]]:
    store = hass_data.setdefault(CHALLENGES_DATA_KEY, {})
    if not isinstance(store, dict):
        store = {}
        hass_data[CHALLENGES_DATA_KEY] = store
    return store


#: Challenges kept at once, and how many of them one caller's address may
#: hold (SEC-62). A begin call is unauthenticated and each one left a record
#: for five minutes; nothing limited how many. A caller over their share loses
#: their own oldest; a full store loses its oldest, which takes many addresses
#: to turn against somebody else's sign-in.
MAX_CHALLENGES = 2000
MAX_CHALLENGES_PER_CLIENT = 24


def _prune_challenges(
    store: dict[str, dict[str, Any]], now: float, *, client: str = ""
) -> None:
    expired = [
        cid
        for cid, rec in store.items()
        if not isinstance(rec, dict) or float(rec.get("expires_at") or 0) < now
    ]
    for cid in expired:
        store.pop(cid, None)
    # Room for the one about to be added. The store is in issue order.
    if client:
        own = [cid for cid, rec in store.items() if rec.get("client") == client]
        for cid in own[: max(0, len(own) - (MAX_CHALLENGES_PER_CLIENT - 1))]:
            store.pop(cid, None)
    for cid in list(store)[: max(0, len(store) - (MAX_CHALLENGES - 1))]:
        store.pop(cid, None)


def _options_json_for_clients(options: Any) -> dict[str, Any]:
    """Serialize WebAuthn options and fill fields Flutter's passkeys package requires.

    py_webauthn omits ``transports`` on credential descriptors (valid), but
    ``CredentialType.fromJson`` casts ``transports`` to ``List`` and crashes on null.
    """
    payload = json.loads(options_to_json(options))
    for key in ("excludeCredentials", "allowCredentials"):
        creds = payload.get(key)
        if not isinstance(creds, list):
            continue
        for cred in creds:
            if isinstance(cred, dict) and not isinstance(cred.get("transports"), list):
                cred["transports"] = []
    return payload


def issue_registration_challenge(
    hass_data: dict,
    *,
    username: str,
    purpose: str,
    rp_id: str,
    exclude_credential_ids: list[str] | None = None,
    rp_salt: str = "",
    home_label: str = "",
    bound_host: str = "",
    client: str = "",
    now: float | None = None,
) -> tuple[str, dict[str, Any]]:
    """Return (challenge_id, publicKeyCredentialCreationOptions JSON dict).

    ``client`` is the caller's address as the limiters count it; it bounds how
    many live challenges that caller holds (:data:`MAX_CHALLENGES_PER_CLIENT`).

    With ``bound_host`` (host-v1, passkey_host_binding.py) the options carry
    the server's random value; the authenticator signs the challenge derived
    from it and the host, which :func:`challenge_to_verify` reproduces.
    """
    current = now if now is not None else time.time()
    store = challenge_store(hass_data)
    _prune_challenges(store, current, client=client)
    exclude = []
    for cid in exclude_credential_ids or []:
        try:
            exclude.append(PublicKeyCredentialDescriptor(id=base64url_to_bytes(cid)))
        except Exception:
            continue
    rp_name, user_name, user_display_name = passkey_registration_labels(
        username,
        home_label=home_label,
    )
    options = generate_registration_options(
        rp_id=rp_id,
        rp_name=rp_name,
        user_name=user_name or username,
        user_display_name=user_display_name or username,
        user_id=user_handle_bytes(username, rp_salt=rp_salt or rp_id),
        exclude_credentials=exclude,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.PREFERRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
    )
    challenge_id = secrets.token_urlsafe(16)
    store[challenge_id] = {
        "username": username,
        "purpose": purpose,
        "challenge": bytes_to_base64url(options.challenge),
        "rp_id": rp_id,
        "bound_host": bound_host,
        "client": client,
        "expires_at": current + CHALLENGE_TTL_SEC,
    }
    return challenge_id, _options_json_for_clients(options)


def issue_authentication_challenge(
    hass_data: dict,
    *,
    username: str,
    rp_id: str,
    allow_credential_ids: list[str],
    bound_host: str = "",
    client: str = "",
    now: float | None = None,
) -> tuple[str, dict[str, Any]]:
    """Return (challenge_id, publicKeyCredentialRequestOptions JSON dict).

    ``bound_host`` and ``client``: see :func:`issue_registration_challenge`.
    """
    current = now if now is not None else time.time()
    store = challenge_store(hass_data)
    _prune_challenges(store, current, client=client)
    allow = []
    for cid in allow_credential_ids:
        try:
            allow.append(PublicKeyCredentialDescriptor(id=base64url_to_bytes(cid)))
        except Exception:
            continue
    options = generate_authentication_options(
        rp_id=rp_id,
        allow_credentials=allow,
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    challenge_id = secrets.token_urlsafe(16)
    store[challenge_id] = {
        "username": username,
        "purpose": "login",
        "challenge": bytes_to_base64url(options.challenge),
        "rp_id": rp_id,
        "bound_host": bound_host,
        "client": client,
        "expires_at": current + CHALLENGE_TTL_SEC,
    }
    return challenge_id, _options_json_for_clients(options)


def challenge_to_verify(rec: dict[str, Any]) -> str:
    """The challenge the authenticator signed for a stored challenge record:
    the server's random value, or under host-v1 the value bound to the host
    the app reached (passkey_host_binding.bound_challenge)."""
    challenge_b64 = str(rec.get("challenge") or "")
    host = str(rec.get("bound_host") or "")
    if not host:
        return challenge_b64
    from .passkey_host_binding import bound_challenge  # noqa: PLC0415

    return bound_challenge(challenge_b64, host)


def peek_challenge(hass_data: dict, challenge_id: str) -> dict[str, Any] | None:
    store = challenge_store(hass_data)
    rec = store.get(str(challenge_id or "").strip())
    return rec if isinstance(rec, dict) else None


def take_challenge(
    hass_data: dict,
    challenge_id: str,
    *,
    purpose: str,
    username: str | None = None,
    now: float | None = None,
) -> dict[str, Any] | None:
    current = now if now is not None else time.time()
    store = challenge_store(hass_data)
    rec = store.pop(str(challenge_id or "").strip(), None)
    if not isinstance(rec, dict):
        return None
    if float(rec.get("expires_at") or 0) < current:
        return None
    if str(rec.get("purpose") or "") != purpose:
        return None
    if username is not None and str(rec.get("username") or "") != username:
        return None
    return rec


def verify_registration(
    *,
    credential: dict[str, Any],
    challenge_b64: str,
    rp_id: str,
    android_sha256_certs: list[str] | None = None,
    extra_https_origins: list[str] | None = None,
) -> dict[str, Any]:
    """Verify WebAuthn registration; return fields to persist.

    Raises :class:`PasskeyEnvironmentError` when the failure is a
    misconfiguration rather than a bad credential — see that class for why the
    distinction matters.
    """
    origins = expected_origins(
        rp_id,
        android_sha256_certs,
        extra_https_origins=extra_https_origins,
    )
    _assert_origin_configured_and_allowed(credential, origins, rp_id=rp_id)
    try:
        verified = verify_registration_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(challenge_b64),
            expected_rp_id=rp_id,
            expected_origin=origins,
            require_user_verification=True,
        )
    except Exception as err:
        _reraise_rp_id_mismatch(err, rp_id)
        raise
    transports = []
    resp = credential.get("response") if isinstance(credential, dict) else None
    if isinstance(resp, dict):
        for t in resp.get("transports") or []:
            if str(t).strip():
                transports.append(str(t).strip())
    return {
        "credential_id": bytes_to_base64url(verified.credential_id),
        "public_key": bytes_to_base64url(verified.credential_public_key),
        "sign_count": int(verified.sign_count),
        "transports": transports,
    }


def verify_authentication(
    *,
    credential: dict[str, Any],
    challenge_b64: str,
    rp_id: str,
    credential_public_key_b64: str,
    credential_current_sign_count: int,
    android_sha256_certs: list[str] | None = None,
    extra_https_origins: list[str] | None = None,
) -> int:
    """Verify assertion; return new sign_count.

    Raises :class:`PasskeyEnvironmentError` for misconfiguration rather than a
    bad credential.
    """
    origins = expected_origins(
        rp_id,
        android_sha256_certs,
        extra_https_origins=extra_https_origins,
    )
    _assert_origin_configured_and_allowed(credential, origins, rp_id=rp_id)
    try:
        verified = verify_authentication_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(challenge_b64),
            expected_rp_id=rp_id,
            expected_origin=origins,
            credential_public_key=base64url_to_bytes(credential_public_key_b64),
            credential_current_sign_count=max(0, int(credential_current_sign_count)),
            require_user_verification=True,
        )
    except Exception as err:
        _reraise_rp_id_mismatch(err, rp_id)
        raise
    return int(verified.new_sign_count)
