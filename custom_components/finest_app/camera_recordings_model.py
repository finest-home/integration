"""Pure helpers behind camera_recordings.py: no Home Assistant imports.

UniFi Protect hands back raw event dicts (``ProtectApiClient.get_events_raw``)
with millisecond epoch times and camelCase keys. Everything here turns those
into the small, stable shape the app reads, and decides the few questions that
have to be answered the same way everywhere: which detection an event *is*,
which motion events are only the shadow of a smart detection, what a camera
has actually recorded, and where a page of events ends.

Kept free of Home Assistant so the unit tests load it directly.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Iterable

# Raw Protect event types (uiprotect ``EventType`` values) the app shows.
TYPE_MOTION = "motion"
TYPE_RING = "ring"
TYPE_SMART_ZONE = "smartDetectZone"
TYPE_SMART_LINE = "smartDetectLine"
TYPE_SMART_AUDIO = "smartAudioDetect"
TYPE_DISCONNECT = "disconnect"
TYPE_CAMERA_DISCONNECTED = "cameraDisconnected"
TYPE_CAMERA_CONNECTED = "cameraConnected"

SMART_TYPES = (TYPE_SMART_ZONE, TYPE_SMART_LINE, TYPE_SMART_AUDIO)
ALL_TYPES = (TYPE_MOTION, TYPE_RING, *SMART_TYPES)

CATEGORY_SMART = "smart"
CATEGORY_BASIC = "basic"
CATEGORY_ALL = "all"
CATEGORIES = (CATEGORY_SMART, CATEGORY_BASIC, CATEGORY_ALL)

KIND_MOTION = "motion"
KIND_RING = "ring"
KIND_SOUND = "sound"

# Protect smart-detect object types -> the app's kind ids. Audio alarms
# (``alrm*``) all read as "sound" in the app; anything unknown is passed
# through so a new Protect type still shows (the app falls back to Motion's
# icon and the raw label).
_SMART_KIND = {
    "person": "person",
    "vehicle": "vehicle",
    "car": "vehicle",
    "animal": "animal",
    "pet": "animal",
    "package": "package",
    "licensePlate": "license_plate",
    "face": "face",
}

# Recording modes that keep footage between detections.
CONTINUOUS_MODES = ("always", "adaptive", "schedule")

# Longest window one query may cover, and the longest clip one URL may ask
# Protect to export (an export is built on demand, so a long one is slow).
MAX_EVENT_WINDOW_MS = 31 * 24 * 3600 * 1000
MAX_RECORDING_WINDOW_MS = 8 * 24 * 3600 * 1000
MAX_CLIP_MS = 10 * 60 * 1000
MAX_EVENT_PAGE = 200

# How many times one request may page back through an NVR's events looking
# for the cameras asked for (each page is up to 1000 events across all of the
# NVR's cameras).
MAX_SCAN_ROUNDS = 6
MAX_FRAMES = 24


def mac_from_unique_id(unique_id: str | None) -> str:
    """The camera MAC in a unifiprotect camera entity's unique_id.

    The entity unique_id is ``{mac}_{channel}`` with an optional
    ``_insecure`` suffix (RTSP rather than RTSPS). Returned upper case without
    separators, the form ``normalize_mac`` gives a camera's own MAC.
    """
    if not unique_id:
        return ""
    head = str(unique_id).split("_", 1)[0]
    return normalize_mac(head)


def normalize_mac(mac: str | None) -> str:
    if not mac:
        return ""
    return "".join(ch for ch in str(mac) if ch.isalnum()).upper()


def channel_from_unique_id(unique_id: str | None) -> int | None:
    """The channel id in ``{mac}_{channel}[_insecure]``, or None."""
    if not unique_id:
        return None
    parts = str(unique_id).split("_")
    if len(parts) < 2:
        return None
    try:
        return int(parts[1])
    except ValueError:
        return None


def smart_types_of(raw: dict[str, Any]) -> list[str]:
    types = raw.get("smartDetectTypes") or []
    return [str(t) for t in types if t]


def event_kinds(raw: dict[str, Any]) -> list[str]:
    """Every kind an event carries, primary first, without duplicates."""
    etype = raw.get("type")
    if etype == TYPE_RING:
        return [KIND_RING]
    out: list[str] = []
    for smart in smart_types_of(raw):
        kind = _SMART_KIND.get(smart)
        if kind is None:
            kind = KIND_SOUND if smart.startswith("alrm") else smart
        if kind not in out:
            out.append(kind)
    if out:
        return out
    if etype == TYPE_SMART_AUDIO:
        return [KIND_SOUND]
    return [KIND_MOTION]


def is_shadow_motion(raw: dict[str, Any]) -> bool:
    """A motion event that only frames a smart detection listed separately.

    Protect records the motion that triggered a smart detection as its own
    event and links it (``smartDetectEvents``); Home Assistant's media browser
    drops it, and so do we, or every person would show twice.
    """
    return raw.get("type") == TYPE_MOTION and bool(raw.get("smartDetectEvents"))


def types_for_category(category: str | None) -> list[str]:
    if category == CATEGORY_SMART:
        return [TYPE_RING, *SMART_TYPES]
    if category == CATEGORY_BASIC:
        return [TYPE_MOTION]
    return list(ALL_TYPES)


def clamp_window(start_ms: int, end_ms: int, max_ms: int) -> tuple[int, int]:
    """Order the two ends and keep at most ``max_ms``, counted back from end."""
    start_ms, end_ms = int(start_ms), int(end_ms)
    if end_ms < start_ms:
        start_ms, end_ms = end_ms, start_ms
    if end_ms - start_ms > max_ms:
        start_ms = end_ms - max_ms
    return start_ms, end_ms


def clamp_clip(start_ms: int, end_ms: int) -> tuple[int, int]:
    """A clip window: at least one second, at most ``MAX_CLIP_MS``."""
    start_ms, end_ms = clamp_window(start_ms, end_ms, MAX_CLIP_MS)
    if end_ms - start_ms < 1000:
        end_ms = start_ms + 1000
    return start_ms, end_ms


def normalize_event(
    raw: dict[str, Any],
    entity_id: str,
    *,
    thumb: str | None = None,
) -> dict[str, Any]:
    """The app's event shape. ``end_ms`` is None while the event is ongoing."""
    kinds = event_kinds(raw)
    end = raw.get("end")
    out: dict[str, Any] = {
        "id": str(raw.get("id") or ""),
        "entity_id": entity_id,
        "type": str(raw.get("type") or ""),
        "start_ms": int(raw.get("start") or 0),
        "end_ms": int(end) if end is not None else None,
        "kind": kinds[0],
        "kinds": kinds,
        "score": int(raw.get("score") or 0),
    }
    if thumb:
        out["thumb"] = thumb
    # Protect's private API marks a user-flagged event on some firmware; the
    # app only offers the Flagged filter once it has seen the key.
    if "isFavorite" in raw:
        out["flagged"] = bool(raw.get("isFavorite"))
    return out


