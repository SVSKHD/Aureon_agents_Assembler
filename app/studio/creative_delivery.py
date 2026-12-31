"""Editable delivery contract for *new* creative project jobs.

editable-v2 (new jobs) is the editor's timeline schema 5, with the story of every scene, hashtags,
cover and compositions. editable-v1 (schema 4) stays for jobs that were asked for before it.
The v4 shape is exported from Studio frontend Phase 1.12's projectSchema.
The existing manual/legacy import rules remain unchanged.
This validates structure and media facts, not visual parity with the finished video.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator  # type: ignore[import-untyped]

from app.studio import compose, footage
from app.studio.documents import SCHEMA_5_FILE, Manifest, layers, parse_json, validate_timeline
from app.studio.errors import StudioError

V1, PROFILE = "editable-v1", "editable-v2"
PROFILES = (V1, PROFILE)
SCHEMA_FILE = Path(__file__).with_name("creative-project-v4.schema.json")
SCHEMA_FILES = {V1: SCHEMA_FILE, PROFILE: SCHEMA_5_FILE}
VISUAL = frozenset({"video", "image", "text", "shape", "animation", "overlay", "model3d"})


@lru_cache
def _schema() -> Draft202012Validator:
    return Draft202012Validator(parse_json(SCHEMA_FILE.read_bytes()))


def example_timeline(brand: str, project: str) -> dict[str, Any]:
    """Small, valid example with two separate scenes and native text; adapt to actual media."""
    scenes = [
        {"id": s, "name": s.title(), "duration": 450, "background": "#101010",
         "transition": {"type": "cut", "frames": 0}}
        for s in ("hook", "explanation")
    ]  # fmt: skip
    tracks = [
        {"id": t, "name": t.title(), "type": t, "locked": False, "hidden": False,
         "muted": False, "solo": False, "volume": 1}
        for t in ("video", "text")
    ]  # fmt: skip
    clips: list[dict[str, Any]] = []
    for scene in scenes:
        s = str(scene["id"])
        base = {
            "sceneId": s, "start": 0, "duration": 450, "sourceIn": 0, "sourceFps": 30,
            "extend": "none", "transform": {"x": 50, "y": 50, "scale": 1,
                                           "rotation": 0, "opacity": 1},
            "volume": 0, "speed": 1, "fadeIn": 0, "fadeOut": 0, "keyframes": [],
            "locked": False, "hidden": False,
        }  # fmt: skip
        clips += [
            {**base, "id": f"{s}-picture", "track": "video", "trackId": "video",
             "name": f"{s} picture", "assetId": f"{s}-asset", "fit": "cover"},
            {**base, "id": f"{s}-title", "track": "text", "trackId": "text",
             "name": f"{s} title", "text": "Replace with actual text",
             "style": {"font": "Geist", "size": 7, "color": "#ffffff",
                       "weight": 700, "align": "center"}},
        ]  # fmt: skip
    return {
        "schema": 4, "id": project, "brandId": brand, "name": "Example reel", "kind": "video",
        "revision": 1, "fps": 30, "width": 1080, "height": 1920, "aspect": "9:16",
        "brief": "", "caption": "Replace with actual caption", "scenes": scenes,
        "tracks": tracks, "clips": clips, "renderDependencies": [], "licensing": [],
        "versions": [], "rendered": {}, "updatedAt": "2026-01-01T00:00:00Z",
    }  # fmt: skip


def example_of(profile: str, brand: str, project: str) -> dict[str, Any]:
    """The example of one profile. Phase 2 adds the story, hashtags, cover and a composition."""
    out = example_timeline(brand, project)
    if profile == V1:
        return out
    out |= {"schema": 5, "hashtags": "#Example", "coverAssetId": "cover"}
    for scene, role in zip(out["scenes"], ("Hook", "Explanation"), strict=True):
        scene["meta"] = {
            "role": role, "script": "Replace with the words spoken in this scene",
            "sources": [{"claim": "Replace or leave out", "url": "https://example.com"}],
            "visualAssetId": f"{scene['id']}-asset",
        }  # fmt: skip
    # A label used in both scenes is kept once; each use is a clip that names it.
    label = copy.deepcopy(out["clips"][1])
    label |= {"id": "words", "sceneId": None, "name": "Words", "text": "Replace with a label"}
    label["transform"] |= {"y": 85}
    out["compositions"] = [{"id": "label", "name": "Label", "duration": 450, "clips": [label]}]
    for scene in out["scenes"]:
        use = copy.deepcopy(out["clips"][1])
        del use["text"], use["style"]
        use |= {"id": f"{scene['id']}-label", "sceneId": scene["id"], "name": "Label"}
        out["clips"].append({**use, "comp": "label"})
    return out


def _misfit(timeline: dict[str, Any]) -> str | None:
    """Where the timeline differs from the editor's format, if it does."""
    err = next(_schema().iter_errors(timeline), None)
    return None if err is None else "/".join(str(p) for p in err.absolute_path)[:200] or "root"


