"""Checks of a finished video: what FFmpeg measures on real files, and how it is judged."""

from __future__ import annotations

import asyncio
import copy
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import Settings
from app.models.studio import StudioAsset
from app.studio import media, qa
from app.studio.creative_delivery import example_timeline
from app.studio.errors import StudioError

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")


def make(out: Path, picture: str, sound: str, seconds: int) -> Path:
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", picture, "-f", "lavfi", "-i",
         sound, "-t", str(seconds), "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt",
         "yuv420p", "-c:a", "aac", str(out)],
        check=True,
    )  # fmt: skip
    return out


def measure(settings: Settings, path: Path, seconds: float) -> dict[str, Any]:
    tools = media.MediaTools(settings)
    asyncio.run(
        tools.run(
            media.measure_args(path, sound=True, threads=1),
            cwd=path.parent, timeout_s=60, stop=asyncio.Event(),
        )
    )  # fmt: skip
    d = path.parent
    return qa.measured((d / "picture.txt").read_text(), (d / "sound.txt").read_text(), seconds)


@needs_ffmpeg
def test_black_frozen_and_silent_stretches_are_found(tmp_path: Path, settings: Settings) -> None:
    moving = "testsrc2=s=108x192:r=25,drawbox=t=fill:c=black:enable='lt(t,1)'"
    held = f"{moving},loop=loop=100:size=1:start=100"  # frame 100 stands for four seconds
    path = make(tmp_path / "v.mp4", held, "sine=440:r=48000:d=5,volume=6dB,apad", 10)
    got = measure(settings, path, 10)
    assert got["black"] == [[0.0, 1.0]]
    ((a, b),) = got["frozen"]
    assert a == pytest.approx(4, abs=0.3) and b == pytest.approx(8, abs=0.3)
    ((a, b),) = got["silent"]
    assert a == pytest.approx(5, abs=0.1) and b == 10
    assert -30 < got["loudness"] < -5 and got["peakDb"] < 0


