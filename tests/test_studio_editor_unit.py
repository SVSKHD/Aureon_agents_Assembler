"""Studio edits, render plans, media rules and files, without a database or FFmpeg."""

from __future__ import annotations

import copy
import os
import time
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
from pydantic import TypeAdapter

from app.core.config import Settings
from app.main import create_app
from app.models.studio import StudioAsset
from app.studio import documents, edits, media, renders, uploads
from app.studio.errors import StudioError
from app.studio.files import StudioFiles
from app.studio.platforms import rules
from tests.studio_helpers import BRAND, STUDIO, studio_root

EDITS: TypeAdapter[list[edits.Edit]] = TypeAdapter(list[edits.Edit])


def refused(code: str) -> Any:
    return pytest.raises(StudioError, match="") if not code else _Refused(code)


class _Refused:
    def __init__(self, code: str) -> None:
        self.code, self.ctx = code, pytest.raises(StudioError)

    def __enter__(self) -> None:
        self.exc = self.ctx.__enter__()

    def __exit__(self, *a: Any) -> bool:
        ok = self.ctx.__exit__(*a)
        assert self.exc.value.code == self.code, self.exc.value.message
        return bool(ok)


def test_no_studio_schema_renames_another_modules_schema(settings: Settings) -> None:
    names = create_app(settings).openapi()["components"]["schemas"]
    clash = [n for n in names if "__studio" in n]
    assert clash == []


# --- frame cuts ------------------------------------------------------------------------------


def _video(**facts: Any) -> StudioAsset:
    m = {"kind": "video", "fps": "30", "frames": 3000, "constantRate": True, **facts}
    return StudioAsset(id="video", sha256="a" * 64, meta={"media": m})


def _keys(segments: list[tuple[int, int]]) -> list[str]:
    edit = renders.frame_edit(_video(), segments, 900)
    assert edit is not None
    return [p.key for p in renders.cut_parts(edit)]


def test_moving_one_cut_changes_only_the_pieces_at_that_cut() -> None:
    before = _keys([(0, 1000), (1500, 3000)])
    after = _keys([(0, 1000), (1510, 3000)])
    assert len(before) == 9 and len(set(before) - set(after)) == 1
    assert _keys([(1500, 3000), (0, 1000)]) == before[4:] + before[:4]  # another order: all kept


def test_frame_ranges_are_checked_and_joined() -> None:
    edit = renders.frame_edit(_video(), [(0, 10), (10, 20), (30, 31)], 900)
    assert edit is not None and edit["segments"] == [[0, 20], [30, 31]]
    assert renders.frame_edit(_video(), [(0, 1500), (1500, 3000)], 900) is None  # the original
    for bad in ([(0, 3001)], [(5, 5)], [(-1, 5)], []):
        with refused("invalid_frame_range"):
            renders.frame_edit(_video(), bad, 900)
    with refused("render_too_long"):
        renders.frame_edit(_video(), [(0, 2000)], 60)
    with refused("variable_frame_rate"):
        renders.frame_edit(_video(constantRate=False), [(0, 5)], 900)
    with refused("frames_unknown"):
        renders.frame_edit(StudioAsset(id="v", sha256="a" * 64, meta={}), [(0, 5)], 900)


# --- native timelines ------------------------------------------------------------------------


def _timeline() -> dict[str, Any]:
    def clip(cid: str, scene: str | None, track: str, **kw: Any) -> dict[str, Any]:
        return {"id": cid, "sceneId": scene, "trackId": f"t-{track}", "track": track, "start": 0,
                "duration": 30, "name": cid, "volume": 1, **kw}  # fmt: skip

    cut = {"type": "cut", "frames": 0}
    return {
        "schema": 4, "id": "p", "brandId": BRAND, "name": "Reel", "kind": "video", "revision": 1,
        "fps": 30, "width": 1080, "height": 1920, "aspect": "9:16", "brief": "", "caption": "",
        "scenes": [
            {"id": f"s{i}", "name": f"S{i}", "duration": 60, "background": "#000",
             "transition": dict(cut)} for i in range(4)
        ],
        "tracks": [
            {"id": f"t-{t}", "type": t, "name": t, "volume": 1, "muted": False, "solo": False}
            for t in ("video", "text", "music")
        ],
        "clips": [
            clip("v0", "s0", "video", assetId="film"), clip("c1", "s1", "text", text="One"),
            clip("c2", "s2", "text", text="Two"), clip("m", None, "music", assetId="song"),
        ],
        "renderDependencies": [], "licensing": [], "versions": [], "rendered": None,
        "updatedAt": "2026-12-27T00:00:00Z",
    }  # fmt: skip


