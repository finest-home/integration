"""Shape a notification for the relay: the sealed plaintext and the few
plaintext ``aps`` fields iOS needs before the app's extension has decrypted
anything.

Everything the Companion-style ``data:`` block carries travels inside the
sealed part. Only sound, interruption level, category, thread id and badge
stay in the clear, because iOS acts on them even when the extension fails.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from typing import Any

from .push_e2e import b64url

# Companion-style `notify` `data:` is JSON-serialized under this root key so
# automations can mirror the Home Assistant Companion options. The app reads
# `userInfo["homeassistant"]` (iOS) or the `homeassistant` data string (Android).
HA_PAYLOAD_KEY = "homeassistant"

#: Bytes of compact plaintext JSON the sealed part may hold. APNs and FCM allow
#: 4096 bytes in all; the placeholder alert, the public aps fields and the
#: envelope framing need about 450, and base64url adds a third.
PLAINTEXT_BUDGET = 2500

INTERRUPTION_LEVELS = ("passive", "active", "time-sensitive", "critical")

#: Keys the app actually reads from the homeassistant block. Anything else is
#: the first thing dropped when a payload is too large.
APP_READ_KEYS = frozenset(
    {
        "title", "message", "subtitle", "url", "clickAction", "tag", "group",
        "push", "actions", "image", "image_bases", "image_key_scope", "slug",
        "name", "outcome", "camera_entity_id", "snapshot_path", "ring_id",
        "confirm_window_seconds", "finest_alarm", "silent", "type",
        "person_entity_id", "username", "force_logout", "access_invalidated",
        "invalidation_id", "ack_required", "account_on_hold", "hold_reason",
        "invitation_recreated", "access_restored", "owner_roles_changed",
        "invite_consumed", "doorbell_resolved", "unlocked", "entity_id",
        "automation_entity_id", "notification_key", "truncated",
    }
)

#: The ``data`` keys a signed-in household member may set when they call a
#: ``notify.<phone>`` service themselves. Home Assistant lets any user call
#: one, and the rest of APP_READ_KEYS steers the app: sign-out and hold
#: signals, doorbell and alarm state, silent delivery, and where a picture is
#: fetched from and with which key. Only Finest sends those.
MEMBER_DATA_KEYS = frozenset(
    {"subtitle", "tag", "group", "image", "entity_id", "automation_entity_id",
     "notification_key"}
)

DEFAULT_TTL_S = {"alert": 86_400, "background": 600}


LOCATION_REQUEST_MESSAGE = "request_location_update"


def is_location_request(message: Any) -> bool:
    """A message the app takes as "report your location now".

    Compared on letters and underscores only: the app trims with Dart's
    ``trim()``, which removes characters Python's ``strip()`` keeps (U+FEFF), so
    an exact comparison here let a member's padded copy through (FIX-REVIEW-5).
    """
    letters = re.sub(r"[^a-z_]", "", str(message or "").lower())
    return LOCATION_REQUEST_MESSAGE in letters


#: Finest's own notifications replace each other by tag: the alarm's
#: (``finest_alarm_<slug>``), the doorbell's, the PIN lockout's. A member's
#: notification with one of those tags replaced the real one on the phone.
RESERVED_TAG_PREFIX = "finest"
MEMBER_TAG_PREFIX = "member_"
MAX_MEMBER_TAG_CHARS = 128
MAX_MEMBER_IMAGE_CHARS = 1024


def home_image_path(image: Any) -> str | None:
    """A picture as a path on this home, or None (SEC-68).

    The phone fetches it from the home with the member's own token, so it is
    never an address of its own. The same rule as a person's picture
    (SEC-27), which this check was weaker than: no backslash ("/\\host/x" is
    //host/x to some clients), no whitespace or control character (a tab or
    newline is dropped from a URL, turning "/\t/host" into "//host").
    """
    if not isinstance(image, str) or len(image) > MAX_MEMBER_IMAGE_CHARS:
        return None
    if not image.startswith("/") or image.startswith("//") or "\\" in image:
        return None
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in image):
        return None
    return image


def _member_tag(value: Any) -> str | None:
    """A member's tag or group, kept out of Finest's own (SEC-68)."""
    if not isinstance(value, str):
        return None
    tag = value.strip()[:MAX_MEMBER_TAG_CHARS]
    if not tag or any(ord(ch) < 32 or ord(ch) == 127 for ch in tag):
        return None
    if tag.casefold().startswith(RESERVED_TAG_PREFIX):
        # Still one tag, so the member's own notifications replace each other.
        return (MEMBER_TAG_PREFIX + tag)[:MAX_MEMBER_TAG_CHARS]
    return tag


def member_data(data: dict[str, Any] | None) -> dict[str, Any]:
    """A member's notify ``data`` cut down to MEMBER_DATA_KEYS. A picture stays
    only as a path on this home ("/api/..."), never an address of its own; a
    tag or group never one of Finest's."""
    if not isinstance(data, dict):
        return {}
    out = {k: v for k, v in data.items() if k in MEMBER_DATA_KEYS}
    if "image" in out:
        image = home_image_path(out["image"])
        if image is None:
            out.pop("image")
        else:
            out["image"] = image
    for key in ("tag", "group"):
        if key in out:
            tag = _member_tag(out[key])
            if tag is None:
                out.pop(key)
            else:
                out[key] = tag
    return out


