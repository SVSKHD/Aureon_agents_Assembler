"""Studio against the real Phase 2 editor: the same documents, patches and packages, and the
answers the editor's own code gave (tests/fixtures/studio_phase2, see its README)."""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import TypeAdapter

from app.studio import (
    claude_project,
    compose,
    documents,
    drawable,
    patches,
    proposals,
    renders,
    templates,
)
from app.studio.edits import SetScene
from app.studio.errors import StudioError

F = Path(__file__).parent / "fixtures" / "studio_phase2"
spec = importlib.util.spec_from_file_location("phase2_cases", F / "make" / "cases.py")
assert spec and spec.loader
cases = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cases)


def load(name: str) -> Any:
    return json.loads((F / name).read_text())


GOLDEN, DATA = load("golden.json"), load("projects.json")
PROJECTS: dict[str, dict[str, Any]] = cases.variants(DATA["projects"])
ASSETS = {a["id"]: a for a in DATA["assets"]}
SECONDS = {k: a["durationSec"] for k, a in ASSETS.items() if a.get("durationSec")}
SOUND = ("voiceover", "music", "sfx")
MEDIA = {
    k: {"kind": "audio" if a["kind"] in SOUND else a["kind"], "audio": a["kind"] in SOUND}
    for k, a in ASSETS.items()
}
PATCHES: TypeAdapter[list[patches.Patch]] = TypeAdapter(list[patches.Patch])