def keep_editable(old: dict[str, Any] | None, new: dict[str, Any] | None) -> None:
    """An edit must not turn a project the v4 editor can open into one it cannot. Older imports that
    never matched the full format keep the structural check alone."""
    if not old or not new or new.get("schema") != 4:
        return
    where = _misfit(new)
    if where is not None and _misfit(old) is None:
        raise StudioError(
            422, "invalid_timeline", f"The editor could not open this timeline: see '{where}'."
        )


def _refuse(message: str) -> StudioError:
    return StudioError(422, "creative_delivery_invalid", message)


def _shown(clip: dict[str, Any], by_id: dict[str, dict[str, Any]]) -> bool:
    """False when a layer can never be seen: it, or a layer it is attached to, has no size or no
    opacity, and nothing animates that."""
    up = by_id.get(clip.get("parentId") or "")
    if up is not None and not _shown(up, by_id):
        return False
    t = clip["transform"]
    moving = {k["prop"] for k in clip["keyframes"]}
    return (t["opacity"] > 0 or "opacity" in moving) and (
        (t["scale"] > 0 and t.get("scaleX", 1) != 0 and t.get("scaleY", 1) != 0)
        or bool(moving & {"scale", "scaleX", "scaleY"})
    )


def _check_story(timeline: dict[str, Any], roles: Mapping[str, str]) -> None:
    if roles.get(timeline.get("coverAssetId", "")) != "cover":
        raise _refuse("coverAssetId must name the delivered cover.")
    for s in timeline["scenes"]:
        if not (s.get("meta") or {}).get("role"):
            raise _refuse(f"Scene {s['id']} does not say which role it has in the story.")


def validate_delivery(
    manifest: Manifest, timeline: dict[str, Any] | None, caption: str, profile: str = PROFILE
) -> None:
    """Require a real source timeline plus finished deliverables for the editable profile."""
    roles = {a.id: a.role for a in manifest.assets}
    if (
        not manifest.native_project
        or timeline is None
        or not {"original_video", "cover"} <= set(roles.values())
        or not caption.strip()
    ):
        raise _refuse("Deliver a native timeline, original video, cover and non-empty caption.")
    validate_timeline(timeline, manifest.brand_id, manifest.project_id, set(roles))
    if profile == V1:
        if (where := _misfit(timeline)) is not None:
            raise _refuse(f"The timeline does not match the Studio v4 editor at '{where}'.")
    elif timeline["schema"] != 5:
        raise _refuse("Deliver timeline schema 5.")
    else:
        _check_story(timeline, roles)
    if timeline["kind"] != "video":
        raise _refuse("A creative reel must have a video timeline.")
    scenes = {s["id"]: s for s in timeline["scenes"]}
    tracks = {t["id"]: t for t in timeline["tracks"]}
    frames = sum(s["duration"] for s in scenes.values())
    covered: set[str] = set()
    if any(roles.get(c.get("assetId") or "") == "original_video" for c in layers(timeline)):
        raise _refuse("Use separate source assets, not the finished video as a timeline layer.")
    clips = compose.expand(timeline)["clips"]
    by_id = {c["id"]: c for c in clips}
    for clip in clips:
        scene = clip["sceneId"]
        duration = frames if scene is None else scenes[scene]["duration"]
        if clip["start"] + clip["duration"] > duration:
            raise _refuse(f"Clip {clip['id']} extends past its scene or the project.")
        asset = clip.get("assetId")
        if (
            scene is not None
            and clip["track"] in VISUAL
            and not clip["hidden"]
            and not tracks[clip["trackId"]]["hidden"]
            and _shown(clip, by_id)
            and (
                roles.get(asset) in ("scene", "image", "model")
                or (clip.get("text") or "").strip()
                or clip.get("shape")
                or clip.get("scene3d")
                or clip.get("particles")
            )
        ):
            covered.add(scene)
    if missing := sorted(scenes.keys() - covered):
        raise _refuse(f"Scene {missing[0]} lacks a separate visible editable visual layer.")
    previous = None
    for item in timeline["scenes"]:
        transition = item["transition"]
        if transition["type"] != "cut":
            limit = min(item["duration"], previous or item["duration"])
            if not 1 <= transition["frames"] <= limit:
                raise _refuse(f"Scene {item['id']} has a transition longer than its scenes.")
        previous = item["duration"]


