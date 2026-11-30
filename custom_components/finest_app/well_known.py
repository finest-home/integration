"""Associated-domain payloads for platform passkeys (AASA + Digital Asset Links).

This integration does **not** serve ``/.well-known``. Apple and Google only fetch
those files from the apex (``ui.nestfi.rs``), which the separate ``nestfi-wellknown``
compose service handles -- a per-home Home Assistant host is never asked for them.
Views that used to serve these payloads here were dead and have been removed.

What is still live is the *other* half of the two-gate model: the fingerprint set
this host will accept during WebAuthn verification (:func:`production_android_sha256_certs`),
and the startup diagnostic that compares it against what the apex actually publishes
(:func:`parse_assetlinks_fingerprints`, :func:`compare_android_fingerprints`).
Both gates must agree or Android login fails silently.

The builders for the payloads themselves (the shapes the apex must publish) live
with the tests, in ``tests/oracles/apex_files.py``, which use them to prove the
parser above agrees with a known-good document.
"""

from __future__ import annotations

from typing import Any

DEFAULT_BUNDLE_ID = "com.finest.app"
# Google Play had com.finest.app taken; iOS keeps it as the bundle id.
DEFAULT_ANDROID_PACKAGE = "com.finest.home.app"

# Production signing fingerprints of the Finest Android app, built in so every
# home trusts the same store build: Finest installations and own homes
# (installed through HACS, where no installer tools are shown) alike. It is
# empty because the app is not on Google Play yet. After the first Play upload
# (launch checklist item 27), add the Play app-signing certificate's SHA-256
# from Play Console (Setup, App integrity) and the upload certificate's SHA-256
# here, and add the same two to the apex assetlinks.json (compose
# nestfi-wellknown). Both lists must agree or Android sign-in fails.
DEFAULT_ANDROID_SHA256_CERTS: list[str] = []

# Debug signing keys, so debug builds can be tested against a home. They are
# public knowledge (anyone with the app source has the shared one), so they are
# trusted only while ``include_debug_android_certs`` is on, a Home Assistant
# admin setting for development homes. Never enable it on a production home:
# the apex assetlinks list is the second gate, and a debug build would then
# pass both. Same two fingerprints as the apex assetlinks.json lists.
DEBUG_ANDROID_SHA256_CERTS = [
    # Shared debug keystore (app android/app/debug-keystore.jks).
    "68:3B:DB:D5:DE:53:61:8F:C2:A7:5A:57:BD:03:18:D6:9B:15:5A:7A:CB:C4:F7:4C:BA:97:85:89:27:E1:DB:3A",
    # Legacy HQ debug keystore (older debug installs).
    "A2:E3:F1:6E:13:22:4E:23:5F:47:99:5D:84:21:4E:63:5E:AB:46:50:DC:88:20:5B:DD:FA:00:B9:28:FD:20:FC",
]


def merge_android_sha256_certs(*groups: list[str] | None) -> list[str]:
    """Dedupe fingerprints (case-insensitive) preserving first-seen order."""
    out: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for raw in group or []:
            fp = str(raw or "").strip()
            if not fp:
                continue
            key = fp.upper()
            if key in seen:
                continue
            seen.add(key)
            out.append(fp)
    return out


def production_android_sha256_certs(
    configured: list[str] | None = None,
    *,
    include_debug: bool = False,
) -> list[str]:
    """Certs for assetlinks + WebAuthn android origins."""
    groups: list[list[str] | None] = [DEFAULT_ANDROID_SHA256_CERTS, configured]
    if include_debug:
        groups.append(DEBUG_ANDROID_SHA256_CERTS)
    return merge_android_sha256_certs(*groups)


LOGIN_CREDS_RELATION = "delegate_permission/common.get_login_creds"


def normalize_fingerprint(value: Any) -> str:
    """Uppercase colon-hex form, or "" when the value is not a fingerprint.

    Apex payloads are hand-maintained, so case and stray whitespace vary. Two
    spellings of the same certificate must not read as a mismatch.
    """
    fp = str(value or "").strip().upper()
    if not fp:
        return ""
    compact = fp.replace(":", "")
    if len(compact) != 64 or any(c not in "0123456789ABCDEF" for c in compact):
        return ""
    return ":".join(compact[i : i + 2] for i in range(0, 64, 2))


def parse_assetlinks_fingerprints(
    payload: Any,
    *,
    package_name: str = DEFAULT_ANDROID_PACKAGE,
) -> list[str]:
    """Fingerprints the apex grants ``package_name`` for passkey login.

    Only statements carrying ``get_login_creds`` count. A statement that grants
    ``handle_all_urls`` alone lets the app open links but will not satisfy
    Credential Manager, and treating it as sufficient would report a working
    configuration for a home where every Android login fails.
    """
    if not isinstance(payload, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for statement in payload:
        if not isinstance(statement, dict):
            continue
        relations = statement.get("relation")
        if not isinstance(relations, list):
            continue
        if LOGIN_CREDS_RELATION not in {str(r).strip() for r in relations}:
            continue
        target = statement.get("target")
        if not isinstance(target, dict):
            continue
        if str(target.get("namespace") or "").strip() != "android_app":
            continue
        if str(target.get("package_name") or "").strip() != package_name.strip():
            continue
        fps = target.get("sha256_cert_fingerprints")
        if not isinstance(fps, list):
            continue
        for raw in fps:
            fp = normalize_fingerprint(raw)
            if fp and fp not in seen:
                seen.add(fp)
                out.append(fp)
    return out


def compare_android_fingerprints(
    apex_fingerprints: list[str] | None,
    home_fingerprints: list[str] | None,
) -> dict[str, list[str]]:
    """Diff the two gates' certificate lists.

    The two directions are different faults with different symptoms, so they
    are reported separately rather than as one "mismatch":

    ``only_on_home``
        The home would accept an assertion the OS will never produce, because
        the apex does not authorize that certificate. Credential Manager
        refuses before any request is sent, so nothing appears in the hub log.

    ``only_on_apex``
        The OS lets the ceremony start and the user approves it, then the home
        rejects the origin. This is the one users experience as a broken
        biometric prompt.
    """
    apex = [normalize_fingerprint(fp) for fp in apex_fingerprints or []]
    home = [normalize_fingerprint(fp) for fp in home_fingerprints or []]
    apex_set = {fp for fp in apex if fp}
    home_set = {fp for fp in home if fp}
    return {
        "shared": sorted(apex_set & home_set),
        "only_on_apex": sorted(apex_set - home_set),
        "only_on_home": sorted(home_set - apex_set),
    }
