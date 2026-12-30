"""Speed keyframes and backwards footage: the same places in the file as the editor computes, and
what the server makes of them (docs/58-studio-phase2.md)."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from app.studio import compositor, documents, drawable, footage, patches, renders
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


def _apply(doc: dict[str, Any], *rows: dict[str, Any]) -> dict[str, Any]:
    from pydantic import TypeAdapter

    parsed = TypeAdapter(list[patches.Patch]).validate_python(list(rows))
    return patches.apply(doc, parsed, patches.Scope(), lambda _: {"seconds": 3600.0})


def test_no_request_can_ask_for_endless_work() -> None:
    far = _speed((-(10**15), 0.25, "bezier"), (0, 4, "linear"))
    long = _speed((0, 0.25, "bezier"), (1_000_000, 0.26, "linear"))
    began = time.monotonic()
    for rows in (
        [{"op": "update", "clipId": "c",
          "value": {"sourceIn": 1e15, "extend": "loop", "keyframes": far}},
         {"op": "trim", "clipId": "c", "edge": "start", "delta": -1}],
        [{"op": "update", "sceneId": "s", "value": {"duration": 10**13}}],
        [{"op": "update", "clipId": "c", "value": {"sourceIn": 1e308 * 10}}],
        [{"op": "update", "clipId": "c", "value": {"keyframes": [
            {"prop": "speed", "frame": float("nan"), "value": 1}]}}],
        [{"op": "update", "clipId": "c", "value": {"keyframes": [
            {"prop": "speed", "frame": 0, "value": 1, "easing": "bezier", "bezier": [1, 2]},
            {"prop": "speed", "frame": 9, "value": 2}]}},
         {"op": "split", "clipId": "c", "frame": 5}],
    ):  # fmt: skip
        with pytest.raises(StudioError):
            _apply(_doc(_clip()), *rows)
    ramp = _speed((0, 0.25, "bezier"), (150_000, 0.26, "linear"))
    long_clip = _clip(duration=150_000, extend="loop", keyframes=ramp)
    more = [{"op": "insert", "clip": {**long_clip, "id": f"c{i}"}} for i in range(8)]
    with pytest.raises(StudioError, match="at most 200000 frames"):
        _apply(
            _doc(_clip()), {"op": "update", "sceneId": "s", "value": {"duration": 200_000}}, *more,
            {"op": "removeRange", "from": 199_990, "to": 199_999},
        )  # fmt: skip
    short = [{"op": "insert", "clip": {**_clip(duration=1, keyframes=ramp), "id": f"c{i}"}}
             for i in range(8)]  # fmt: skip
    with pytest.raises(StudioError, match="at most 200000 frames"):
        _apply(
            {**_doc(_clip(duration=1)), "scenes": [{"id": "s", "duration": 1}]}, *short,
            {"op": "update", "sceneId": "s", "value": {"duration": 150_001}},
        )  # fmt: skip
    # A short clip on a long ramp is worked out only as far as it goes.
    new = _apply(_doc(_clip()), {"op": "update", "clipId": "c", "value": {"keyframes": long}})
    assert footage.changing(new["clips"][0]) == 60
    assert time.monotonic() - began < 10  # a second or two, also on a busy machine


def test_a_document_with_speeds_the_editor_refuses_is_refused() -> None:
    def check(*clips: dict[str, Any], inside: dict[str, Any] | None = None) -> None:
        comps = [{"id": "x", "clips": [inside]}] if inside else []
        documents._check_speeds({"schema": 5, "clips": list(clips), "compositions": comps})

    check(_clip(keyframes=_speed((0, 0.25, "linear"), (9, 4, "linear"))))
    for value in (100, 0, 10**400, "#ffffff", True):
        bad = _clip(keyframes=[{"prop": "speed", "frame": 0, "value": value}])
        with pytest.raises(StudioError):
            check(bad)
        with pytest.raises(StudioError):
            check(inside=bad)
    ramp = _speed((0, 1, "linear"), (150_000, 2, "linear"))
    use = _clip(comp="x")
    check(use, inside=_clip(duration=150_000, keyframes=ramp))
    with pytest.raises(StudioError):  # each use of a composition is worked out
        check(use, use, inside=_clip(duration=150_000, keyframes=ramp))
    check(_clip(duration=150_000, keyframes=ramp))
    with pytest.raises(StudioError):
        check(*[_clip(duration=150_000, keyframes=ramp)] * 2)


def test_the_kept_pictures_share_one_allowance() -> None:
    st = compositor.Studio("ffmpeg", {}, Path("/nonexistent"))
    src = compositor.Source(Path("/nonexistent"), {})
    readers = [compositor.Frames(st, src, 30, (1080, 1920)) for _ in range(6)]
    for i, r in enumerate(readers):
        r.share(i + 1)
    assert readers[0].most == 11
    assert sum(r.most * 1080 * 1920 * 4 for r in readers) < 260_000_000


def test_a_key_at_a_whole_number_written_with_a_point_is_a_key() -> None:
    keys = [{"prop": "x", "frame": 5.0, "value": 1}, *_speed((0, 1, "linear"))]
    new = _apply(
        _doc(_clip(keyframes=keys)), {"op": "update", "clipId": "c", "value": {"name": "New"}}
    )
    assert new["clips"][0]["name"] == "New"
    keys[0]["frame"] = 5.5
    with pytest.raises(StudioError):
        _apply(_doc(_clip(keyframes=keys)), {"op": "update", "clipId": "c", "value": {"name": "N"}})
