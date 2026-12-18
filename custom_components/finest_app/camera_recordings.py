"""Camera recordings: UniFi Protect events, footage and frames for the app.

Home Assistant's unifiprotect integration already serves what the app has to
show (``/api/unifiprotect/video|thumbnail|snapshot/...``), but nothing in Home
Assistant *lists* events, counts them, or says what a camera has recorded:
the media browser only offers pre-formatted titles. These commands read
Protect through the client Home Assistant already holds
(``entry.runtime_data.api``) and hand back plain data plus signed paths the app
can fetch without its bearer token.

Commands (all ``finest_app/``):

- ``camera_overview``: every Protect camera the user may see (its entity ids,
  recording mode, last motion), today's detection counters, and the newest
  detections across those cameras.
- ``camera_events``: one page of events, newest first, filtered by camera,
  Smart/Basic/All, kinds and flag; ``before_ms`` continues a page.
- ``camera_recordings``: the spans a camera has footage for in a window.
- ``camera_media_url``: a signed clip path for a time range, or signed frame
  paths for one or more instants (scrub previews and filmstrips).

Access is exactly live access: a camera is included only when the user's Home
Assistant permissions allow reading its entity. Protect set up with the public
API key only (``api.is_public_only``) has no media and reports unsupported.

Home Assistant's video views do not answer range requests, so a clip from
them is downloaded before it plays; ``stream`` asks for the same range through
``camera_clip_stream`` instead, which plays as it downloads. ``MAX_CLIP_MS``
keeps an export short enough to be quick.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er

from . import camera_recordings_model as model

_LOGGER = logging.getLogger(__name__)

PROTECT_DOMAIN = "unifiprotect"
SIGN_TTL = timedelta(minutes=10)
THUMB_WIDTH = 360
OVERVIEW_RECENT = 30
COUNTS_CACHE_SECONDS = 20
COUNTS_CACHE_KEY = "finest_app_camera_counts_cache"

# A camera the newest detections left out (others were busier) gets its own
# newest few; looked up at most once a minute per camera.
OVERVIEW_PER_QUIET_CAMERA = 3
QUIET_CACHE_SECONDS = 60
QUIET_CACHE_KEY = "finest_app_camera_quiet_cache"


@dataclass
class ProtectCamera:
    """One Protect camera and the Home Assistant camera entities showing it."""

    data: Any  # unifiprotect ProtectData
    camera: Any  # uiprotect Camera
    entity_ids: list[str] = field(default_factory=list)
    primary_entity_id: str = ""

    @property
    def camera_id(self) -> str:
        return str(self.camera.id)

    @property
    def nvr_id(self) -> str:
        return str(self.data.api.bootstrap.nvr.id)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _dt(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def _ms(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return int(value.timestamp() * 1000)
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _protect_datas(hass: HomeAssistant) -> list[Any]:
    """Loaded unifiprotect entries that can read media."""
    out = []
    for entry in hass.config_entries.async_entries(PROTECT_DOMAIN):
        data = getattr(entry, "runtime_data", None)
        api = getattr(data, "api", None)
        if api is None or getattr(api, "bootstrap", None) is None:
            continue
        if getattr(api, "is_public_only", False):
            continue
        out.append(data)
    return out


def _any_public_only(hass: HomeAssistant) -> bool:
    for entry in hass.config_entries.async_entries(PROTECT_DOMAIN):
        api = getattr(getattr(entry, "runtime_data", None), "api", None)
        if api is not None and getattr(api, "is_public_only", False):
            return True
    return False


def _can_read(connection, entity_id: str) -> bool:
    user = getattr(connection, "user", None)
    if user is None:
        return False
    if getattr(user, "is_admin", False):
        return True
    try:
        from homeassistant.auth.permissions.const import POLICY_READ  # noqa: PLC0415

        return bool(user.permissions.check_entity(entity_id, POLICY_READ))
    except Exception:  # noqa: BLE001 - an unreadable policy is no access
        return False


@callback
def protect_cameras(hass: HomeAssistant, connection=None) -> list[ProtectCamera]:
    """Every Protect camera with at least one camera entity the user may read."""
    datas = _protect_datas(hass)
    if not datas:
        return []
    by_mac: dict[str, ProtectCamera] = {}
    for data in datas:
        for camera in data.api.bootstrap.cameras.values():
            mac = model.normalize_mac(getattr(camera, "mac", ""))
            if mac:
                by_mac[mac] = ProtectCamera(data=data, camera=camera)

    registry = er.async_get(hass)
    primary_channel: dict[str, int] = {}
    for entry in registry.entities.values():
        if entry.platform != PROTECT_DOMAIN or entry.domain != "camera":
            continue
        if entry.disabled_by is not None:
            continue
        cam = by_mac.get(model.mac_from_unique_id(entry.unique_id))
        if cam is None:
            continue
        if connection is not None and not _can_read(connection, entry.entity_id):
            continue
        cam.entity_ids.append(entry.entity_id)
        # The lowest channel (High Resolution, channel 0) names the camera;
        # the package camera (channel 3) never does if another exists.
        channel = model.channel_from_unique_id(entry.unique_id)
        rank = 99 if channel is None else (50 if channel == 3 else channel)
        if not cam.primary_entity_id or rank < primary_channel.get(cam.camera_id, 99):
            cam.primary_entity_id = entry.entity_id
            primary_channel[cam.camera_id] = rank
    return [c for c in by_mac.values() if c.entity_ids]


def _find_camera(cams: list[ProtectCamera], entity_id: str) -> ProtectCamera | None:
    for cam in cams:
        if entity_id in cam.entity_ids:
            return cam
    return None


def _unsupported_reason(hass: HomeAssistant) -> str:
    if not hass.config_entries.async_entries(PROTECT_DOMAIN):
        return "no_protect"
    if _any_public_only(hass):
        return "public_only"
    return "not_protect"


def _sign(hass: HomeAssistant, connection, path: str) -> str:
    from homeassistant.components.http.auth import async_sign_path  # noqa: PLC0415

    return async_sign_path(
        hass,
        path,
        SIGN_TTL,
        refresh_token_id=getattr(connection, "refresh_token_id", None),
    )


def _thumb_path(hass, connection, cam: ProtectCamera, event_id: str) -> str:
    return _sign(
        hass,
        connection,
        f"/api/unifiprotect/thumbnail/{cam.nvr_id}/{event_id}?width={THUMB_WIDTH}",
    )


def _iso(ms: int) -> str:
    return _dt(ms).replace(microsecond=0).isoformat()


def _clip_path(cam: ProtectCamera, start_ms: int, end_ms: int) -> str:
    return (
        f"/api/unifiprotect/video/{cam.nvr_id}/{cam.camera_id}/"
        f"{_iso(start_ms)}/{_iso(end_ms)}"
    )


def _stream_clip_path(cam: ProtectCamera, start_ms: int, end_ms: int) -> str:
    """The same range through ``camera_clip_stream``: index first, with byte
    ranges, so the app plays it while it downloads."""
    return f"/api/finest/camera_clip/{cam.nvr_id}/{cam.camera_id}/{start_ms}/{end_ms}"


def _frame_path(cam: ProtectCamera, at_ms: int, width: int) -> str:
    return (
        f"/api/unifiprotect/snapshot/{cam.nvr_id}/{cam.camera_id}/"
        f"{_iso(at_ms)}?width={int(width)}"
    )


def _event_type_enums(types: list[str]) -> list[Any]:
    from uiprotect.data import EventType  # noqa: PLC0415

    out = []
    for value in types:
        try:
            out.append(EventType(value))
        except ValueError:
            continue
    return out


async def _events_raw(
    data: Any,
    start_ms: int,
    end_ms: int,
    types: list[str],
    *,
    limit: int | None = None,
    newest_first: bool = True,
) -> list[dict[str, Any]]:
    kwargs: dict[str, Any] = {
        "start": _dt(start_ms),
        "end": _dt(end_ms),
        "types": _event_type_enums(types),
        "sorting": "desc" if newest_first else "asc",
    }
    if limit is not None:
        kwargs["limit"] = limit
    try:
        return list(await data.api.get_events_raw(**kwargs))
    except TypeError:
        # An older uiprotect without ``sorting``.
        kwargs.pop("sorting", None)
        return list(await data.api.get_events_raw(**kwargs))


def _camera_view(cam: ProtectCamera) -> dict[str, Any]:
    camera = cam.camera
    settings = getattr(camera, "recording_settings", None)
    mode = getattr(getattr(settings, "mode", None), "value", None) or (
        str(getattr(settings, "mode", "")) or None
    )
    return {
        "entity_id": cam.primary_entity_id,
        "entity_ids": sorted(cam.entity_ids),
        "name": str(getattr(camera, "name", "") or ""),
        "supported": True,
        "recording_mode": mode,
        "is_recording": bool(getattr(camera, "is_recording", False)),
        "last_motion_ms": _ms(getattr(camera, "last_motion", None)),
        "last_smart_ms": _ms(getattr(camera, "last_smart_detect", None)),
        "last_ring_ms": _ms(getattr(camera, "last_ring", None)),
    }


async def _today_counts(hass: HomeAssistant, cams: list[ProtectCamera]) -> dict[str, int]:
    """Counters since local midnight, cached briefly per camera set."""
    from homeassistant.util import dt as dt_util  # noqa: PLC0415

    start_ms = int(dt_util.start_of_local_day().timestamp() * 1000)
    end_ms = _now_ms()
    key = (start_ms, tuple(sorted(c.camera_id for c in cams)))
    cache = hass.data.setdefault(COUNTS_CACHE_KEY, {})
    hit = cache.get(key)
    if hit is not None and time.monotonic() - hit[0] < COUNTS_CACHE_SECONDS:
        return dict(hit[1])
    counts: dict[str, int] = {}
    by_data: dict[int, tuple[Any, list[str]]] = {}
    for cam in cams:
        by_data.setdefault(id(cam.data), (cam.data, []))[1].append(cam.camera_id)
    for data, ids in by_data.values():
        raws = await _events_raw(data, start_ms, end_ms, list(model.ALL_TYPES))
        for kind, n in model.count_kinds(raws, ids).items():
            counts[kind] = counts.get(kind, 0) + n
    cache.clear()
    cache[key] = (time.monotonic(), counts)
    return dict(counts)


async def _query_events(
    hass: HomeAssistant,
    connection,
    cams: list[ProtectCamera],
    *,
    start_ms: int,
    end_ms: int,
    category: str,
    kinds: list[str] | None,
    flagged: bool | None,
    limit: int,
) -> tuple[list[dict[str, Any]], bool, int | None, bool]:
    types = model.types_for_category(category)
    camera_entity = {c.camera_id: c.primary_entity_id for c in cams}
    by_id = {c.camera_id: c for c in cams}
    pairs: list[tuple[dict[str, Any], str]] = []
    saw_flag = False
    floors: list[int] = []
    seen_data: set[int] = set()
    # Protect lists every camera of an NVR at once; the wanted cameras' are
    # picked out of each page, paging back until there are enough of them.
    fetch_size = min(1000, max(limit * 4, 60))

    def keep(raws: list[dict[str, Any]]) -> list[tuple[dict[str, Any], str]]:
        return model.filter_events(raws, camera_entity, kinds=kinds, flagged=flagged)

    for cam in cams:
        if id(cam.data) in seen_data:
            continue
        seen_data.add(id(cam.data))

        async def fetch(end: int, data: Any = cam.data) -> list[dict[str, Any]]:
            return await _events_raw(data, start_ms, end, types, limit=fetch_size)

        got, floor, raws = await model.collect_newest(
            fetch, keep, end_ms=end_ms, page_size=fetch_size, want=limit
        )
        saw_flag = saw_flag or any("isFavorite" in r for r in raws)
        pairs.extend(got)
        if floor is not None:
            floors.append(floor)
    # Below the newest floor some NVR was not read: nothing there is shown
    # yet, and the page says there is more.
    floor = max(floors) if floors else None
    if floor is not None:
        pairs = [p for p in pairs if int(p[0]["start"]) >= floor]
    page, has_more, cursor = model.page_newest_first(pairs, limit)
    if floor is not None:
        has_more = True
        if cursor is None:
            cursor = floor
    events = [
        model.normalize_event(
            raw,
            entity_id,
            thumb=_thumb_path(hass, connection, by_id[str(raw.get("camera"))], str(raw["id"])),
        )
        for raw, entity_id in page
        if raw.get("id")
    ]
    return events, has_more, cursor, saw_flag


async def _with_quiet_cameras(
    hass: HomeAssistant,
    connection,
    cams: list[ProtectCamera],
    recent: list[dict[str, Any]],
    now: int,
) -> list[dict[str, Any]]:
    """``recent`` plus the newest few of each camera it left out.

    The newest detections across cameras can all belong to one busy camera,
    and a quiet one then never shows on the Cameras tab although it detected
    something today. Only cameras Protect says were active in the last day
    are looked up (``last_motion`` / ``last_smart_detect`` / ``last_ring``
    come with the bootstrap, free), each at most once a minute.
    """
    shown = {e.get("entity_id") for e in recent}
    day_ago = now - 24 * 3600 * 1000
    cache = hass.data.setdefault(QUIET_CACHE_KEY, {})
    extra: list[dict[str, Any]] = []
    for cam in cams:
        if cam.primary_entity_id in shown:
            continue
        view = _camera_view(cam)
        last = max(
            (v for v in (view["last_motion_ms"], view["last_smart_ms"], view["last_ring_ms"]) if v),
            default=None,
        )
        if last is None or last < day_ago:
            continue
        # Per caller: the events carry links signed for one person's session,
        # and the next one got to use them (INTF-17).
        key = (cam.camera_id, getattr(connection, "refresh_token_id", None))
        hit = cache.get(key)
        if hit is not None and time.monotonic() - hit[0] < QUIET_CACHE_SECONDS:
            extra.extend(hit[1])
            continue
        events, _, _, _ = await _query_events(
            hass,
            connection,
            [cam],
            start_ms=day_ago,
            end_ms=now,
            category=model.CATEGORY_ALL,
            kinds=None,
            flagged=None,
            limit=OVERVIEW_PER_QUIET_CAMERA,
        )
        stale = time.monotonic() - QUIET_CACHE_SECONDS
        for old in [k for k, (at, _events) in cache.items() if at < stale]:
            cache.pop(old, None)
        cache[key] = (time.monotonic(), events)
        extra.extend(events)
    if not extra:
        return recent
    merged = {e["id"]: e for e in [*recent, *extra]}
    return sorted(merged.values(), key=lambda e: e.get("start_ms") or 0, reverse=True)


def _send_unsupported(hass, connection, msg_id: int) -> None:
    connection.send_result(
        msg_id, {"supported": False, "reason": _unsupported_reason(hass)}
    )


@websocket_api.websocket_command(
    {vol.Required("type"): "finest_app/camera_overview", vol.Optional("username"): str}
)
@websocket_api.async_response
async def ws_camera_overview(hass, connection, msg):
    cams = protect_cameras(hass, connection)
    if not cams:
        _send_unsupported(hass, connection, msg["id"])
        return
    try:
        counts = await _today_counts(hass, cams)
        now = _now_ms()
        recent, _, _, saw_flag = await _query_events(
            hass,
            connection,
            cams,
            start_ms=now - 24 * 3600 * 1000,
            end_ms=now,
            category=model.CATEGORY_ALL,
            kinds=None,
            flagged=None,
            limit=OVERVIEW_RECENT,
        )
        recent = await _with_quiet_cameras(hass, connection, cams, recent, now)
    except Exception as err:  # noqa: BLE001 - Protect unreachable
        _LOGGER.debug("Finest: camera overview failed: %s", err)
        connection.send_error(msg["id"], "protect_unavailable", str(err))
        return
    connection.send_result(
        msg["id"],
        {
            "supported": True,
            "cameras": [_camera_view(c) for c in cams],
            "counts": counts,
            "recent": recent,
            "flag_supported": saw_flag,
            "now_ms": now,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/camera_events",
        vol.Optional("username"): str,
        vol.Optional("entity_ids"): [str],
        vol.Required("start_ms"): vol.Coerce(int),
        vol.Required("end_ms"): vol.Coerce(int),
        vol.Optional("category", default=model.CATEGORY_ALL): vol.In(model.CATEGORIES),
        vol.Optional("kinds"): [str],
        vol.Optional("flagged"): bool,
        vol.Optional("limit", default=60): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=model.MAX_EVENT_PAGE)
        ),
        vol.Optional("before_ms"): vol.Coerce(int),
    }
)
@websocket_api.async_response
async def ws_camera_events(hass, connection, msg):
    cams = protect_cameras(hass, connection)
    wanted = msg.get("entity_ids")
    if wanted:
        cams = [c for c in cams if set(wanted).intersection(c.entity_ids)]
    if not cams:
        _send_unsupported(hass, connection, msg["id"])
        return
    end_ms = msg["end_ms"]
    if msg.get("before_ms") is not None:
        end_ms = min(end_ms, msg["before_ms"] - 1)
    start_ms, end_ms = model.clamp_window(msg["start_ms"], end_ms, model.MAX_EVENT_WINDOW_MS)
    try:
        events, has_more, cursor, saw_flag = await _query_events(
            hass,
            connection,
            cams,
            start_ms=start_ms,
            end_ms=end_ms,
            category=msg["category"],
            kinds=msg.get("kinds"),
            flagged=msg.get("flagged"),
            limit=msg["limit"],
        )
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Finest: camera events failed: %s", err)
        connection.send_error(msg["id"], "protect_unavailable", str(err))
        return
    connection.send_result(
        msg["id"],
        {
            "supported": True,
            "events": events,
            "has_more": has_more,
            "next_before_ms": cursor,
            "flag_supported": saw_flag,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/camera_recordings",
        vol.Optional("username"): str,
        vol.Required("entity_id"): str,
        vol.Required("start_ms"): vol.Coerce(int),
        vol.Required("end_ms"): vol.Coerce(int),
    }
)
@websocket_api.async_response
async def ws_camera_recordings(hass, connection, msg):
    cam = _find_camera(protect_cameras(hass, connection), msg["entity_id"])
    if cam is None:
        _send_unsupported(hass, connection, msg["id"])
        return
    start_ms, end_ms = model.clamp_window(
        msg["start_ms"], msg["end_ms"], model.MAX_RECORDING_WINDOW_MS
    )
    view = _camera_view(cam)
    mode = view["recording_mode"]
    stats_video = getattr(getattr(cam.camera, "stats", None), "video", None)
    rec_start = _ms(getattr(stats_video, "recording_start", None))
    try:
        if mode in model.CONTINUOUS_MODES:
            raws = await _events_raw(
                cam.data,
                start_ms,
                end_ms,
                [
                    model.TYPE_DISCONNECT,
                    model.TYPE_CAMERA_DISCONNECTED,
                    model.TYPE_CAMERA_CONNECTED,
                ],
                newest_first=False,
            )
            offline = model.offline_gaps(raws, cam.camera_id, end_ms)
            event_spans: list[tuple[int, int]] = []
        else:
            raws = await _events_raw(
                cam.data, start_ms, end_ms, list(model.ALL_TYPES), newest_first=False
            )
            offline = []
            event_spans = [
                (int(r["start"]), int(r.get("end") or end_ms))
                for r in raws
                if str(r.get("camera") or "") == cam.camera_id and r.get("start")
            ]
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Finest: camera recordings failed: %s", err)
        connection.send_error(msg["id"], "protect_unavailable", str(err))
        return
    spans = model.recorded_spans(
        mode=mode,
        window=(start_ms, end_ms),
        recording_start_ms=rec_start,
        event_spans=event_spans,
        offline=offline,
        now_ms=_now_ms(),
    )
    connection.send_result(
        msg["id"],
        {
            "supported": True,
            "recording_mode": mode,
            "recording_start_ms": rec_start,
            "spans": spans,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/camera_media_url",
        vol.Optional("username"): str,
        vol.Required("entity_id"): str,
        vol.Required("kind"): vol.In(("clip", "frame")),
        vol.Optional("start_ms"): vol.Coerce(int),
        vol.Optional("end_ms"): vol.Coerce(int),
        vol.Optional("frames_ms"): vol.All([vol.Coerce(int)], vol.Length(max=model.MAX_FRAMES)),
        vol.Optional("width", default=640): vol.All(vol.Coerce(int), vol.Range(min=64, max=1920)),
        # A clip through camera_clip_stream (capability camera_clip_stream).
        vol.Optional("stream"): bool,
    }
)
@websocket_api.async_response
async def ws_camera_media_url(hass, connection, msg):
    cam = _find_camera(protect_cameras(hass, connection), msg["entity_id"])
    if cam is None:
        _send_unsupported(hass, connection, msg["id"])
        return
    if msg["kind"] == "clip":
        if msg.get("start_ms") is None:
            connection.send_error(msg["id"], "invalid_format", "start_ms is required")
            return
        end = msg.get("end_ms") or _now_ms()
        start_ms, end_ms = model.clamp_clip(msg["start_ms"], min(end, _now_ms()))
        stream = bool(msg.get("stream"))
        path = (_stream_clip_path if stream else _clip_path)(cam, start_ms, end_ms)
        connection.send_result(
            msg["id"],
            {
                "supported": True,
                "path": _sign(hass, connection, path),
                "stream": stream,
                "start_ms": start_ms,
                "end_ms": end_ms,
                "expires_in": int(SIGN_TTL.total_seconds()),
            },
        )
        return
    instants = msg.get("frames_ms") or (
        [msg["start_ms"]] if msg.get("start_ms") is not None else []
    )
    if not instants:
        connection.send_error(msg["id"], "invalid_format", "frames_ms is required")
        return
    connection.send_result(
        msg["id"],
        {
            "supported": True,
            "frames": [
                {"at_ms": at, "path": _sign(hass, connection, _frame_path(cam, at, msg["width"]))}
                for at in instants
            ],
            "expires_in": int(SIGN_TTL.total_seconds()),
        },
    )


COMMANDS = (
    ws_camera_overview,
    ws_camera_events,
    ws_camera_recordings,
    ws_camera_media_url,
)
