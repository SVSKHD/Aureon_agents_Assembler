"""HTTP Range responses for music previews (and any other file the music API streams).

Safety rules:
- The caller passes a path it has already resolved inside an allowed area
  (`storage.resolve_under`); this module never builds paths from request input.
- The file is streamed in chunks, never loaded into memory.
- Responses carry `X-Content-Type-Options: nosniff`, a private cache policy and a fixed,
  safe filename (never the storage name).

Range support: one `bytes=a-b`, `bytes=a-` or `bytes=-n` range. When several ranges are asked
for only the first is served (no multipart responses). Invalid or unsatisfiable ranges answer
416 with `Content-Range: bytes */<size>`. `If-Range` is honoured with a strong ETag only: a
mismatch serves the whole file (200).
"""

from __future__ import annotations

import os
import re
from collections.abc import AsyncIterator
from pathlib import Path

import anyio
from starlette.responses import Response, StreamingResponse

CHUNK = 64 * 1024
_RANGE_RE = re.compile(r"^\s*(\d*)\s*-\s*(\d*)\s*$")
_FILENAMES = {
    "audio/mpeg": "preview.mp3",
    "audio/mp4": "audio.m4a",
    "audio/wav": "audio.wav",
    "audio/x-wav": "audio.wav",
    "audio/flac": "audio.flac",
    "audio/ogg": "audio.ogg",
    "video/mp4": "render.mp4",
}


def etag_for(st: os.stat_result) -> str:
    return f'"{st.st_size:x}-{st.st_mtime_ns:x}"'


def parse_range(header: str, size: int) -> tuple[int, int] | None:
    """The first byte range of `header` as (start, end) inclusive, or None if invalid or
    unsatisfiable for a file of `size` bytes."""
    unit, sep, spec = header.partition("=")
    if not sep or unit.strip().lower() != "bytes" or size <= 0:
        return None
    first = spec.split(",", 1)[0]
    m = _RANGE_RE.match(first)
    if m is None:
        return None
    a, b = m.group(1), m.group(2)
    if a == "" and b == "":
        return None
    if a == "":  # suffix: the last n bytes
        n = int(b)
        if n <= 0:
            return None
        return max(size - n, 0), size - 1
    start = int(a)
    if start >= size:
        return None
    if b == "":
        return start, size - 1
    end = int(b)
    if end < start:
        return None
    return start, min(end, size - 1)


async def _iter_file(path: Path, start: int, length: int) -> AsyncIterator[bytes]:
    async with await anyio.open_file(path, "rb") as fh:
        await fh.seek(start)
        remaining = length
        while remaining > 0:
            chunk = await fh.read(min(CHUNK, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


def range_response(
    path: Path,
    range_header: str | None,
    media_type: str,
    headers: dict[str, str] | None = None,
    *,
    if_range: str | None = None,
) -> Response:
    """200 (whole file), 206 (one range) or 416. `headers` are added last (they may override
    Content-Disposition, for example)."""
    st = path.stat()
    size = st.st_size
    etag = etag_for(st)
    base = {
        "Accept-Ranges": "bytes",
        "ETag": etag,
        "Cache-Control": "private, max-age=300",
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": f'inline; filename="{_FILENAMES.get(media_type, "file.bin")}"',
    }
    extra = headers or {}

    wanted = range_header if range_header and range_header.strip() else None
    if wanted is not None and if_range is not None and if_range.strip() != etag:
        wanted = None  # the client's copy is stale: send the whole file

    if wanted is None:
        return StreamingResponse(
            _iter_file(path, 0, size),
            status_code=200,
            media_type=media_type,
            headers={**base, "Content-Length": str(size), **extra},
        )

    rng = parse_range(wanted, size)
    if rng is None:
        return Response(
            status_code=416,
            headers={**base, "Content-Range": f"bytes */{size}", **extra},
        )
    start, end = rng
    length = end - start + 1
    return StreamingResponse(
        _iter_file(path, start, length),
        status_code=206,
        media_type=media_type,
        headers={
            **base,
            "Content-Range": f"bytes {start}-{end}/{size}",
            "Content-Length": str(length),
            **extra,
        },
    )