@needs_ffmpeg
def test_a_damaged_file_and_a_silent_one(tmp_path: Path, settings: Settings) -> None:
    path = make(tmp_path / "v.mp4", "color=black:s=108x192:r=25", "anullsrc=r=48000", 4)
    got = measure(settings, path, 4)
    assert (got["black"], got["silent"], got["loudness"]) == ([[0.0, 4.0]], [[0.0, 4.0]], None)
    path = make(tmp_path / "w.mp4", "testsrc2=s=540x960:r=25", "sine=440", 4)
    data = bytearray(path.read_bytes())
    for i in range(len(data) // 3, len(data) // 3 + 3000):
        data[i] ^= 0x5A
    path.write_bytes(data)
    with pytest.raises(StudioError) as err:
        measure(settings, path, 4)
    assert err.value.code == "render_failed"


GOOD = {"kind": "video", "width": 1080, "height": 1920, "codec": "h264", "audio": "aac",
        "constantRate": True, "squarePixels": True, "frames": 900, "seconds": 30.0}  # fmt: skip
SEEN = {"version": 1, "at": "2026-12-27T00:00:00+00:00", "readable": True, "seconds": 30.0,
        "black": [], "frozen": [], "silent": [], "loudness": -14.0, "peakDb": -1.0}  # fmt: skip


def judge(
    t: dict[str, Any] | None,
    facts: dict[str, Any] | None = None,
    seen: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    def asset(aid: str, meta: dict[str, Any], license: str = "own") -> StudioAsset:
        return StudioAsset(id=aid, license=license, meta=meta)

    assets = {
        "video": asset("video", {"media": GOOD | (facts or {}), "qa": SEEN | (seen or {})}),
        "voice": asset("voice", {"media": {"kind": "audio", "audio": "aac"}}, ""),
    }
    rev: Any = SimpleNamespace(timeline=t, asset_hashes={"voice": "0"} if t else {})
    status, rows = qa.report(rev, assets, assets["video"])
    return status, {r["id"]: r for r in rows}


def reel() -> dict[str, Any]:
    t = example_timeline("motiondozze", "p")
    base = next(c for c in t["clips"] if c["id"] == "hook-title")
    for kind in ("logo", "subtitle", "voiceover"):
        t["tracks"].append({**t["tracks"][0], "id": kind, "type": kind})
    t["clips"] += [
        {**base, "id": "logo", "track": "logo", "trackId": "logo", "text": None},
        {**base, "id": "s1", "track": "subtitle", "trackId": "subtitle", "text": "Short line",
         "start": 0, "duration": 60, "transform": {**base["transform"], "y": 70}},
        {**base, "id": "voice", "track": "voiceover", "trackId": "voiceover", "text": None,
         "assetId": "voice", "volume": 1},
    ]  # fmt: skip
    for c in t["clips"]:
        if c.get("text") and c["id"] != "s1":
            c["text"] = "Title"
    return t


def test_a_good_reel_passes_but_a_person_still_looks() -> None:
    status, got = judge(reel())
    assert {k for k, v in got.items() if v["status"] != "pass"} == {"rights"}, got
    assert status == "warn" and got["rights"]["assets"] == ["voice"]
    assert "facts" in qa.FOR_A_PERSON


def test_what_the_timeline_shows_wrong() -> None:
    t = reel()
    (s1,) = [c for c in t["clips"] if c["id"] == "s1"]
    t["clips"].append(
        copy.deepcopy(s1) | {"id": "s2", "start": 30, "text": "\n".join(["x" * 20] * 3)}
    )
    s1["transform"] = {**s1["transform"], "y": 92}
    t["clips"] = [c for c in t["clips"] if c["id"] != "logo"]
    status, got = judge(t, {"frames": 899})
    assert status == "fail" and got["length"]["status"] == "fail"
    assert got["captions"]["clips"] == ["s2", "s2"] and "overlap" in got["captions"]["detail"]
    assert got["safe_area"]["clips"] == ["s1"] and got["logo"]["status"] == "warn"
    # It flies in from outside and rests inside.
    s1["keyframes"] = [{"frame": 0, "prop": "y", "value": 120}, {"frame": 9, "prop": "y",
                                                                 "value": 60}]  # fmt: skip
    assert judge(t)[1]["safe_area"]["status"] == "pass"
    t["clips"] = [c for c in t["clips"] if c["track"] != "subtitle"]
    assert "no captions" in judge(t)[1]["captions"]["detail"]


def test_letters_are_counted_as_they_are_read() -> None:
    assert qa._letters("నమస్కారం") == 5 and qa._letters("a b\nc") == 3


@pytest.mark.parametrize(
    ("facts", "seen", "check", "status"),
    [
        ({}, {"black": [[0, 29]]}, "black", "fail"),
        ({}, {"black": [[0, 1]]}, "black", "warn"),
        ({}, {"black": [[0, 9]], "frozen": [[0, 9]]}, "frozen", "pass"),
        ({}, {"frozen": [[4, 9]]}, "frozen", "warn"),
        ({}, {"loudness": None, "silent": [[0, 30]]}, "sound", "fail"),
        ({}, {"silent": [[3, 6]]}, "sound", "warn"),
        ({}, {"loudness": -25.0}, "loudness", "warn"),
        ({}, {"peakDb": 1.2}, "loudness", "warn"),
        ({"codec": "vp9"}, {}, "format", "warn"),
        ({"width": 1920, "height": 1080}, {}, "shape", "warn"),
        ({}, {"readable": False}, "readable", "fail"),
    ],
)
def test_limits(facts: dict[str, Any], seen: dict[str, Any], check: str, status: str) -> None:
    got = judge(None, facts, seen)
    assert got[1][check]["status"] == status
    assert (got[0] == "fail") == (status == "fail")


def test_a_flattened_video_leaves_open_what_cannot_be_measured() -> None:
    _, got = judge(None)
    for name in ("captions", "safe_area", "logo"):
        assert got[name]["status"] == "unknown"