def json_safe(value: Any) -> Any:
    """Recursively coerce payload values to plain JSON types."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    return str(value)


def is_silent(data: dict[str, Any] | None) -> bool:
    """A silent push wakes the app without showing anything."""
    if not isinstance(data, dict):
        return False
    if data.get("silent"):
        return True
    push_over = data.get("push")
    if isinstance(push_over, dict):
        return push_over.get("content-available") in (1, "1", True)
    return False


def push_kind(data: dict[str, Any] | None) -> str:
    return "background" if is_silent(data) else "alert"


def thread_id(home_id: str, group: str) -> str:
    """Grouping key for iOS, hashed so the group name stays out of the clear."""
    digest = hashlib.sha256(f"{home_id}:{group}".encode("utf-8")).hexdigest()
    return digest[:16]


def _sound_from_push(push_over: dict[str, Any]) -> Any:
    snd = push_over.get("sound")
    if snd is None:
        return None
    if isinstance(snd, str):
        sound_obj: dict[str, Any] = {"name": snd}
        if push_over.get("critical") is not None:
            try:
                sound_obj["critical"] = int(push_over["critical"])
            except (TypeError, ValueError):
                pass
        if push_over.get("volume") is not None:
            try:
                sound_obj["volume"] = float(push_over["volume"])
            except (TypeError, ValueError):
                pass
        return sound_obj
    if isinstance(snd, dict):
        return dict(snd)
    return None


def _wants_critical(push_over: dict[str, Any], level: str, sound: Any) -> bool:
    """Companion rules: a critical level, a critical sound dict, or push.critical."""
    if level == "critical":
        return True
    if isinstance(sound, dict):
        try:
            if int(sound.get("critical", 0)) == 1:
                return True
        except (TypeError, ValueError):
            pass
    raw = push_over.get("critical")
    if raw in (None, 0, "0", False, ""):
        return False
    try:
        return int(raw) >= 1
    except (TypeError, ValueError):
        return bool(raw)


def _clean_sound(sound: Any, *, critical: bool, volume_default: float) -> Any:
    """Return a value the relay accepts: a name, or {name, critical, volume}."""
    if isinstance(sound, str):
        name = sound.strip()
        if not name:
            return None
        if not critical:
            return name
        return {"name": name, "critical": 1, "volume": volume_default}
    if isinstance(sound, dict):
        name = str(sound.get("name") or "").strip()
        if not name:
            return None
        out: dict[str, Any] = {"name": name}
        is_critical = critical
        try:
            is_critical = is_critical or int(sound.get("critical", 0)) == 1
        except (TypeError, ValueError):
            pass
        if is_critical:
            out["critical"] = 1
            vol = sound.get("volume", volume_default)
            try:
                out["volume"] = min(1.0, max(0.0, float(vol)))
            except (TypeError, ValueError):
                out["volume"] = volume_default
        return out
    return None


def build_public_aps(
    data: dict[str, Any] | None, *, silent: bool, home_id: str
) -> dict[str, Any]:
    """The plaintext aps fields for an alert. Empty for a silent push."""
    if silent:
        return {}
    ha = dict(data) if isinstance(data, dict) else {}
    push_over = ha.get("push") if isinstance(ha.get("push"), dict) else {}
    aps: dict[str, Any] = {}

    level = str(push_over.get("interruption-level") or "").strip().lower()
    if level in INTERRUPTION_LEVELS:
        aps["interruption-level"] = level

    sound = _sound_from_push(push_over)
    critical = _wants_critical(push_over, level, sound)
    # Explicit passive or time-sensitive levels keep their meaning; only the
    # bare push.critical flag promotes an unlevelled alert to critical.
    if critical and level in ("passive", "time-sensitive") and level != "critical":
        if not (isinstance(sound, dict) and sound.get("critical") == 1):
            critical = False
    volume_default = 1.0
    if push_over.get("volume") is not None:
        try:
            volume_default = float(push_over["volume"])
        except (TypeError, ValueError):
            volume_default = 1.0
    cleaned = _clean_sound(
        sound if sound is not None else "default",
        critical=critical,
        volume_default=volume_default,
    )
    if cleaned is not None:
        aps["sound"] = cleaned

    category = push_over.get("category")
    if isinstance(category, str) and category.strip():
        aps["category"] = category.strip()

    group = push_over.get("thread-id")
    if not (isinstance(group, str) and group.strip()):
        group = ha.get("group")
    if isinstance(group, str) and group.strip():
        aps["thread-id"] = thread_id(home_id, group.strip())

    badge = push_over.get("badge")
    if badge is not None:
        try:
            aps["badge"] = max(0, min(99_999, int(badge)))
        except (TypeError, ValueError):
            pass
    return aps


def build_plaintext(
    title: str,
    body: str,
    data: dict[str, Any] | None,
    *,
    kind: str,
    ttl: int,
    now: float | None = None,
) -> dict[str, Any]:
    """What gets sealed. The app rebuilds today's shapes from it."""
    ha: dict[str, Any] = dict(data) if isinstance(data, dict) else {}
    ha.setdefault("title", title)
    ha.setdefault("message", body)
    iat = int(now if now is not None else time.time())
    plain: dict[str, Any] = {
        "v": 1,
        "iat": iat,
        "exp": iat + max(60, int(ttl)),
        "nid": b64url(os.urandom(16)),
        "kind": kind,
        "title": str(title or ""),
        "body": str(body or ""),
        HA_PAYLOAD_KEY: json_safe(ha),
    }
    subtitle = ha.get("subtitle")
    if isinstance(subtitle, str) and subtitle.strip():
        plain["subtitle"] = subtitle.strip()
    return plain


