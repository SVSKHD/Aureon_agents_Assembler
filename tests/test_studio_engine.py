"""The editor's compositor on the server (studio-engine/, docs/58-studio-phase2.md) against frames
that the editor itself drew. Needs the built page and a headless shell; CI has both and
may not skip."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import zlib
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from app.studio import engine
from app.studio.compositor import Source, Studio
from app.studio.errors import StudioError

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures" / "studio_phase2"
PAGE = Path(os.environ.get("STUDIO_TEST_ENGINE") or ROOT / "studio-engine" / "dist")
BROWSERS = (
    os.environ.get("STUDIO_TEST_BROWSER"), "/usr/lib/chromium/chromium-headless-shell",
)  # fmt: skip
CHROME = next((b for b in BROWSERS if b and Path(b).is_file()), None)
missing = CHROME is None or not (PAGE / "index.html").is_file()
needs_engine = pytest.mark.skipif(
    missing and not os.environ.get("STUDIO_REQUIRE_MEDIA_TOOLS"),
    reason="needs the built studio-engine page and a headless shell",
)


def test_the_editors_source_is_unmodified() -> None:
    base = ROOT / "studio-engine"
    rows = [x.split("  ", 1) for x in (base / "SOURCES.sha256").read_text().splitlines()]
    assert {name: hashlib.sha256((base / name).read_bytes()).hexdigest() for _, name in rows} == {
        name: sha for sha, name in rows
    }
    there = {p.relative_to(base).as_posix() for p in (base / "frontend").rglob("*") if p.is_file()}
    assert there == {name for _, name in rows}
    sums = (base / "SOURCES.sha256").read_bytes()
    assert engine.EDITOR == hashlib.sha256(sums).hexdigest()[:16]


@pytest.fixture
def made(tmp_path: Path) -> engine.Engine:
    # The sandbox needs rights that a test runner need not have; the pages are our own.
    e = engine.find(tmp_path, str(PAGE), str(CHROME), sandbox=False)
    assert e is not None and e.page is not None
    return e


def demo() -> dict[str, Any]:
    golden = json.loads((FIXTURES / "golden.json").read_text())["frames"]
    projects = json.loads((FIXTURES / "projects.json").read_text())["projects"]
    p: dict[str, Any] = next(p for p in projects if p["id"] == golden["project"])
    return p | {"width": golden["width"], "height": golden["height"]}


def pixels(raw: bytes) -> Any:
    return np.frombuffer(raw, np.uint8).reshape(-1, 4)[:, :3].astype(int)


@needs_engine
def test_frames_are_the_editors(made: engine.Engine, tmp_path: Path) -> None:
    golden = json.loads((FIXTURES / "golden.json").read_text())["frames"]
    want = zlib.decompress((FIXTURES / "frames.bin").read_bytes())
    size = golden["width"] * golden["height"] * 4
    with engine.Running(made, Studio("ffmpeg", {}, tmp_path), demo()) as page:
        for n in golden["numbers"]:  # a first drawing is not settled to the last bit
            page.frame(n)
        for i, n in enumerate(golden["numbers"]):
            diff = np.abs(pixels(page.frame(n)) - pixels(want[i * size : (i + 1) * size]))
            # Another version of the browser smooths edges a little differently, no more.
            assert diff.mean() < 1.0 and (diff.max(-1) > 48).mean() < 0.01, (n, diff.mean())


@needs_engine
def test_telugu_text_has_its_font_in_the_first_frame(made: engine.Engine, tmp_path: Path) -> None:
    p = demo()
    text = next(c for c in p["clips"] if c.get("style") and c.get("text"))
    clip = {**text, "start": 0, "duration": 60, "text": "కండరాలు ఎలా పెరుగుతాయి", "keyframes": [],
            "effects": [], "fadeIn": 0, "fadeOut": 0}  # fmt: skip
    p = {**p, "clips": [clip]}
    assert engine.words(made, p["clips"]) == []
    first = sum(s["duration"] for s in p["scenes"][: [s["id"] for s in p["scenes"]].index(
        clip["sceneId"])]) if clip["sceneId"] else 0  # fmt: skip
    st = Studio("ffmpeg", {}, tmp_path)
    with engine.Running(made, st, p) as page:
        fresh = pixels(page.frame(first + 5))
        page.frame(first + 6)
        settled = pixels(page.frame(first + 5))
    assert np.abs(fresh - settled).mean() < 1.0
    with engine.Running(made, st, {**p, "clips": []}) as page:
        assert np.abs(settled - pixels(page.frame(first + 5))).max() > 48  # something is written


@needs_engine
@pytest.mark.skipif(
    shutil.which("ffmpeg") is None and not os.environ.get("STUDIO_REQUIRE_MEDIA_TOOLS"),
    reason="needs ffmpeg",
)
def test_a_scene_part_has_every_frame(made: engine.Engine, tmp_path: Path) -> None:
    p = demo()
    out, seen = tmp_path / "part.mp4", list[int]()
    p["scenes"] = [{**p["scenes"][0], "duration": 12}, *p["scenes"][1:]]
    engine.draw(made, Studio("ffmpeg", {}, tmp_path), p, 0, out, Fraction(30), seen.append)
    said = subprocess.run(
        ["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0", "-of", "json",
         "-show_entries", "stream=nb_read_frames,width,height,r_frame_rate", str(out)],
        capture_output=True, check=True,
    ).stdout  # fmt: skip
    (s,) = json.loads(said)["streams"]
    assert (s["nb_read_frames"], s["width"], s["height"], s["r_frame_rate"]) == (
        "12", 108, 192, "30/1"
    )  # fmt: skip


@needs_engine
def test_the_pipe_gives_the_same_pictures(
    made: engine.Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the shared file a frame is the same, only slower."""
    st = Studio("ffmpeg", {}, tmp_path)
    with engine.Running(made, st, demo()) as page:
        assert page.shared is not None
        page.frame(30)
        want = [page.frame(30), page.frame(31), page.frame(31)]
    monkeypatch.setattr(engine.Running, "_share", lambda self: None)
    with engine.Running(made, st, demo()) as page:
        assert page.shared is None
        page.frame(30)
        assert [page.frame(30), page.frame(31), page.frame(31)] == want


