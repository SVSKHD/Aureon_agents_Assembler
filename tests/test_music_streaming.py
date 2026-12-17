"""HTTP Range responses for previews (app/music/streaming.py)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from starlette.responses import Response, StreamingResponse

from app.music.streaming import CHUNK, etag_for, parse_range, range_response

SIZE = 1000
DATA = bytes(i % 251 for i in range(SIZE))


@pytest.fixture
def audio(tmp_path: Path) -> Path:
    p = tmp_path / "x.mp3"
    p.write_bytes(DATA)
    return p


async def _body(resp: Response) -> bytes:
    if isinstance(resp, StreamingResponse):
        out = b""
        async for chunk in resp.body_iterator:
            out += chunk if isinstance(chunk, bytes) else chunk.encode()
        return out
    return bytes(resp.body)


def _common(resp: Response, audio: Path) -> None:
    h = resp.headers
    assert h["accept-ranges"] == "bytes"
    assert h["x-content-type-options"] == "nosniff"
    assert h["cache-control"] == "private, max-age=300"
    assert h["etag"] == _etag(audio)
    assert h["content-disposition"] == 'inline; filename="preview.mp3"'


async def test_no_range_is_full_200(audio: Path) -> None:
    resp = range_response(audio, None, "audio/mpeg")
    assert resp.status_code == 200
    _common(resp, audio)
    assert resp.headers["content-length"] == str(SIZE)
    assert await _body(resp) == DATA


@pytest.mark.parametrize(
    ("header", "start", "end"),
    [
        ("bytes=0-99", 0, 99),
        ("bytes=100-", 100, SIZE - 1),
        ("bytes=-10", SIZE - 10, SIZE - 1),
        ("bytes=-5000", 0, SIZE - 1),  # suffix longer than the file: the whole file
        ("bytes=990-5000", 990, SIZE - 1),  # end past EOF is clamped
        ("bytes=5-5", 5, 5),
        ("bytes=0-9, 20-29", 0, 9),  # several ranges: the first only
        ("BYTES = 1-2", 1, 2),
    ],
)
async def test_satisfiable_ranges_206(audio: Path, header: str, start: int, end: int) -> None:
    resp = range_response(audio, header, "audio/mpeg")
    assert resp.status_code == 206
    _common(resp, audio)
    assert resp.headers["content-range"] == f"bytes {start}-{end}/{SIZE}"
    assert resp.headers["content-length"] == str(end - start + 1)
    assert await _body(resp) == DATA[start : end + 1]


@pytest.mark.parametrize(
    "header",
    [
        "bytes=1000-",  # starts at EOF
        "bytes=2000-3000",  # past EOF
        "bytes=-0",
        "bytes=9-3",  # end before start
        "bytes=-",
        "bytes=abc",
        "bytes=1-2-3",
        "items=0-10",
        "0-10",
        "bytes=",
    ],
)
async def test_invalid_or_unsatisfiable_416(audio: Path, header: str) -> None:
    resp = range_response(audio, header, "audio/mpeg")
    assert resp.status_code == 416
    assert resp.headers["content-range"] == f"bytes */{SIZE}"
    assert await _body(resp) == b""


async def test_empty_file(tmp_path: Path) -> None:
    p = tmp_path / "empty.mp3"
    p.write_bytes(b"")
    assert range_response(p, None, "audio/mpeg").status_code == 200
    assert range_response(p, "bytes=0-", "audio/mpeg").status_code == 416


def _etag(path: Path) -> str:
    return etag_for(path.stat())


async def test_if_range(audio: Path) -> None:
    good = _etag(audio)
    resp = range_response(audio, "bytes=0-9", "audio/mpeg", if_range=good)
    assert resp.status_code == 206
    stale = range_response(audio, "bytes=0-9", "audio/mpeg", if_range='"old"')
    assert stale.status_code == 200
    assert await _body(stale) == DATA


async def test_extra_headers_and_filename(audio: Path) -> None:
    resp = range_response(audio, "bytes=0-0", "video/mp4", {"X-Extra": "1"})
    assert resp.headers["x-extra"] == "1"
    assert resp.headers["content-disposition"] == 'inline; filename="render.mp4"'
    resp = range_response(audio, None, "application/octet-stream")
    assert resp.headers["content-disposition"] == 'inline; filename="file.bin"'


async def test_streams_large_file_in_chunks(tmp_path: Path) -> None:
    p = tmp_path / "big.mp3"
    data = os.urandom(CHUNK * 3 + 17)
    p.write_bytes(data)
    resp = range_response(p, f"bytes={CHUNK - 1}-", "audio/mpeg")
    assert isinstance(resp, StreamingResponse)
    chunks = [c async for c in resp.body_iterator]
    assert len(chunks) > 1
    assert all(len(c) <= CHUNK for c in chunks)
    assert b"".join(c if isinstance(c, bytes) else c.encode() for c in chunks) == data[CHUNK - 1 :]


def test_parse_range_units() -> None:
    assert parse_range("bytes=0-0", 1) == (0, 0)
    assert parse_range("bytes=0-0", 0) is None
