"""Protect clips the app can play while they download (``camera_clip_stream``).

Home Assistant's ``/api/unifiprotect/video/...`` views pass Protect's export
through as one plain response: index (``moov``) last, no byte ranges. A player
cannot start before the index, so the app downloaded the whole clip first;
over a remote connection that was the wait, a minute for a long event.

These views fetch the export from Protect on the home network (seconds), and
serve it index first (``mp4_faststart``, no copy) with byte ranges:

- the player starts on the first bytes and asks for any part by range;
- a download cut off partway carries on from where it stopped
  (``Range: bytes=<received>-``) instead of starting over.

Exports are kept on disk while they are in use and a while after
(``CLIP_IDLE``, at most ``MAX_BYTES`` together), so the player's range
requests and a resumed download never ask Protect again.

Access is the camera's: the request's user must be allowed to read one of
its camera entities, as for ``camera_media_url`` (``camera_recordings``).
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant

from . import camera_recordings as rec
from . import camera_recordings_model as model
from . import mp4_faststart as fs

_LOGGER = logging.getLogger(__name__)

DATA_KEY = "finest_app_clip_store"
CLIP_IDLE = 10 * 60  # seconds an unused export is kept
MAX_BYTES = 768 * 1024 * 1024
MAX_EXPORTS = 2  # exports fetched from Protect at once
# Protect prepares and sends a ten-minute export (the longest asked for) well
# inside this; past it the export is taken as lost.
EXPORT_TIMEOUT = 240
CHUNK = 256 * 1024


@dataclass
class _Clip:
    key: str
    path: Path
    camera_id: str = ""
    layout: fs.Layout | None = None
    error: str | None = None
    task: asyncio.Task | None = None
    readers: int = 0
    used: float = field(default_factory=time.monotonic)
    started: float = field(default_factory=time.monotonic)
    # The export as it comes from Protect (camera_clip_status).
    received: int = 0
    total: int = 0

    @property
    def size(self) -> int:
        return self.layout.total if self.layout is not None else 0


# Async (step, received, total) as Protect's export comes in; total is 0
# when Protect sends no length.
Progress = Callable[[int, int, int], Awaitable[None]]
Fetch = Callable[[Path, Progress], Awaitable[None]]


class ClipStore:
    """Exports on disk, one per clip, shared by every request for it."""

    def __init__(self, hass: HomeAssistant, folder: Path) -> None:
        self._hass = hass
        self._folder = folder
        self._clips: dict[str, _Clip] = {}
        self._exports = asyncio.Semaphore(MAX_EXPORTS)

    def status(self, key: str) -> dict[str, Any]:
        """Where clip [key] is, for an app waiting for its first byte:
        ``preparing`` (Protect has sent nothing yet), ``downloading`` (from
        Protect, ``received`` of ``total``), ``ready``, ``failed``, or
        ``unknown`` (not asked for yet)."""
        clip = self._clips.get(key)
        if clip is None:
            return {"state": "unknown"}
        if clip.error is not None:
            state = "failed"
        elif clip.layout is not None:
            state = "ready"
        elif clip.received > 0:
            state = "downloading"
        else:
            state = "preparing"
        return {
            "state": state,
            "received": clip.received,
            "total": clip.total,
            "elapsed_ms": int((time.monotonic() - clip.started) * 1000),
        }

    def camera_of(self, key: str) -> str | None:
        """The camera of clip [key] when it is here or on its way."""
        clip = self._clips.get(key)
        if clip is None or clip.error is not None:
            return None
        return clip.camera_id

    async def acquire(self, key: str, camera_id: str, fetch: Fetch) -> _Clip:
        """The clip [key] of [camera_id], fetched with [fetch] unless it is
        here or on its way. Pair with [release]."""
        clip = self._clips.get(key)
        if clip is None or clip.error is not None:
            clip = _Clip(key, self._folder / f"{key}.mp4", camera_id)
            self._clips[key] = clip
            # Not tied to the request: a player that hung up (a seek, a
            # dropped connection) comes back to the same export.
            clip.task = self._hass.async_create_background_task(
                self._load(clip, fetch), f"finest clip {key}"
            )
        clip.readers += 1
        clip.used = time.monotonic()
        try:
            await asyncio.shield(clip.task)
        except BaseException:
            self.release(clip)
            raise
        if clip.error is not None:
            self.release(clip)
            raise ClipError(clip.error)
        return clip

    def release(self, clip: _Clip) -> None:
        clip.readers = max(0, clip.readers - 1)
        clip.used = time.monotonic()
        self._evict()

    async def _load(self, clip: _Clip, fetch: Fetch) -> None:
        part = clip.path.with_suffix(".part")
        try:
            async with self._exports:
                await self._hass.async_add_executor_job(
                    self._folder.mkdir, 0o700, True, True
                )
                async def progress(step: int, received: int, total: int) -> None:
                    clip.received = received
                    clip.total = total

                async with asyncio.timeout(EXPORT_TIMEOUT):
                    await fetch(part, progress)
            clip.layout = await self._hass.async_add_executor_job(_plan, part, clip.path)
        except Exception as err:  # noqa: BLE001 - any failure fails the clip
            clip.error = str(err) or type(err).__name__
            _LOGGER.debug("clip %s: %s", clip.key, clip.error)
            await self._hass.async_add_executor_job(_unlink, part)
        finally:
            self._evict()

    def _evict(self) -> None:
        now = time.monotonic()
        idle = sorted(
            (c for c in self._clips.values() if c.readers == 0 and c.task and c.task.done()),
            key=lambda c: c.used,
        )
        total = sum(c.size for c in self._clips.values())
        for c in idle:
            if c.error is None and now - c.used < CLIP_IDLE and total <= MAX_BYTES:
                continue
            total -= c.size
            if self._clips.get(c.key) is c:
                del self._clips[c.key]
            self._hass.async_add_executor_job(_unlink, c.path)


class ClipError(Exception):
    """Protect gave no clip."""


def _plan(part: Path, final: Path) -> fs.Layout:
    size = part.stat().st_size
    if size == 0:
        raise ClipError("empty export")
    with part.open("rb") as f:
        layout = fs.plan(f, size)
    part.replace(final)
    return layout


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def store(hass: HomeAssistant) -> ClipStore:
    return hass.data[DATA_KEY]


def _data_for(hass: HomeAssistant, nvr_or_entry: str) -> Any | None:
    for entry in hass.config_entries.async_entries(rec.PROTECT_DOMAIN):
        data = getattr(entry, "runtime_data", None)
        api = getattr(data, "api", None)
        if api is None or getattr(api, "bootstrap", None) is None:
            continue
        if getattr(api, "is_public_only", False):
            continue
        if entry.entry_id == nvr_or_entry or str(api.bootstrap.nvr.id) == nvr_or_entry:
            return data
    return None


def _camera_for(hass: HomeAssistant, request, data: Any, camera_id: str):
    """The user's Protect camera [camera_id] on [data]'s NVR; None when they
    may not read it."""
    user = request.get("hass_user")
    if user is None:
        return None
    for cam in rec.protect_cameras(hass, SimpleNamespace(user=user)):
        if cam.data is data and cam.camera_id == camera_id:
            if not cam.camera.can_read_media(data.api.bootstrap.auth_user):
                return None
            return cam
    return None


def _whole_second(ms: int) -> datetime:
    # As the time-range URL carries it (``camera_recordings._iso``), so the
    # app's lead arithmetic holds for either URL.
    return datetime.fromisoformat(rec._iso(ms))  # noqa: SLF001


async def _serve(hass: HomeAssistant, request, key: str, camera_id: str, fetch: Fetch):
    from aiohttp import web  # noqa: PLC0415

    s = store(hass)
    try:
        clip = await s.acquire(key, camera_id, fetch)
    except ClipError as err:
        return web.Response(status=502, text=f"No clip: {err}")
    try:
        layout = clip.layout
        assert layout is not None
        total = layout.total
        header = request.headers.get("Range")
        rng = fs.parse_range(header, total)
        if header and rng is None:
            return web.Response(
                status=416, headers={"Content-Range": f"bytes */{total}"}
            )
        start, end = rng if rng is not None else (0, total - 1)
        headers = {
            "Content-Type": "video/mp4",
            "Accept-Ranges": "bytes",
            "Cache-Control": "no-store",
        }
        if rng is not None:
            headers["Content-Range"] = f"bytes {start}-{end}/{total}"
        res = web.StreamResponse(status=206 if rng is not None else 200, headers=headers)
        res.content_length = end - start + 1
        await res.prepare(request)
        if request.method == "HEAD":
            await res.write_eof()
            return res
        f = await hass.async_add_executor_job(clip.path.open, "rb")
        try:
            chunks = fs.read(f, layout, start, end, CHUNK)
            while True:
                data = await hass.async_add_executor_job(next, chunks, None)
                if data is None:
                    break
                await res.write(data)
        finally:
            await hass.async_add_executor_job(f.close)
        await res.write_eof()
        return res
    finally:
        s.release(clip)


class FinestCameraClipView(HomeAssistantView):
    """A time range of a camera's footage (a signed path from
    ``camera_media_url`` with ``stream``)."""

    url = "/api/finest/camera_clip/{nvr_id}/{camera_id}/{start_ms}/{end_ms}"
    name = "api:finest_app:camera_clip"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def get(self, request, nvr_id: str, camera_id: str, start_ms: str, end_ms: str):
        from aiohttp import web  # noqa: PLC0415

        try:
            start, end = int(start_ms), int(end_ms)
        except ValueError:
            return web.Response(status=400)
        if end <= start or end - start > model.MAX_CLIP_MS:
            return web.Response(status=400)
        data = _data_for(self._hass, nvr_id)
        cam = None if data is None else _camera_for(self._hass, request, data, camera_id)
        if cam is None:
            return web.Response(status=404)
        api = data.api

        async def fetch(path: Path, progress: Progress) -> None:
            await api.get_camera_video(
                cam.camera_id,
                _whole_second(start),
                _whole_second(end),
                output_file=path,
                progress_callback=progress,
            )

        return await _serve(self._hass, request, _range_key(cam.camera_id, start, end), cam.camera_id, fetch)

    head = get


class FinestCameraEventClipView(HomeAssistantView):
    """An event's clip, Protect's own bounds to the millisecond (as Home
    Assistant's event view)."""

    url = "/api/finest/camera_clip_event/{nvr_id}/{event_id}"
    name = "api:finest_app:camera_clip_event"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def get(self, request, nvr_id: str, event_id: str):
        from aiohttp import web  # noqa: PLC0415

        data = _data_for(self._hass, nvr_id)
        if data is None:
            return web.Response(status=404)
        api = data.api
        key = _event_key(event_id)
        # The player asks for many ranges of one clip: the event is looked up
        # in Protect once, for the first.
        camera_id = store(self._hass).camera_of(key)
        event = None
        if camera_id is None:
            event = await _event(api, event_id)
            if event is None:
                return web.Response(status=404)
            if event.start is None or event.end is None:
                return web.Response(status=400, text="Event is still ongoing")
            camera_id = str(event.camera_id)
        cam = _camera_for(self._hass, request, data, camera_id)
        if cam is None:
            return web.Response(status=404)

        async def fetch(path: Path, progress: Progress) -> None:
            ev = event or await _event(api, event_id)
            if ev is None or ev.start is None or ev.end is None:
                raise ClipError("event gone")
            await api.get_camera_video(
                cam.camera_id, ev.start, ev.end, output_file=path, progress_callback=progress
            )

        return await _serve(self._hass, request, key, cam.camera_id, fetch)

    head = get


def _range_key(camera_id: str, start_ms: int, end_ms: int) -> str:
    return f"rg_{camera_id}_{start_ms // 1000}_{end_ms // 1000}"


def _event_key(event_id: str) -> str:
    return "ev_" + "".join(ch if ch.isalnum() else "_" for ch in event_id)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "finest_app/camera_clip_status",
        vol.Optional("username"): str,
        vol.Required("path"): str,
    }
)
@websocket_api.async_response
async def ws_camera_clip_status(hass, connection, msg):
    """How far Home Assistant is with a clip the app asked one of these views
    for ([ClipStore.status]); the app's loader counts this time too. Before,
    it sat at 0 % while Protect prepared the export and Home Assistant
    fetched it, then jumped. ``path`` is the view's path (a query is
    ignored). Answers ``unknown`` for a clip the user may not read."""
    parts = [p for p in msg["path"].split("?", 1)[0].split("/") if p]
    unknown = {"state": "unknown"}
    request = {"hass_user": connection.user}
    s = hass.data.get(DATA_KEY)
    if s is None or len(parts) < 4 or parts[:2] != ["api", "finest"]:
        connection.send_result(msg["id"], unknown)
        return
    data = _data_for(hass, parts[3])
    key = camera_id = None
    if data is not None and parts[2] == "camera_clip" and len(parts) == 7:
        try:
            start, end = int(parts[5]), int(parts[6])
        except ValueError:
            start = end = 0
        camera_id = parts[4]
        key = _range_key(camera_id, start, end)
    elif data is not None and parts[2] == "camera_clip_event" and len(parts) == 5:
        key = _event_key(parts[4])
        camera_id = s.camera_of(key)
    if key is None or camera_id is None or _camera_for(hass, request, data, camera_id) is None:
        connection.send_result(msg["id"], unknown)
        return
    connection.send_result(msg["id"], s.status(key))


async def _event(api: Any, event_id: str) -> Any | None:
    try:
        return await api.get_event(event_id)
    except Exception:  # noqa: BLE001 - an unknown event is a 404
        return None


async def async_register(hass: HomeAssistant) -> None:
    if DATA_KEY in hass.data:
        return
    folder = Path(tempfile.gettempdir()) / "finest_clips"
    # Exports left by the last run are nobody's.
    await hass.async_add_executor_job(shutil.rmtree, folder, True)
    hass.data[DATA_KEY] = ClipStore(hass, folder)
    hass.http.register_view(FinestCameraClipView(hass))
    hass.http.register_view(FinestCameraEventClipView(hass))
    websocket_api.async_register_command(hass, ws_camera_clip_status)
