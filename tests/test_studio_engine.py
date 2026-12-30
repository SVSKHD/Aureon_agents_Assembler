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


@needs_engine
@pytest.mark.skipif(
    shutil.which("ffmpeg") is None and not os.environ.get("STUDIO_REQUIRE_MEDIA_TOOLS"),
    reason="needs ffmpeg",
)
def test_two_videos_in_one_frame_do_not_mix(made: engine.Engine, tmp_path: Path) -> None:
    """Every video picture arrives at the same place of the shared file."""
    sources = {}
    for name, colour, size in (("red", "red", "64x64"), ("blue", "blue", "32x96")):
        f = tmp_path / f"{name}.mp4"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color={colour}:s={size}:r=30:d=1",
             "-pix_fmt", "yuv420p", str(f)], check=True,
        )  # fmt: skip
        w, h = map(int, size.split("x"))
        sources[name] = Source(
            f, {"kind": "video", "width": w, "height": h, "fps": "30", "seconds": 1.0}
        )
    p = demo()
    scene = {**p["scenes"][0], "duration": 20, "transition": {"type": "cut", "frames": 0}}
    like = next(c for c in p["clips"] if c.get("text"))
    like = {k: v for k, v in like.items() if k not in ("text", "style", "words")}

    def layer(name: str, x: float) -> dict[str, Any]:
        move = {**like["transform"], "x": x, "y": 50, "scale": 0.3, "rotation": 0, "opacity": 1}
        return {
            **like, "id": name, "assetId": name, "track": "video", "trackId": "video",
            "sceneId": scene["id"], "start": 0, "duration": 20, "sourceIn": 0, "sourceFps": 30,
            "speed": 1, "extend": "none", "keyframes": [], "effects": [], "fadeIn": 0,
            "fadeOut": 0, "transform": move,
        }  # fmt: skip

    p = {**p, "scenes": [scene], "clips": [layer("red", 25), layer("blue", 75)]}
    with engine.Running(made, Studio("ffmpeg", sources, tmp_path), p) as page:
        for n in (3, 4, 9):
            seen = pixels(page.frame(n)).reshape(p["height"], p["width"], 3)
            left, right = (
                seen[p["height"] // 2, p["width"] // 4],
                seen[p["height"] // 2, p["width"] * 3 // 4],
            )
            assert left[0] > 200 and left[2] < 60, (n, left)
            assert right[2] > 200 and right[0] < 60, (n, right)


@needs_engine
def test_the_page_reaches_nothing_but_its_files(made: engine.Engine, tmp_path: Path) -> None:
    with engine.Running(made, Studio("ffmpeg", {}, tmp_path), demo()) as page:
        ask = "((u)=>fetch(u).then(r=>r.status,()=>'refused'))"
        assert page.page.call(ask, "https://example.com/") == "refused"
        assert page.page.call(ask, "/engine/../../../etc/passwd") in (404, "refused")
        assert page.page.call(ask, "/asset/unknown") in (404, "refused")
