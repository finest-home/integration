"""Finest QR JSON payloads, PIN helpers, and PNG encoding."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

QR_VERSION = 2
PBKDF2_ITERATIONS = 100_000

# Invite PIN: 8 chars of Crockford base32 = 40 bits. A 6-digit PIN (~20 bits) was
# brute-forceable offline in seconds — the QR carries the whole encrypted envelope,
# so the GCM tag is a verification oracle and the 15-minute ticket TTL buys nothing.
# Alphabet drops I/L/O/U; those are folded into 1/1/0/V on input instead.
INVITE_PIN_LENGTH = 8
INVITE_PIN_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
INVITE_PIN_GROUP = 4
_INVITE_PIN_AMBIGUOUS = {"I": "1", "L": "1", "O": "0", "U": "V"}

# Apex enroll deep link (QR + Universal/App Links). Ceremony still hits the home
# URLs inside the encrypted envelope — clients do not POST to this path.
ENROLL_LINK_HOST = "ui.nestfi.rs"
ENROLL_LINK_ORIGIN = f"https://{ENROLL_LINK_HOST}"
ENROLL_LINK_PATH = "/enroll"

# Fixed invite / Add Device QR policy (server-enforced; not client-configurable).
INVITE_QR_VALID_SECONDS = 15 * 60
INVITE_QR_MAX_USES = 1


def normalize_invite_pin(raw: Any) -> str | None:
    """Canonical PIN (uppercase, 8 alphabet chars, no separators) or None.

    Accepts what a human plausibly types: any case, any separators, and the
    ambiguous glyphs I/L/O/U in place of 1/1/0/V. The canonical form — never the
    displayed form — is what gets fed to the KDF, on both mint and decrypt.
    """
    if raw is None:
        return None
    cleaned: list[str] = []
    for ch in str(raw):
        if "a" <= ch <= "z":
            ch = ch.upper()
        if not ("A" <= ch <= "Z" or "0" <= ch <= "9"):
            continue
        cleaned.append(_INVITE_PIN_AMBIGUOUS.get(ch, ch))
    pin = "".join(cleaned)
    if len(pin) != INVITE_PIN_LENGTH:
        return None
    if any(ch not in INVITE_PIN_ALPHABET for ch in pin):
        return None
    return pin


def generate_invite_pin() -> str:
    return "".join(secrets.choice(INVITE_PIN_ALPHABET) for _ in range(INVITE_PIN_LENGTH))


def format_invite_pin(raw: Any) -> str:
    """Display form ``XXXX-XXXX``. Cosmetic only — normalization strips the dash."""
    normalized = normalize_invite_pin(raw)
    if not normalized:
        return str(raw or "").strip()
    groups = [
        normalized[i : i + INVITE_PIN_GROUP]
        for i in range(0, INVITE_PIN_LENGTH, INVITE_PIN_GROUP)
    ]
    return "-".join(groups)


def hash_pin(pin: str, salt: bytes) -> str:
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        pin.encode("utf-8"),
        salt,
        PBKDF2_ITERATIONS,
    )
    return base64.b64encode(digest).decode("ascii")


def new_pin_salt() -> str:
    return base64.b64encode(secrets.token_bytes(16)).decode("ascii")


def compute_qr_expires_at(
    now_ts: float,
    slot: dict,
    *,
    valid_seconds: int = INVITE_QR_VALID_SECONDS,
) -> float:
    """QR validity window, capped by account expires_at when finite."""
    seconds = max(60, int(valid_seconds))
    qr_exp = now_ts + seconds
    if bool(slot.get("is_indefinite_lifetime", True)):
        return qr_exp
    account_exp = slot.get("expires_at")
    if account_exp is None:
        return qr_exp
    try:
        account_exp_f = float(account_exp)
    except (TypeError, ValueError):
        return qr_exp
    if account_exp_f <= now_ts:
        return account_exp_f
    return min(qr_exp, account_exp_f)


def _derive_key(pin: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac(
        "sha256",
        pin.encode("utf-8"),
        salt,
        PBKDF2_ITERATIONS,
        dklen=32,
    )


def _encrypt_bytes(plain: bytes, pin: str) -> dict[str, str]:
    normalized = normalize_invite_pin(pin)
    if not normalized:
        raise ValueError("invite PIN is not in canonical form")
    salt = secrets.token_bytes(16)
    nonce = secrets.token_bytes(12)
    key = _derive_key(normalized, salt)
    ciphertext = AESGCM(key).encrypt(nonce, plain, None)
    return {
        "qr_version": QR_VERSION,
        "salt": base64.b64encode(salt).decode("ascii"),
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
    }


def build_invite_qr_payload(
    local_url: str,
    remote_url: str,
    username: str,
    enrollment_token: str,
    pin: str,
) -> dict[str, Any]:
    """Invite, owner and Add Device QR: connection JSON encrypted with the PIN.

    Only the envelope goes in the QR; the PIN is for offline decryption on the
    client. The inner JSON carries a one-time passkey enrollment ticket
    (``enrollment_token``), never a Home Assistant password.
    """
    inner = {
        "local_url": local_url,
        "remote_url": remote_url,
        "username": username,
        "enrollment_token": enrollment_token,
    }
    plain = json.dumps(inner, separators=(",", ":")).encode("utf-8")
    return _encrypt_bytes(plain, pin)


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def envelope_to_enroll_url(payload: dict[str, Any]) -> str:
    """HTTPS enroll URL whose ``d`` query holds the PIN-encrypted envelope."""
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return f"{ENROLL_LINK_ORIGIN}{ENROLL_LINK_PATH}?d={_b64url_encode(raw)}"


def payload_to_qr_text(payload: dict[str, Any]) -> str:
    """QR / share string: apex enroll deep link (not raw JSON)."""
    return envelope_to_enroll_url(payload)


def encode_qr_png(qr_text: str) -> bytes:
    import qrcode

    qr = qrcode.QRCode(version=1, box_size=10, border=4)
    qr.add_data(qr_text)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    from io import BytesIO

    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def encode_qr_png_base64(qr_text: str) -> str:
    return base64.b64encode(encode_qr_png(qr_text)).decode("ascii")
