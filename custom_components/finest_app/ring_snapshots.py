"""The picture taken when the doorbell rang, kept for the household's history.

The push's snapshot lives in memory for five minutes (``doorbell_runtime``) —
long enough to open a notification, and gone after. The history page asks a
different question, "who rang on Tuesday?", so each ring's still is also
written to disk and kept for :data:`RETENTION_DAYS`.

On disk, not in a Store: a still is tens to hundreds of kilobytes, and a JSON
store is rewritten whole on every save. Under ``<config>/.cache/finest/``,
deliberately *not* ``.storage/``: Home Assistant's backups skip ``.cache/*``
(``backup.const.EXCLUDE_FROM_BACKUP``, mirrored by the Supervisor), so a
fortnight of doorstep pictures never rides along in a backup. Finest's own
config backups copy named stores only, never this folder. Pruned by file age,
so an entry that falls out of the ring history cannot strand its picture.

Served by ``FinestDoorbellRingSnapshotView`` to a household member allowed to
open the door — the same gate as the history itself.
"""

from __future__ import annotations

import logging
import os
import re
import time
from pathlib import Path

_LOGGER = logging.getLogger(__name__)

#: How long a ring's picture is kept.
RETENTION_DAYS = 14

#: Slugs and ring ids are both URL-safe tokens; anything else in a request is
#: refused before it gets near the filesystem.
_SAFE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def is_safe_part(value: str) -> bool:
    return bool(_SAFE.match(str(value or "")))


def _root(hass) -> Path:
    return Path(hass.config.path(".cache", "finest", "doorbell_snapshots"))


def _path(hass, slug: str, ring_id: str) -> Path | None:
    if not (is_safe_part(slug) and is_safe_part(ring_id)):
        return None
    return _root(hass) / slug / f"{ring_id}.jpg"


def _prune_sync(root: Path, now: float) -> None:
    cutoff = now - RETENTION_DAYS * 86400
    if not root.is_dir():
        return
    for folder in root.iterdir():
        if not folder.is_dir():
            continue
        for picture in folder.glob("*.jpg"):
            try:
                if picture.stat().st_mtime < cutoff:
                    picture.unlink()
            except OSError:
                continue


def _save_sync(path: Path, content: bytes, root: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(content)
    os.replace(tmp, path)
    _prune_sync(root, time.time())


async def async_save(hass, slug: str, ring_id: str, content: bytes) -> bool:
    """Keep one ring's still. True if it was written. Never raises."""
    try:
        path = _path(hass, slug, ring_id)
        if path is None or not content:
            return False
        await hass.async_add_executor_job(_save_sync, path, content, _root(hass))
        return True
    except Exception:  # noqa: BLE001 - a lost picture must not fail the ring
        _LOGGER.warning(
            "Finest doorbell %s: could not save the picture of the ring", slug, exc_info=True
        )
        return False


def _read_sync(path: Path) -> bytes | None:
    try:
        if time.time() - path.stat().st_mtime > RETENTION_DAYS * 86400:
            return None
        return path.read_bytes()
    except OSError:
        return None


async def async_read(hass, slug: str, ring_id: str) -> bytes | None:
    """One ring's still, or None if it is not kept (any more)."""
    path = _path(hass, slug, ring_id)
    if path is None:
        return None
    return await hass.async_add_executor_job(_read_sync, path)


def url_path(slug: str, ring_id: str) -> str:
    return f"/api/finest_app/doorbell/ring_snapshot/{slug}/{ring_id}"
