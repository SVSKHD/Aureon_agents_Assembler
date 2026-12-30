"""Speed keyframes and backwards footage: the same places in the file as the editor computes, and
what the server makes of them (docs/58-studio-phase2.md)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.studio import drawable, footage, patches, renders
from app.studio.errors import StudioError

CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "studio_phase2" / "footage.json").read_text()
)
near = pytest.approx


def _clip(**kw: Any) -> dict[str, Any]:
    return {
        "id": "c", "name": "c", "sceneId": "s", "start": 0, "duration": 60, "assetId": "a",
        "track": "video", "trackId": "video", "sourceFps": 30, "sourceIn": 0, "speed": 1,
        "extend": "none", "keyframes": [], "volume": 1, "fadeIn": 0, "fadeOut": 0,
        "transform": {}, "locked": False, "hidden": False, **kw,
    }  # fmt: skip


def _doc(clip: dict[str, Any], fps: float = 30) -> dict[str, Any]:
    track = {"id": "video", "type": "video", "name": "Video", "locked": False, "hidden": False}
    scene = {"id": "s", "duration": 1000, "background": "#000", "transition": {"type": "cut"}}
    return {"fps": fps, "scenes": [scene], "clips": [clip], "tracks": [track]}


def _speed(*keys: tuple[int, float, str]) -> list[dict[str, Any]]:
    return [{"prop": "speed", "frame": f, "value": v, "easing": e} for f, v, e in keys]


def _where(c: dict[str, Any]) -> tuple[Any, ...]:
    return c["start"], c["duration"], near(c["sourceIn"], abs=2e-6), c["keyframes"]


def test_the_same_places_as_in_the_editor() -> None:
    for r in CASES:
        c, fps = r["clip"], r["fps"]
        assert footage.played(c, r["at"]) == near(r["played"], abs=1e-6)
        assert footage.played(c, -r["at"]) == near(r["back"], abs=1e-6)
        assert footage.span(c, c["duration"], fps) == near(r["span"], abs=1e-6)
        if c["extend"] == "none":  # else it never runs out
            assert footage.left(c, r["seconds"], fps) == r["left"]
        assert footage.before(c, r["seconds"], fps) == r["before"]
        assert footage.still(c, r["at"] - 1, fps, r["seconds"]) == r["still"]
    assert sum(bool(r["clip"].get("reverse")) for r in CASES) > 10
    assert sum(footage.ramped(r["clip"]) for r in CASES) > 30


def test_cuts_and_trims_as_in_the_editor() -> None:
    for r in CASES:
        p, at = _doc(r["clip"], r["fps"]), r["clip"]["start"] + r["at"]

        def info(asset: str, r: dict[str, Any] = r) -> dict[str, Any] | None:
            seconds = r["seconds"] if asset == "a" else r.get("other")
            return {"seconds": seconds} if seconds else None

        rows = patches._split(p, "c", at, info)["clips"]
        assert [_where(c) for c in rows] == [_where(c) for c in r["split"]]
        rows = patches._remove(p, at, at + 1, info)["clips"]
        assert [_where(c) for c in rows] == [_where(c) for c in r["cut"]]
        trim = patches.Trim(op="trim", clipId="c", edge="start", delta=r["delta"])
        assert _where(patches._trim(p, trim, info)["clips"][0]) == _where(r["trim"])
        x = patches.Replace(op="replace", clipId="c", assetId="b")
        new = patches._one(p, x, info)["clips"][0]
        assert new["sourceIn"] == near(r["replaced"]["sourceIn"], abs=2e-6)
        assert new["extend"] == r["replaced"]["extend"]
    assert sum(r["clip"]["extend"] == "loop" for r in CASES) > 10


def test_footage_that_runs_out_is_refused() -> None:
    def info(_: str) -> dict[str, Any]:
        return {"seconds": 4.0}

    def check(**kw: Any) -> None:
        c = _clip(**kw)
        patches._check(_doc(c), c, info)

    check(duration=120)
    check(duration=60, keyframes=_speed((0, 2, "linear")))
    check(duration=120, sourceIn=120, reverse=True)
    for bad in (
        {"duration": 61, "keyframes": _speed((0, 2, "linear"))},
        {"duration": 60, "sourceIn": 59, "reverse": True},
        {"duration": 2, "sourceIn": 121, "reverse": True},
        {"duration": 2, "keyframes": _speed((0, 5, "linear"))},
        {"duration": 2, "keyframes": [{"prop": "speed", "frame": 0, "value": "#ffffff"}]},
    ):
        with pytest.raises(StudioError):
            check(**bad)


def test_other_footage_plays_backwards_from_its_own_end() -> None:
    p = _doc(_clip(sourceIn=100, reverse=True))
    x = patches.Replace(op="replace", clipId="c", assetId="b")

    def placed(seconds: float) -> tuple[Any, str]:
        c = patches._one(p, x, lambda _: {"seconds": seconds})["clips"][0]
        return c["sourceIn"], c["extend"]

    assert placed(10) == (60, "none")
    assert placed(1) == (30, "hold")


def test_the_simple_compositor_says_what_it_cannot_do() -> None:
    no: set[str] = set()
    drawable._clip(_clip(reverse=True, keyframes=_speed((0, 2, "linear"))), no)
    assert no == {"reverse", "keyframes:speed"}


def test_only_what_is_heard_makes_the_sound_again() -> None:
    def key(clip: dict[str, Any], **track: Any) -> str:
        d = _doc(clip)
        d["tracks"][0] |= {"muted": False, "solo": False, "volume": 1, **track}
        d |= {"width": 1080, "height": 1920}
        media = {"a": {"kind": "video", "audio": "aac"}}
        return next(p.key for p in renders.native_parts(d, {"a": "1" * 64}, media)
                    if p.kind == "sound")  # fmt: skip

    before = key(_clip())
    assert key(_clip(), pan=0) == before
    assert key(_clip(keyframes=[{"prop": "x", "frame": 0, "value": 1}])) == before
    others = {
        key(_clip(), pan=0.5), key(_clip(reverse=True)),
        key(_clip(keyframes=_speed((0, 2, "linear")))),
    }  # fmt: skip
    assert len(others | {before}) == 4