HASHES = {"film": "1" * 64, "song": "2" * 64}
MEDIA: dict[str, Any] = {
    "film": {"kind": "video", "audio": None},
    "song": {"kind": "audio", "audio": "mp3"},
}


def _changed(ops: list[dict[str, Any]], start: list[dict[str, Any]] | None = None) -> list[str]:
    base = edits.apply(_timeline(), EDITS.validate_python(start)) if start else _timeline()
    new = edits.apply(base, EDITS.validate_python(ops))
    documents.validate_timeline(new, BRAND, "p", set(HASHES))
    old = {p.key for p in renders.native_parts(base, HASHES, MEDIA)}
    return [p.id for p in renders.native_parts(new, HASHES, MEDIA) if p.key not in old]


def _again(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    before = {p.key for p in renders.native_parts(old, HASHES, MEDIA)}
    return [p.id for p in renders.native_parts(new, HASHES, MEDIA) if p.key not in before]


def test_what_is_not_seen_draws_nothing_again() -> None:
    base = _timeline()
    table = {"id": "lut1", "name": "Film", "size": 2, "data": "AA=="}
    volume = [{"prop": "volume", "frame": 0, "value": 0.5}]

    def clip(d: dict[str, Any], cid: str) -> dict[str, Any]:
        return next(c for c in d["clips"] if c["id"] == cid)

    copied = {**copy.deepcopy(base), "id": "other"}
    assert _again(base, copied) == []
    with_table = {**copy.deepcopy(base), "luts": [table]}
    assert _again(base, with_table) == []
    used = copy.deepcopy(with_table)
    clip(used, "c1")["effects"] = [{"iid": "e", "id": "lut", "params": {"lut": "lut1"}}]
    assert "scene:s1" in _again(with_table, used)
    louder = copy.deepcopy(base)
    clip(louder, "v0")["keyframes"] = volume
    assert [p for p in _again(base, louder) if p.startswith("scene")] == []


@pytest.mark.parametrize(
    ("op", "changed"),
    [
        ({"op": "clip.set", "id": "c1", "changes": {"text": "New"}}, ["scene:s1"]),
        ({"op": "clip.set", "id": "c1", "changes": {"name": "x", "locked": True}}, []),
        ({"op": "clip.set", "id": "m", "changes": {"volume": 0.5}}, ["sound"]),
        ({"op": "clip.set", "id": "v0", "changes": {"volume": 0}}, []),  # it has no sound
        ({"op": "clip.set", "id": "c1", "changes": {"sceneId": "s2"}}, ["scene:s1", "scene:s2"]),
        ({"op": "scene.set", "id": "s2", "changes": {"background": "#fff"}}, ["scene:s2"]),
        ({"op": "scene.set", "id": "s2", "changes": {"duration": 90}}, ["scene:s2", "sound"]),
        ({"op": "scene.set", "id": "s2", "changes": {"name": "x"}}, []),
        ({"op": "track.set", "id": "t-music", "changes": {"muted": True}}, []),  # no sound at all
        ({"op": "timeline.set", "changes": {"name": "Other"}}, []),
        ({"op": "scene.move", "id": "s3", "index": 0}, []),  # the music is on the whole video
        ({"op": "scene.remove", "id": "s3"}, ["sound"]),
        # The later scene draws the transition.
        (
            {"op": "scene.set", "id": "s2", "changes": {"transition": {"type": "fade",
             "frames": 10}}}, ["scene:s2"],
        ),
    ],
)  # fmt: skip
def test_an_edit_changes_only_the_parts_that_show_it(
    op: dict[str, Any], changed: list[str]
) -> None:
    assert _changed([op]) == changed


def test_dependencies_between_scenes_count() -> None:
    fade = {"op": "scene.set", "id": "s2", "changes": {"transition": {"type": "x", "frames": 9}}}
    text = {"op": "clip.set", "id": "c1", "changes": {"text": "New"}}
    assert _changed([text], [fade]) == ["scene:s1", "scene:s2"]
    parent = {"op": "clip.set", "id": "c2", "changes": {"parentId": "c1"}}
    move = {"op": "clip.set", "id": "c1", "changes": {"transform": {"x": 5}}}
    assert _changed([move], [parent]) == ["scene:s1", "scene:s2"]
    total = sum(s["duration"] for s in _timeline()["scenes"])
    mark = {**_timeline()["clips"][1], "id": "logo", "sceneId": None, "duration": total}
    logo = {"op": "clip.add", "clip": mark}
    everywhere = [f"scene:s{i}" for i in range(4)]
    assert _changed([logo]) == everywhere
    longer = {"op": "scene.set", "id": "s0", "changes": {"duration": 61}}
    assert _changed([longer], [logo]) == [
        "scene:s0",
        "scene:s3",
        "sound",
    ]  # the last one loses the logo
    mark["keyframes"] = [{"frame": 0, "prop": "x", "value": 1}]
    assert _changed([longer], [logo]) == [*everywhere, "sound"]  # the place in its animation moved


def test_changed_asset_bytes_change_the_part() -> None:
    old = renders.native_parts(_timeline(), HASHES, MEDIA)
    new = renders.native_parts(_timeline(), {**HASHES, "film": "3" * 64}, MEDIA)
    assert [a.id for a, b in zip(old, new, strict=True) if a.key != b.key] == ["scene:s0"]
    # A video whose sound is unknown is counted as heard.
    assert renders.native_parts(_timeline(), HASHES, {})[-1].key != old[-1].key


@pytest.mark.parametrize(
    ("op", "code"),
    [
        ({"op": "clip.set", "id": "zz", "changes": {"text": "x"}}, "edit_target_missing"),
        ({"op": "clip.set", "id": "c1", "changes": {"id": "c9"}}, "field_fixed"),
        ({"op": "timeline.set", "changes": {"brandId": "svskhd"}}, "field_fixed"),
        ({"op": "timeline.set", "changes": {"clips": []}}, "field_fixed"),
        ({"op": "scene.add", "scene": {"id": "s1", "duration": 5}}, "duplicate_id"),
        ({"op": "clip.add", "clip": {"duration": 5}}, "invalid_timeline"),
        ({"op": "track.remove", "id": "t-text"}, "track_in_use"),
    ],
)
def test_wrong_edits_are_refused(op: dict[str, Any], code: str) -> None:
    before = _timeline()
    with refused(code):
        edits.apply(before, EDITS.validate_python([op]))
    assert before == _timeline()


def test_merge_keeps_what_was_not_sent() -> None:
    doc = {"transform": {"x": 1, "y": 2}, "words": [1, 2], "text": "a"}
    edits.merge(doc, {"transform": {"x": 3}, "words": [9], "text": None})
    assert doc == {"transform": {"x": 3, "y": 2}, "words": [9]}


def test_outline_and_clips_are_small() -> None:
    out = edits.outline(_timeline())
    assert out["frames"] == 240 and [s["start"] for s in out["scenes"]] == [0, 60, 120, 180]
    assert [s["clips"] for s in out["scenes"]] == [1, 1, 1, 0] and out["clips_without_scene"] == 1
    ids = lambda **kw: [c["id"] for c in edits.clips_of(_timeline(), **kw)]  # noqa: E731
    assert ids(scene_id="s1", track_id=None, everywhere=False) == ["c1"]
    assert ids(scene_id=None, track_id=None, everywhere=True) == ["m"]


# --- commands --------------------------------------------------------------------------------


def test_commands_bound_the_decoder_and_join_without_encoding() -> None:
    a = media.picture_args(
        Path("/m/a b.mp4"), Path("/m/o.mp4"), start=300, frames=5, fps=Fraction(30), threads=2
    )
    i = a.index("-i")
    assert "-threads" in a[:i] and "-threads" in a[i:] and a[i + 1] == "file:/m/a b.mp4"
    assert float(a[a.index("-ss") + 1]) == pytest.approx(299.5 / 30)
    j = media.join_args(Path("/l"), Path("/o"), fps=Fraction(30), threads=2)
    assert j[j.index("-c:v") + 1] == "copy"
    assert media.list_file([Path("/m/it's.mp4")]) == "file '/m/it'\\''s.mp4'\n"
    for fps in (Fraction(30), Fraction(30000, 1001), Fraction(24)):
        assert (media.timescale(fps) / fps).denominator == 1


# --- platform rules --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("platform", "kind", "facts", "code"),
    [
        ("instagram", "reel", {}, None),
        ("instagram", "reel", {"seconds": 2.0}, "unsupported_duration"),
        ("instagram", "reel", {"seconds": 901.0}, "unsupported_duration"),
        ("instagram", "story", {"seconds": 61.0}, "unsupported_duration"),
        ("instagram", "reel", {"codec": "vp9"}, "unsupported_video"),
        ("instagram", "reel", {"fps": "15"}, "unsupported_video"),
        ("instagram", "reel", {"fps": "24000/1001"}, None),
        ("instagram", "reel", {"width": 2160}, "unsupported_video"),
        ("instagram", "reel", {"audio": None}, None),
        ("threads", "video", {"seconds": 301.0}, "unsupported_duration"),
        ("youtube", "short", {"seconds": 181.0}, "unsupported_duration"),
        ("youtube", "short", {"width": 1920, "height": 1080}, "unsupported_ratio"),
        ("youtube", "video", {"codec": "vp9", "width": 3840, "seconds": 4000.0}, None),
        ("instagram", "image", {"kind": "image", "width": 1080, "height": 1350}, None),
        ("instagram", "image", {"kind": "image", "width": 1080, "height": 1920},
         "unsupported_ratio"),
        ("instagram", "story", {"kind": "image", "width": 1080, "height": 1920}, None),
    ],
)  # fmt: skip
def test_documented_media_limits(
    platform: str, kind: str, facts: dict[str, Any], code: str | None
) -> None:
    base = {"kind": "video", "width": 1080, "height": 1920, "codec": "h264", "fps": "30",
            "seconds": 30.0, "audio": "aac", "sampleRate": 48000}  # fmt: skip
    if code is None:
        rules.check_facts({"assetId": "v"}, {**base, **facts}, platform, kind)
        return
    with refused(code):
        rules.check_facts({"assetId": "v"}, {**base, **facts}, platform, kind)


