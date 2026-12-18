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
# (installed through HACS, where no installer tools are shown) alike. Play signs
# the app with three keys ("quantum-ready" signing), and Google asks for all
# three to be registered. The apex assetlinks.json (compose nestfi-wellknown)
# lists the same three. Both lists must agree or Android sign-in fails.
DEFAULT_ANDROID_SHA256_CERTS: list[str] = [
    # Current classical key, used with the post-quantum one on Android 17+.
    "EE:91:66:62:97:C8:84:A2:0F:85:AC:EB:A4:08:C4:65:6C:75:C5:3B:9A:F1:D6:EE:20:B3:DC:22:50:ED:DF:39",
    # Current post-quantum key, Android 17+.
    "3F:A0:37:B1:3B:BF:3E:00:D4:46:43:E7:BB:98:4B:65:B7:93:E4:DA:B1:36:93:A4:D0:B7:2D:18:D2:FE:A5:7D",
    # Original classical key, which older Android versions check.
    "6F:0E:F2:D1:F9:93:B1:50:1A:5F:A5:EE:8C:48:3A:A5:B2:41:5C:55:C5:31:A8:88:F1:77:75:DA:B4:3F:E8:B1",
]

# The debug signing key, so debug builds can be tested against a home. It is
# shared by everyone who works on the app, so it is trusted
# only while ``include_debug_android_certs`` is on, a Home Assistant
# admin setting for development homes. Never enable it on a production home:
# the apex assetlinks list is the second gate, and a debug build would then
# pass both. The apex assetlinks.json lists it too.
DEBUG_ANDROID_SHA256_CERTS = [
    # Shared debug keystore (app android/app/debug-keystore.jks).
    "68:3B:DB:D5:DE:53:61:8F:C2:A7:5A:57:BD:03:18:D6:9B:15:5A:7A:CB:C4:F7:4C:BA:97:85:89:27:E1:DB:3A",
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