def clip_of(tmp_path: Path, name: str, picture: str, size: str) -> Source:
    f = tmp_path / f"{name}.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", picture, "-pix_fmt", "yuv420p", str(f)],
        check=True,
    )  # fmt: skip
    w, h = map(int, size.split("x"))
    return Source(f, {"kind": "video", "width": w, "height": h, "fps": "30", "seconds": 1.0})


def with_videos(duration: int, places: dict[str, float]) -> dict[str, Any]:
    """The demo with nothing but these videos, each at its x position."""
    p = demo()
    scene = {**p["scenes"][0], "duration": duration, "transition": {"type": "cut", "frames": 0}}
    like = next(c for c in p["clips"] if c.get("text"))
    like = {k: v for k, v in like.items() if k not in ("text", "style", "words")}

    def layer(name: str, x: float) -> dict[str, Any]:
        move = {**like["transform"], "x": x, "y": 50, "scale": 0.3, "rotation": 0, "opacity": 1}
        return {
            **like, "id": name, "assetId": name, "track": "video", "trackId": "video",
            "sceneId": scene["id"], "start": 0, "duration": duration, "sourceIn": 0,
            "sourceFps": 30, "speed": 1, "extend": "hold", "keyframes": [], "effects": [],
            "fadeIn": 0, "fadeOut": 0, "transform": move,
        }  # fmt: skip

    return {**p, "scenes": [scene], "clips": [layer(k, x) for k, x in places.items()]}


def point(raw: bytes, p: dict[str, Any], x: float) -> Any:
    seen = pixels(raw).reshape(p["height"], p["width"], 3)
    return seen[p["height"] // 2, int(p["width"] * x)]


needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None and not os.environ.get("STUDIO_REQUIRE_MEDIA_TOOLS"),
    reason="needs ffmpeg",
)


@needs_engine
@needs_ffmpeg
def test_two_videos_in_one_frame_do_not_mix(made: engine.Engine, tmp_path: Path) -> None:
    """Every video picture arrives at the same place of the shared file."""
    sources = {
        k: clip_of(tmp_path, k, f"color={k}:s={size}:r=30:d=1", size)
        for k, size in (("red", "64x64"), ("blue", "32x96"))
    }
    p = with_videos(20, {"red": 25, "blue": 75})
    with engine.Running(made, Studio("ffmpeg", sources, tmp_path), p) as page:
        for n in (3, 4, 9):
            left, right = point(page.frame(n), p, 0.25), point(page.frame(n), p, 0.75)
            assert left[0] > 200 and left[2] < 60, (n, left)
            assert right[2] > 200 and right[0] < 60, (n, right)