def encode(plain: dict[str, Any]) -> bytes:
    return json.dumps(plain, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def fit_to_budget(plain: dict[str, Any], budget: int = PLAINTEXT_BUDGET) -> dict[str, Any] | None:
    """Trim, in order of least loss, until the plaintext fits. None if it never does."""
    plain = dict(plain)
    ha = dict(plain.get(HA_PAYLOAD_KEY) or {})
    plain[HA_PAYLOAD_KEY] = ha

    def fits() -> bool:
        return len(encode(plain)) <= budget

    if fits():
        return plain

    bases = ha.get("image_bases")
    if isinstance(bases, list) and len(bases) > 3:
        ha["image_bases"] = bases[:3]
        if fits():
            return plain

    for limit in (512, 256):
        if len(plain.get("body") or "") > limit:
            plain["body"] = plain["body"][:limit]
        if isinstance(ha.get("message"), str) and len(ha["message"]) > limit:
            ha["message"] = ha["message"][:limit]
        if fits():
            return plain
    if len(plain.get("title") or "") > 120:
        plain["title"] = plain["title"][:120]
        if isinstance(ha.get("title"), str):
            ha["title"] = ha["title"][:120]
        if fits():
            return plain

    actions = ha.get("actions")
    if isinstance(actions, list):
        trimmed = []
        for action in actions[:3]:
            if isinstance(action, dict):
                action = dict(action)
                if isinstance(action.get("title"), str):
                    action["title"] = action["title"][:40]
            trimmed.append(action)
        ha["actions"] = trimmed
        if fits():
            return plain

    for key in list(ha.keys()):
        if key not in APP_READ_KEYS:
            ha.pop(key, None)
    if fits():
        return plain

    plain["body"] = ""
    ha["message"] = ""
    ha["truncated"] = True
    if fits():
        return plain
    return None
