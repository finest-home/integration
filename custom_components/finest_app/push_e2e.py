"""Seal a push payload to one app install (finest-push v1).

The relay forwards what it cannot read. Each install holds an X25519 key pair;
the home only ever stores the public half, so neither HA backups nor Finest
config backups can leak anything that opens a notification. One ephemeral
sender key per message, HKDF-SHA256 to an AES-256-GCM key, the header bound
as associated data. ``push-e2e-vectors.json`` in the tests pins the exact bytes
the app and the extension must agree with.
"""

from __future__ import annotations

import base64
import hashlib
import os

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

VERSION = "v1"
INFO = b"finest-push v1"
PUBLIC_KEY_LEN = 32


class SealError(ValueError):
    """The recipient key is unusable."""


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def b64url_decode(text: str) -> bytes:
    padded = text + ("=" * (-len(text) % 4))
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def public_key_bytes(pub_b64url: str) -> bytes:
    try:
        raw = b64url_decode(str(pub_b64url or "").strip())
    except (ValueError, UnicodeEncodeError) as exc:
        raise SealError("push public key is not base64url") from exc
    if len(raw) != PUBLIC_KEY_LEN:
        raise SealError("push public key must be 32 raw X25519 bytes")
    return raw


def kid(pub_b64url: str) -> str:
    """Short id of a recipient key: the app reports it back so a stale key is visible."""
    return b64url(hashlib.sha256(public_key_bytes(pub_b64url)).digest()[:8])


def _derive(shared: bytes, epk: bytes, pk: bytes) -> bytes:
    if shared == bytes(PUBLIC_KEY_LEN):
        raise SealError("degenerate X25519 shared secret")
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=epk + pk, info=INFO
    ).derive(shared)


def seal(
    pub_b64url: str,
    plaintext: bytes,
    *,
    _ephemeral: X25519PrivateKey | None = None,
    _nonce: bytes | None = None,
) -> str:
    """Return ``v1.<kid>.<epk>.<nonce||ct||tag>``.

    The two private keyword arguments exist for the interop vectors only; a
    caller never passes them.
    """
    pk = public_key_bytes(pub_b64url)
    recipient = X25519PublicKey.from_public_bytes(pk)
    esk = _ephemeral or X25519PrivateKey.generate()
    epk = esk.public_key().public_bytes_raw()
    key = _derive(esk.exchange(recipient), epk, pk)
    header = f"{VERSION}.{kid(pub_b64url)}.{b64url(epk)}"
    nonce = _nonce if _nonce is not None else os.urandom(12)
    if len(nonce) != 12:
        raise SealError("nonce must be 12 bytes")
    sealed = AESGCM(key).encrypt(nonce, plaintext, header.encode("ascii"))
    return f"{header}.{b64url(nonce + sealed)}"
