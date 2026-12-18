"""An MP4 laid out index first, without copying it.

UniFi Protect exports a clip with its index (``moov``) after the media
(``mdat``). A player cannot show a frame before it has the index, so it had to
download the whole clip first: over a slow remote connection that was the
whole wait. Put before the media, the index arrives in the first bytes and the
player starts on them, the way a "faststart" file plays.

Moving the index shifts the media by the index's length, so every chunk offset
in it (``stco`` / ``co64`` in each track) grows by that much. Nothing else
changes: the media bytes are served straight from the export, so the moved
file costs no copy, only the patched index in memory.

Pure Python, no Home Assistant: ``plan`` reads a file and says how to serve
it; ``read`` serves any byte range of the result.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import BinaryIO, Iterator

# Boxes whose children are boxes, on the way from moov down to the chunk
# offset tables (moov/trak/mdia/minf/stbl). Anything else is copied as it is.
_CONTAINERS = frozenset({b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts"})


class Mp4Error(ValueError):
    """The file is not an MP4 this can lay out."""


@dataclass(frozen=True)
class Piece:
    """A run of the served file: [data] itself, or [length] bytes of the
    source from [offset]."""

    offset: int = 0
    length: int = 0
    data: bytes | None = None

    @property
    def size(self) -> int:
        return len(self.data) if self.data is not None else self.length


@dataclass(frozen=True)
class Layout:
    """The served file, as pieces in order."""

    pieces: tuple[Piece, ...]
    moved: bool

    @property
    def total(self) -> int:
        return sum(p.size for p in self.pieces)


@dataclass(frozen=True)
class _Box:
    kind: bytes
    offset: int
    header: int
    size: int

    @property
    def end(self) -> int:
        return self.offset + self.size


def _boxes(f: BinaryIO, start: int, end: int) -> Iterator[_Box]:
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        head = f.read(8)
        if len(head) < 8:
            return
        size, kind = struct.unpack(">I4s", head)
        header = 8
        if size == 1:
            big = f.read(8)
            if len(big) < 8:
                raise Mp4Error("truncated box header")
            size = struct.unpack(">Q", big)[0]
            header = 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            raise Mp4Error(f"bad box {kind!r} at {pos}")
        yield _Box(kind, pos, header, size)
        pos += size


def _patch(moov: bytearray, start: int, end: int, insert_at: int, shift: int) -> None:
    """Adds [shift] to every chunk offset at or past [insert_at] in the boxes
    of moov[start:end]."""
    pos = start
    while pos + 8 <= end:
        size, kind = struct.unpack_from(">I4s", moov, pos)
        header = 8
        if size == 1:
            size = struct.unpack_from(">Q", moov, pos + 8)[0]
            header = 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            raise Mp4Error(f"bad box {kind!r} in moov")
        body = pos + header
        if kind in _CONTAINERS:
            _patch(moov, body, pos + size, insert_at, shift)
        elif kind in (b"stco", b"co64"):
            # Full box: version and flags (4), entry count (4), entries.
            count = struct.unpack_from(">I", moov, body + 4)[0]
            width = 4 if kind == b"stco" else 8
            fmt = ">I" if kind == b"stco" else ">Q"
            first = body + 8
            if first + count * width > pos + size:
                raise Mp4Error(f"{kind!r} runs past its box")
            for i in range(count):
                at = first + i * width
                value = struct.unpack_from(fmt, moov, at)[0]
                if value >= insert_at:
                    value += shift
                    if kind == b"stco" and value > 0xFFFFFFFF:
                        raise Mp4Error("offset no longer fits stco")
                    struct.pack_into(fmt, moov, at, value)
        pos += size


def plan(f: BinaryIO, size: int) -> Layout:
    """How to serve the MP4 [f] ([size] bytes) with its index first.

    A file already index first, or with no index or media to move, is served
    as it is.
    """
    top = list(_boxes(f, 0, size))
    moov = next((b for b in top if b.kind == b"moov"), None)
    mdat = next((b for b in top if b.kind == b"mdat"), None)
    whole = Layout((Piece(0, size),), moved=False)
    if moov is None or mdat is None or moov.offset < mdat.offset:
        return whole
    f.seek(moov.offset)
    index = bytearray(f.read(moov.size))
    if len(index) != moov.size:
        raise Mp4Error("truncated moov")
    # The index goes right before the first media box; whatever comes before
    # (ftyp, free) stays where it is.
    insert_at = mdat.offset
    _patch(index, moov.header, moov.size, insert_at, moov.size)
    pieces = [
        Piece(0, insert_at),
        Piece(data=bytes(index)),
        Piece(insert_at, moov.offset - insert_at),
        Piece(moov.end, size - moov.end),
    ]
    return Layout(tuple(p for p in pieces if p.size > 0), moved=True)


def read(f: BinaryIO, layout: Layout, start: int, end: int, chunk: int = 256 * 1024) -> Iterator[bytes]:
    """Bytes [start, end] (inclusive) of the laid-out file, in chunks."""
    pos = 0
    for piece in layout.pieces:
        p_end = pos + piece.size
        if p_end <= start:
            pos = p_end
            continue
        if pos > end:
            return
        lo = max(start, pos) - pos
        hi = min(end + 1, p_end) - pos
        if piece.data is not None:
            for at in range(lo, hi, chunk):
                yield piece.data[at : min(hi, at + chunk)]
        else:
            f.seek(piece.offset + lo)
            left = hi - lo
            while left > 0:
                data = f.read(min(chunk, left))
                if not data:
                    raise Mp4Error("source ended early")
                left -= len(data)
                yield data
        pos = p_end


def parse_range(header: str | None, total: int) -> tuple[int, int] | None:
    """``bytes=a-b`` / ``bytes=a-`` / ``bytes=-n`` against [total]; None
    when absent or not satisfiable (the caller answers 416 for the latter
    when a header was sent)."""
    if not header or not header.startswith("bytes=") or total <= 0:
        return None
    spec = header[6:].split(",")[0].strip()
    if "-" not in spec:
        return None
    a, b = (s.strip() for s in spec.split("-", 1))
    try:
        if not a:
            n = int(b)
            if n <= 0:
                return None
            return max(0, total - n), total - 1
        lo = int(a)
        hi = int(b) if b else total - 1
    except ValueError:
        return None
    if lo >= total or hi < lo:
        return None
    return lo, min(hi, total - 1)