def validate_export_facts(timeline: dict[str, Any], facts: dict[str, Any]) -> None:
    """The delivered original must describe exactly the same frame grid as the timeline."""
    try:
        fps = float(Fraction(str(facts.get("fps"))))
        expected_fps = float(timeline["fps"])
    except (ValueError, ZeroDivisionError, OverflowError):
        raise _refuse("The original video's frame rate is unknown.") from None
    if (
        facts.get("kind") != "video"
        or not facts.get("constantRate")
        or not facts.get("squarePixels", True)
        or facts.get("width") != timeline["width"]
        or facts.get("height") != timeline["height"]
        or facts.get("frames") != sum(s["duration"] for s in timeline["scenes"])
        or abs(fps - expected_fps) > 0.001
    ):
        raise _refuse("The original video does not match the editable timeline's frame grid.")


def validate_source_facts(
    timeline: dict[str, Any], assets: list[dict[str, Any]], original: dict[str, Any]
) -> None:
    """Reject unreadable media, disguised final exports and out-of-range source clips."""
    by_id = {a["id"]: a for a in assets}
    for clip in compose.expand(timeline)["clips"]:
        asset_id = clip.get("assetId")
        if not asset_id:
            continue
        asset = by_id[asset_id]  # references were checked by validate_delivery
        if asset["sha256"] == original["sha256"]:
            raise _refuse("A timeline layer is a byte-for-byte copy of the finished video.")
        media_type = asset["media_type"].partition("/")[0]
        if media_type not in ("video", "audio", "image"):
            if clip["track"] in ("video", "image", "voiceover", "music", "sfx"):
                raise _refuse(f"Clip {clip['id']} has an incompatible source file.")
            continue
        facts = asset.get("meta", {}).get("media", {})
        if facts.get("kind") != media_type:
            raise _refuse(f"Clip {clip['id']} has no readable source media.")
        # A video on a sound track is its sound alone: that is how the editor detaches it.
        sound = {"audio", "video"} if facts.get("audio") else {"audio"}
        expected = {
            "video": {"video"}, "image": {"image"},
            "voiceover": sound, "music": sound, "sfx": sound,
        }  # fmt: skip
        if clip["track"] in expected and media_type not in expected[clip["track"]]:
            raise _refuse(f"Clip {clip['id']} has an incompatible source file.")
        if media_type == "image" or clip["extend"] != "none":
            continue
        seconds = facts.get("seconds")
        if not isinstance(seconds, (int, float)) or seconds <= 0:
            raise _refuse(f"Clip {clip['id']} has an unknown source duration.")
        begin = clip["sourceIn"] / clip["sourceFps"]
        far = begin + footage.span(clip, clip["duration"], timeline["fps"]) / clip["sourceFps"]
        end = max(begin, far)
        # Probe durations are rounded; allow at most one source frame of discrepancy.
        if end > seconds + 1 / clip["sourceFps"] or far < -1 / clip["sourceFps"]:
            raise _refuse(f"Clip {clip['id']} extends past the end of its source media.")