def filter_events(
    raws: Iterable[dict[str, Any]],
    camera_entity: dict[str, str],
    *,
    kinds: Iterable[str] | None = None,
    flagged: bool | None = None,
) -> list[tuple[dict[str, Any], str]]:
    """Raw events the caller may see, as ``(raw, entity_id)`` pairs.

    ``camera_entity`` maps a Protect camera id to the entity id reported for
    it; events of any other camera (one the user cannot read, or not on the
    tab) are dropped, as are shadow motion events and events with no start.
    ``kinds`` keeps events carrying any of those kinds.
    """
    wanted = {str(k) for k in kinds} if kinds else None
    out: list[tuple[dict[str, Any], str]] = []
    for raw in raws:
        if raw.get("start") is None:
            continue
        entity_id = camera_entity.get(str(raw.get("camera") or ""))
        if entity_id is None:
            continue
        if is_shadow_motion(raw):
            continue
        if wanted is not None and not wanted.intersection(event_kinds(raw)):
            continue
        if flagged is not None and bool(raw.get("isFavorite")) != flagged:
            continue
        out.append((raw, entity_id))
    return out


async def collect_newest(
    fetch: Callable[[int], Awaitable[list[dict[str, Any]]]],
    keep: Callable[[list[dict[str, Any]]], list[tuple[dict[str, Any], str]]],
    *,
    end_ms: int,
    page_size: int,
    want: int,
    max_rounds: int = MAX_SCAN_ROUNDS,
) -> tuple[list[tuple[dict[str, Any], str]], int | None, list[dict[str, Any]]]:
    """Pages back through one NVR's events until ``want`` of them pass ``keep``.

    Protect's event list cannot be asked for one camera: it returns the newest
    ``page_size`` events of every camera on the NVR, and the wanted camera's
    are picked out afterwards. A quiet camera next to busy ones used to get
    nothing from that single page, reported as the end of its history. This
    keeps asking for the page before the oldest one returned (``fetch(end)``,
    newest first) until enough are kept, the window runs out (a short page),
    or ``max_rounds`` pages were read.

    Returns the kept pairs, the *floor* -- the start (ms) below which events
    were not read, or None when the window was read to its start -- and every
    raw event seen.
    """
    pairs: list[tuple[dict[str, Any], str]] = []
    seen_ids: set[Any] = set()
    seen: list[dict[str, Any]] = []
    end = end_ms
    oldest = end_ms
    for _ in range(max(1, max_rounds)):
        raws = await fetch(end)
        fresh = [r for r in raws if r.get("id") is None or r.get("id") not in seen_ids]
        seen_ids.update(r.get("id") for r in raws if r.get("id") is not None)
        seen.extend(fresh)
        pairs.extend(keep(fresh))
        if len(raws) < page_size:
            return pairs, None, seen
        oldest = min(int(r.get("start") or end) for r in raws)
        if len(pairs) >= want:
            return pairs, oldest, seen
        # The oldest start again (others may share it; repeats are dropped
        # above), or just under it once a page brought nothing new.
        nxt = oldest if fresh else oldest - 1
        end = nxt if nxt < end else end - 1
    return pairs, oldest, seen