# --- files -----------------------------------------------------------------------------------


@pytest.fixture
def files(settings: Settings) -> StudioFiles:
    studio_root(settings)
    return StudioFiles(settings, STUDIO)


def test_the_least_recently_used_pieces_go_first(files: StudioFiles) -> None:
    for n in range(4):
        work = files.temp_dir()
        (work / "x.mp4").write_bytes(b"x" * 100)
        path = files.cache(work / "x.mp4", BRAND, f"{n}" * 64)
        os.utime(path, (1000 + n, 1000 + n))
    assert files.cached(BRAND, "0" * 64) is not None  # used now, so it is the newest
    assert files.cached("svskhd", "0" * 64) is None  # brands share nothing
    files.cache_max = 250
    assert files.trim_cache({"1" * 64}) == 200
    left = [n for n in range(4) if files.cached(BRAND, f"{n}" * 64)]
    assert left == [0, 1]


def test_old_work_is_removed_and_new_work_is_not(files: StudioFiles) -> None:
    old, new = files.temp_dir(), files.temp_dir()
    (old / "f").write_bytes(b"1")
    upload = files.root / "temp" / f"upload-{'0' * 32}"
    upload.write_bytes(b"1")
    other = files.root / "temp" / "mine.txt"
    other.write_bytes(b"1")
    past = time.time() - 3 * 86400
    for p in (old / "f", old, upload, other):
        os.utime(p, (past, past))
    assert files.clean_temp() == 2
    assert new.exists() and other.exists() and not old.exists() and not upload.exists()


def test_upload_pieces_go_on_exactly_where_the_file_ends(files: StudioFiles) -> None:
    uid = "a" * 32
    uploads._start(files, uid, 10)
    assert uploads.append(files, uid, 0, b"12345", 10) == 5
    with refused("upload_offset"):  # a repeated piece after a lost answer
        uploads.append(files, uid, 0, b"12345", 10)
    with refused("invalid_piece"):
        uploads.append(files, uid, 5, b"123456", 10)
    assert uploads.offset(files, uid) == 5
    assert uploads.append(files, uid, 5, b"67890", 10) == 10
    with refused("upload_not_found"):
        uploads.append(files, "b" * 32, 0, b"1", 10)


def test_roles_accept_their_own_kind_of_file() -> None:
    assert uploads.check_file("a.JPG", "cover") == "image/jpeg"
    for name, role in (
        ("a.mp4", "cover"),
        ("a.exe", "other"),
        ("a.mp4", "export"),
        ("a", "source"),
    ):
        with refused("unsupported_file"):
            uploads.check_file(name, role)