def digest(x: Any) -> str:
    return hashlib.sha256(json.dumps(x, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[
        :16
    ]


def patched(row: dict[str, Any]) -> dict[str, Any]:
    return patches.apply(
        PROJECTS[row["project"]],
        PATCHES.validate_python(row["patches"]),
        patches.Scope.model_validate(row["scope"]),
        lambda i: {"seconds": SECONDS.get(i)} if i in ASSETS else None,
    )


def test_every_patch_gives_the_editors_document() -> None:
    done, ops = 0, set()
    for n, row in enumerate(GOLDEN["patches"]):
        try:
            after = patched(row)
        except StudioError as exc:
            assert "error" in row, (n, row, exc.message)
            assert exc.code in ("patch_refused", "patch_out_of_scope", "scene_locked")
            continue
        assert "result" in row, (n, row)
        assert digest(cases.normal(PROJECTS[row["project"]], after)) == row["result"], (n, row)
        done += 1
        ops |= {x["op"] for x in row["patches"]}
    assert done > 250 and len(ops) == 10
    for word, code in (("is locked. Unlock", "scene_locked"), ("goes outside", "patch_out_of")):
        assert any(word in r.get("error", "") for r in GOLDEN["patches"]), code


def test_compositions_unfold_as_in_the_editor() -> None:
    for name, p in PROJECTS.items():
        assert digest(cases.plain(compose.expand(p)["clips"], {})) == GOLDEN["expand"][name]
    assert len(compose.expand(PROJECTS["with-compositions"])["clips"]) == 25


def test_only_changed_scenes_are_made_again() -> None:
    """Never less than the picture needs, and never more than the editor announces."""

    def keys(p: dict[str, Any]) -> dict[str, str]:
        hashes = {k: k for k in ASSETS}
        return {x.id: x.key for x in renders.native_parts(p, hashes, MEDIA)}

    kept = drawn = finer = 0
    for row in GOLDEN["patches"]:
        if "result" not in row:
            continue
        before, after = PROJECTS[row["project"]], patched(row)
        a, b = keys(before), keys(after)
        for s, editor in zip(after["scenes"], row["scenes"], strict=True):
            part = f"scene:{s['id']}"
            mine = a.get(part) != b[part]
            assert editor or not mine, (row, s["id"])
            if editor and not mine:  # the editor counts sound in; the picture is the same
                finer += 1
                silent = [
                    [c for c in compose.shown(p)["clips"]
                     if c["track"] not in renders.AUDIO_TRACKS and c["sceneId"] == s["id"]]
                    for p in (before, after)
                ]  # fmt: skip
                for c in (*silent[0], *silent[1]):
                    c["volume"] = 1
                assert cases.plain(silent[0], {}) == cases.plain(silent[1], {})
            kept, drawn = kept + (not mine), drawn + mine
        if row["sound"]:
            assert a.get("sound") != b.get("sound"), row
    assert kept > drawn > 100 and finer < 60


def test_schema_5_documents_are_judged_alike() -> None:
    stricter = 0
    for row in GOLDEN["checks"]:
        p = copy.deepcopy(PROJECTS[row["project"]])
        cases.change(p, row["change"])
        try:
            documents.validate_timeline(p, p["brandId"], p["id"], set(ASSETS), SECONDS)
        except StudioError as exc:
            if row["error"] is None:  # what the editor lets pass, Studio may have to refuse
                # A field the format does not have is dropped there and refused here.
                unknown = row["change"]["at"] == ["unknownField"] or "status" in str(row["change"])
                assert unknown or exc.code == "missing_asset", (row, exc.message)
                stricter += 1
        else:
            assert row["error"] is None, row
    assert stricter < 8


def test_the_editors_own_projects_are_accepted() -> None:
    p = load("sample-project.json")["project"]  # as its importer saves it, "ownHashes" too
    files = {a["id"] for a in load("sample-project.json")["assets"]}
    assert "ownHashes" in p["origin"]
    assert documents.validate_timeline(p, p["brandId"], p["id"], files) == "schema5"
    for p in PROJECTS.values():
        assert documents.validate_timeline(p, p["brandId"], p["id"], set(ASSETS)) == "schema5"


def test_manifests_are_judged_alike() -> None:
    text = (F / "claude-project.json").read_text()
    for row in GOLDEN["manifests"]:
        m = json.loads(text)
        cases.change(m, row["change"])
        try:
            claude_project.parse(json.dumps(m).encode())
        except StudioError:
            # "a//b" is one file to the browser, but no path Studio's file layer opens.
            assert row["error"] is not None or row["change"]["set"] == "a//x.mp4", row
        else:  # null for a file that is not there says the same as leaving it out
            assert row["error"] is None or row["change"]["set"] is None, row


def sample(missing: tuple[str, ...] = (), **change: Any) -> tuple[Any, list[dict[str, Any]]]:
    """The checked package and its files as the importer knows them after probing."""
    package = claude_project.parse(json.dumps({**load("claude-project.json"), **change}).encode())
    want = load("sample-project.json")
    facts = {a["name"]: a for a in want["assets"]}
    there = {f["path"] for f in want["files"]} - set(missing)
    found = claude_project.check(package, "prj_sample", there.__contains__)
    rows = []
    source = want["project"]["origin"]["sources"][0]
    for a in found.manifest.assets:
        name = a.path.rpartition("/")[2]
        f = facts.get(name) or {"contentHash": source["sha256"], "bytes": source["bytes"]}
        media = {"seconds": f.get("durationSec"), "fps": f.get("fps") and "30000/1001"}
        rows.append(
            {
                "id": a.id, "sha256": f["contentHash"], "bytes": f["bytes"],
                "meta": {"media": {k: v for k, v in media.items() if v}},
            }
        )  # fmt: skip
    return found, rows


def test_a_claude_package_becomes_the_editors_project() -> None:
    found, rows = sample()
    mine = claude_project.build(found, rows)
    want = load("sample-project.json")
    names = {a["id"]: a["name"] for a in want["assets"]}
    files = {a.id: a.path.rpartition("/")[2] for a in found.manifest.assets}

    def same(p: dict[str, Any], assets: dict[str, str]) -> Any:
        """Without what is random or only the browser's: IDs by order, times, hashes."""
        known = dict(assets) | {p["id"]: "project"}
        for field in ("scenes", "clips"):
            known |= {row["id"]: f"{field}{n}" for n, row in enumerate(p[field])}
        out = cases.plain(p, known)
        for field in ("contentKey", "sceneHashes", "ownHashes", "importedAt"):
            out["origin"].pop(field, None)
        for s in out["origin"]["sources"]:
            s.pop("blobKey", None)
        return {k: v for k, v in out.items() if k != "updatedAt"}

    assert same(mine, files) == same(want["project"], names)
    assert found.warnings == want["warnings"] == []
    ids = {a["id"] for a in rows}
    assert documents.validate_timeline(mine, "motiondozze", "prj_sample", ids) == "schema5"


def test_incomplete_packages_say_what_is_missing() -> None:
    found, rows = sample(
        ("clips/s2.mp4", "final.mp4"), width=720, height=1280,
        refs={"final.mp4": "spasta://renders/final.mp4"},
    )  # fmt: skip
    assert found.files["clips/s2.mp4"] == ("clip", "missing")
    assert found.files["final.mp4"] == ("final", "server")
    assert found.warnings == [
        "final.mp4: only a reference was delivered, not the file.",
        "clips/s2.mp4: not in the package.",
        "Frame size is 720 \u00d7 1280, not 1080 \u00d7 1920.",
    ]
    out = claude_project.build(found, rows)
    assert "originalVideoId" not in out["origin"]
    assert {"path": "final.mp4", "bytes": 0, "ref": "spasta://renders/final.mp4"} in out["origin"][
        "sources"
    ]
    assert any(c["name"].endswith("(file missing)") for c in out["clips"])
    ids = {a["id"] for a in rows}
    assert documents.validate_timeline(out, "motiondozze", "prj_sample", ids) == "schema5"


def test_a_package_with_everything() -> None:
    m = load("claude-project.json")
    m["scenes"][0]["unrecreatable"] = {"engine": "Blender", "source": "source/scene.py"}
    m["scenes"][1] = {"id": "s2", "title": "Empty", "durationSec": 1}
    found, rows = sample(
        scenes=m["scenes"], music="audio/s3.wav", hashtags=["#one", "two"],
        sfx=[{"path": "audio/s1.wav", "atSec": 1}, {"path": "audio/s1.wav", "atSec": 500}],
    )  # fmt: skip
    out = claude_project.build(found, rows)
    assert out["hashtags"] == "#one #two"
    clips = {c["id"]: c for c in out["clips"]}
    assert (clips["music"]["sceneId"], clips["music"]["volume"]) == (None, 0.4)
    assert (clips["sfx1"]["start"], "sfx2" in clips) == (30, False)
    assert any("Blender effects cannot be edited" in w for w in out["origin"]["warnings"])
    assert any(w == "Empty: no picture declared." for w in out["origin"]["warnings"])
    assert any("scenes add up to 7.0 s" in w for w in out["origin"]["warnings"])
    documents.validate_timeline(out, "motiondozze", "prj_sample", {a["id"] for a in rows})


@pytest.mark.parametrize("raw", [b"[]", b"{", b'{"version": 7}', b"x" * 2_000_001])
def test_broken_packages_are_refused(raw: bytes) -> None:
    with pytest.raises(StudioError) as e:
        claude_project.parse(raw)
    assert e.value.status in (413, 422)


def test_a_layer_that_never_changes_may_move() -> None:
    """A logo over the whole video does not draw every scene again when the scenes move."""
    base = copy.deepcopy(PROJECTS["md-reel-001"])
    total = sum(s["duration"] for s in base["scenes"])
    text = next(c for c in base["clips"] if c["track"] == "text")
    logo = {**text, "id": "mark", "sceneId": None, "start": 0, "duration": total}
    logo |= {"keyframes": [], "effects": [], "fadeIn": 0, "fadeOut": 0}

    def drawn(**more: Any) -> int:
        a = {**base, "clips": [*base["clips"], {**logo, **more}]}
        b = {**a, "scenes": [*a["scenes"][1:], a["scenes"][0]]}
        for s in (*a["scenes"], *b["scenes"]):
            s["transition"] = {"type": "cut", "frames": 0}
        x, y = (
            {q.id: q.key for q in renders.native_parts(p, {}, MEDIA) if q.kind == "picture"}
            for p in (a, b)
        )
        return sum(x[k] != y[k] for k in x)

    assert drawn() == 0
    assert drawn(keyframes=[{"frame": 0, "prop": "x", "value": 5}]) == len(base["scenes"])
    assert drawn(fadeIn=10) == len(base["scenes"])


def test_a_template_leaves_the_notes_of_its_video_behind() -> None:
    p = json.loads(json.dumps(load("sample-project.json")["project"]))
    scene = p["scenes"][1]
    scene["meta"] = {"role": "Data", "script": "words", "locked": True, "narrationAssetId": "x"}
    p["clips"] = [c for c in p["clips"] if c["sceneId"] == scene["id"] and not c.get("assetId")]
    t = templates.save(p, scene["id"], {})
    assert t["scene"]["meta"] == {"role": "Data"} and scene["meta"]["locked"]
    # A template of the older schema fits a newer project, not the other way round.
    assert templates.use({**t, "schema": 4}, p, {}, {}, None)[0]
    with pytest.raises(StudioError, match="schema"):
        templates.use(t, {**p, "schema": 4}, {}, {}, None)
    p["clips"][0]["comp"] = "c1"
    with pytest.raises(StudioError, match="composition"):
        templates.save(p, scene["id"], {})


def test_a_locked_scene_is_not_sent_to_a_model() -> None:
    p = json.loads(json.dumps(load("sample-project.json")["project"]))
    sid = p["scenes"][0]["id"]
    assert proposals.material(p, {}, sid, set())["scene"]["id"] == sid
    p["scenes"][0]["meta"]["locked"] = True
    with pytest.raises(StudioError) as e:
        proposals.material(p, {}, sid, set())
    assert e.value.code == "scene_locked"
    unlock = SetScene(op="scene.set", id=sid, changes={"meta": {"locked": None}})
    with pytest.raises(StudioError, match="something else"):
        proposals.check(p, [unlock], {}, p["brandId"], p["id"], sid, set())


def test_the_last_frame_of_a_file_may_be_used() -> None:
    """301 frames are 10.03333 s, kept as 10.033: the rounding must not cost a frame."""
    for fps in (24, 25, 30, 50, 60):
        for frames in range(1, 2000, 7):
            clip = {"id": "c", "assetId": "a", "extend": "none", "sourceIn": 0, "sourceFps": fps,
                    "speed": 1, "duration": frames}  # fmt: skip
            length = {"a": round(frames / fps, 3)}
            documents._check_sources({"fps": fps, "clips": [clip]}, length)
            assert (
                patches._source_max({"fps": fps}, clip, lambda _: {"seconds": length["a"]})
                == frames
            )
            with pytest.raises(StudioError):
                longer = {**clip, "duration": frames + 1}
                documents._check_sources({"fps": fps, "clips": [longer]}, length)


def test_a_cut_keeps_repeated_movement_and_keeping_the_pitch_only_mixes_again() -> None:
    p = copy.deepcopy(PROJECTS["demo-motiondozze"])
    c = next(c for c in p["clips"] if c.get("words") and c["duration"] > 20)
    c |= {"playback": {"mode": "loop"}, "keyframes": [
        {"prop": "x", "frame": f, "value": v, "easing": "linear"} for f, v in ((0, 10), (9, 90))
    ]}  # fmt: skip
    for part, a in ((patches._piece(p, c, 0, 15, lambda i: None), 0),
                    (patches._piece(p, c, 15, 20, lambda i: None), 15)):  # fmt: skip
        assert len(part["words"]) == len(c["words"])
        for f in range(part["duration"]):
            assert drawable.moving(part, f) + a == pytest.approx(drawable.moving(c, f + a))

    def keys(p: dict[str, Any]) -> dict[str, str]:
        return {x.id: x.key for x in renders.native_parts(p, {k: k for k in ASSETS}, MEDIA)}

    q = copy.deepcopy(p)
    heard = next(c for c in q["clips"] if c["track"] == "voiceover" and c["volume"])
    heard["keepPitch"] = True
    a, b = keys(p), keys(q)
    assert [k for k in a if a[k] != b[k]] == ["sound"]