def page_newest_first(
    pairs: list[tuple[dict[str, Any], str]], limit: int
) -> tuple[list[tuple[dict[str, Any], str]], bool, int | None]:
    """Newest ``limit`` pairs, whether more remain, and the next cursor.

    The cursor is the start of the oldest event returned; the next page asks
    for events that started strictly before it.
    """
    ordered = sorted(pairs, key=lambda p: int(p[0].get("start") or 0), reverse=True)
    limit = max(1, min(int(limit), MAX_EVENT_PAGE))
    page = ordered[:limit]
    has_more = len(ordered) > limit
    cursor = int(page[-1][0]["start"]) if page else None
    return page, has_more, cursor


def count_kinds(
    raws: Iterable[dict[str, Any]], camera_ids: Iterable[str] | None = None
) -> dict[str, int]:
    """Today's counters: every motion event, every ring, every smart kind.

    Motion counts every motion event, shadow or not (Protect's own counter
    does); a smart detection adds one to each kind it carries.
    """
    allowed = {str(c) for c in camera_ids} if camera_ids is not None else None
    counts: dict[str, int] = {}
    for raw in raws:
        if allowed is not None and str(raw.get("camera") or "") not in allowed:
            continue
        etype = raw.get("type")
        if etype == TYPE_MOTION:
            keys = [KIND_MOTION]
        elif etype == TYPE_RING:
            keys = [KIND_RING]
        elif etype in SMART_TYPES:
            keys = [k for k in event_kinds(raw) if k != KIND_MOTION]
        else:
            continue
        for key in keys:
            counts[key] = counts.get(key, 0) + 1
    return counts


def merge_spans(spans: Iterable[tuple[int, int]], join_gap_ms: int = 0) -> list[list[int]]:
    """Sorted, merged ``[start, end]`` spans; gaps up to ``join_gap_ms`` close."""
    cleaned = sorted((int(a), int(b)) for a, b in spans if b > a)
    out: list[list[int]] = []
    for a, b in cleaned:
        if out and a <= out[-1][1] + join_gap_ms:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def subtract_spans(
    span: tuple[int, int], holes: Iterable[tuple[int, int]]
) -> list[list[int]]:
    """``span`` with every hole cut out."""
    pieces = [[int(span[0]), int(span[1])]]
    for ha, hb in merge_spans(holes):
        nxt: list[list[int]] = []
        for a, b in pieces:
            if hb <= a or ha >= b:
                nxt.append([a, b])
                continue
            if ha > a:
                nxt.append([a, ha])
            if hb < b:
                nxt.append([hb, b])
        pieces = nxt
    return [p for p in pieces if p[1] > p[0]]


def offline_gaps(
    raws: Iterable[dict[str, Any]], camera_id: str, window_end_ms: int
) -> list[tuple[int, int]]:
    """When a camera was offline, from its disconnect/connect events.

    A ``disconnect`` / ``cameraDisconnected`` event opens a gap and the next
    ``cameraConnected`` closes it; a gap still open runs to the window's end.
    Disconnect events that carry their own ``end`` close themselves.
    """
    marks = sorted(
        (r for r in raws if str(r.get("camera") or "") == str(camera_id)),
        key=lambda r: int(r.get("start") or 0),
    )
    gaps: list[tuple[int, int]] = []
    open_at: int | None = None
    for raw in marks:
        etype = raw.get("type")
        start = int(raw.get("start") or 0)
        if etype in (TYPE_DISCONNECT, TYPE_CAMERA_DISCONNECTED):
            end = raw.get("end")
            if end is not None and int(end) > start:
                gaps.append((start, int(end)))
            elif open_at is None:
                open_at = start
        elif etype == TYPE_CAMERA_CONNECTED and open_at is not None:
            gaps.append((open_at, start))
            open_at = None
    if open_at is not None:
        gaps.append((open_at, int(window_end_ms)))
    return gaps


def recorded_spans(
    *,
    mode: str | None,
    window: tuple[int, int],
    recording_start_ms: int | None,
    event_spans: Iterable[tuple[int, int]],
    offline: Iterable[tuple[int, int]] = (),
    now_ms: int | None = None,
) -> list[list[int]]:
    """What a camera has footage for inside ``window``.

    Protect has no "list recordings" call, so this is inferred: a camera that
    records continuously has footage from its oldest retained recording on,
    minus the times it was offline; one that records on detections only has
    footage for its events (padded a little, as Protect keeps pre/post roll).
    """
    start, end = int(window[0]), int(window[1])
    if now_ms is not None:
        end = min(end, int(now_ms))
    if end <= start:
        return []
    if mode in CONTINUOUS_MODES:
        first = max(start, int(recording_start_ms)) if recording_start_ms else start
        if first >= end:
            return []
        return subtract_spans((first, end), offline)
    if mode == "never":
        return []
    padded = (
        (max(start, a - 2000), min(end, (b if b else end) + 2000))
        for a, b in event_spans
    )
    return merge_spans(padded, join_gap_ms=1000)