@needs_engine
@needs_ffmpeg
@pytest.mark.parametrize("shared", [True, False])
def test_every_frame_shows_its_own_picture_of_the_video(
    made: engine.Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    """Frame n of the source is a grey of n: in order, back, again, and held after the end."""
    if not shared:
        monkeypatch.setattr(engine.Running, "_share", lambda self: None)
    grey = "color=black:s=64x64:r=30:d=1,geq=lum='16+N*7':cb=128:cr=128"
    sources = {"grey": clip_of(tmp_path, "grey", grey, "64x64")}
    p = with_videos(40, {"grey": 50})
    with engine.Running(made, Studio("ffmpeg", sources, tmp_path), p) as page:
        assert (page.shared is not None) is shared
        for n in (0, 1, 2, 3, 17, 5, 5, 4, 29, 33, 39, 2):
            seen = point(page.frame(n), p, 0.5)
            want = min(n, 29) * 7 * 255 / 219
            assert np.abs(seen - want).max() <= 3.5, (n, seen, want)  # a step is 8


@needs_engine
@needs_ffmpeg
def test_a_silent_video_does_not_stop_the_mix(made: engine.Engine, tmp_path: Path) -> None:
    """Motion graphics and Blender shots have no sound; the narration beside them is mixed."""
    voice = tmp_path / "voice.wav"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=440:d=1", "-ac", "1", str(voice)],
        check=True,
    )
    sources = {
        "graphic": clip_of(tmp_path, "graphic", "color=red:s=64x64:r=30:d=1", "64x64"),
        "voice": Source(voice, {"kind": "audio", "seconds": 1.0, "audio": True}),
    }
    p = with_videos(30, {"graphic": 50})
    graphic = {**p["clips"][0], "volume": 1}
    said = {
        **graphic,
        "id": "said",
        "assetId": "voice",
        "track": "voiceover",
        "trackId": "voiceover",
    }
    with engine.Running(
        made, Studio("ffmpeg", sources, tmp_path), p | {"clips": [graphic, said]}
    ) as page:
        page.mix(30, Fraction(30), tmp_path / "mix.wav")
    raw = (tmp_path / "mix.wav").read_bytes()
    assert np.abs(np.frombuffer(raw[-40_000:], np.int16)).max() > 300


def test_the_worker_says_whose_code_it_draws_with(tmp_path: Path) -> None:
    assert engine.find(tmp_path, "/none", "/none") is None
    engine.announce(tmp_path, engine.Engine("v:1", {}, editor="abc"))
    found = engine.find(tmp_path, "/none", "/none")
    assert found is not None and (found.version, found.editor) == ("v:1", "abc")
    # A worker from before this was written down: not known, instead of a guess.
    (tmp_path / engine.NOTE).write_text(json.dumps({"version": "v:0", "fonts": {}}))
    found = engine.find(tmp_path, "/none", "/none")
    assert found is not None and found.editor is None


def test_a_folder_can_hold_the_page_of_every_version(tmp_path: Path) -> None:
    chrome = tmp_path / "run"
    chrome.write_text("#!/bin/sh\n# 1.0\n")
    for name in ("0000000000000000", engine.EDITOR):
        (tmp_path / name).mkdir()
        (tmp_path / name / "index.html").write_text(name)
    found = engine.find(tmp_path, str(tmp_path), str(chrome))
    assert found is not None and found.page == tmp_path / engine.EDITOR
    chrome.write_text("#!/bin/sh\n# 1.1\n")  # another browser of the same size
    engine._built.cache_clear()
    again = engine.find(tmp_path, str(tmp_path), str(chrome))
    assert again is not None and again.version != found.version


def test_a_full_disk_is_a_failure_that_is_tried_again(monkeypatch: pytest.MonkeyPatch) -> None:
    def full(*_: Any) -> int:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "pwrite", full)
    with pytest.raises(StudioError) as e:
        engine._write(0, b"x", 0)
    assert (e.value.status, e.value.code) == (503, "engine_failed")


@needs_engine
def test_the_page_reaches_nothing_but_its_files(made: engine.Engine, tmp_path: Path) -> None:
    with engine.Running(made, Studio("ffmpeg", {}, tmp_path), demo()) as page:
        ask = "((u)=>fetch(u).then(r=>r.status,()=>'refused'))"
        assert page.page.call(ask, "https://example.com/") == "refused"
        assert page.page.call(ask, "/engine/../../../etc/passwd") in (404, "refused")
        assert page.page.call(ask, "/asset/unknown") in (404, "refused")
