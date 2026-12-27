"""Templates: one scene of a native timeline as data, to use again with other files and words.

Saving takes a scene, its clips (motion, effects, text styles, 3D, particles) and the tracks they
are on. Files become slots. Using a template answers ordinary edits (`scene.add`, `clip.add`,
`track.add`) for the editor or `.../edits`: no model, no rendering, nothing saved until then.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping
from typing import Any

from app.models.studio import StudioAsset
from app.studio.documents import asset_refs, stable
from app.studio.errors import StudioError

MAX_BYTES = 500_000
MAX_EDITS = 200  # what one request to .../edits takes
# What a scene's notes say about its look. The rest is about that one video: its script, sources,
# files, approval and lock.
KEPT_META = ("role", "camera", "animation", "branding")


def _swap(clip: dict[str, Any], change: Callable[[str], str]) -> None:
    """Rename every file reference of a clip (the places `asset_refs` reads)."""
    rows = [(clip, "assetId")]
    scene3d = clip.get("scene3d") or {}
    for ob in scene3d.get("objects") or []:
        rows.append((ob, "assetId"))
        rows += [(ob.get("material") or {}, k) for k in ("mapAssetId", "normalAssetId")]
    rows.append((scene3d.get("environment") or {}, "assetId"))
    for row, key in rows:
        if row.get(key):
            row[key] = change(row[key])


def save(
    timeline: dict[str, Any], scene_id: str, assets: Mapping[str, StudioAsset]
) -> dict[str, Any]:
    scene = next((s for s in timeline["scenes"] if s["id"] == scene_id), None)
    if scene is None:
        raise StudioError(404, "scene_not_found", "There is no such scene.")
    clips = copy.deepcopy([c for c in timeline["clips"] if c.get("sceneId") == scene_id])
    ids = {c["id"] for c in clips}
    if any(c.get("parentId") and c["parentId"] not in ids for c in clips):
        raise StudioError(422, "not_self_contained", "A layer is attached to one outside.")
    if any(c.get("comp") for c in clips):
        raise StudioError(
            422, "not_self_contained", "A layer shows a composition; replace it by its layers."
        )
    scene = copy.deepcopy(scene)
    if meta := scene.pop("meta", None):
        scene |= {"meta": kept} if (kept := {k: meta[k] for k in KEPT_META if k in meta}) else {}
    slots: dict[str, dict[str, Any]] = {}
    names: dict[str, str] = {}
    for c in clips:
        for ref in asset_refs(c):
            if ref not in names:
                a = assets[ref]
                names[ref] = f"slot-{len(names) + 1}"
                slots[names[ref]] = {
                    "type": a.media_type.split("/")[0], "role": a.role,
                    "item_id": (a.meta or {}).get("library"),
                }  # fmt: skip
        _swap(c, names.__getitem__)
    used = {c["trackId"] for c in clips}
    out = {
        "schema": timeline["schema"], "fps": timeline["fps"], "width": timeline["width"],
        "height": timeline["height"], "scene": scene, "clips": clips,
        "tracks": [copy.deepcopy(t) for t in timeline["tracks"] if t["id"] in used],
        "slots": slots,
    }  # fmt: skip
    too_many = len(out["clips"]) + len(out["tracks"]) + 1 > MAX_EDITS
    if too_many or len(stable(out).encode()) > MAX_BYTES:
        raise StudioError(413, "template_too_large", "This scene is too large for a template.")
    return out


def use(
    t: dict[str, Any], timeline: dict[str, Any], assets: Mapping[str, StudioAsset],
    fill: Mapping[str, str], index: int | None,
) -> tuple[list[dict[str, Any]], str, list[str]]:  # fmt: skip
    """(edits, new scene id, warnings)."""
    # A newer schema only adds fields, so an older template fits; its edits are checked anyway.
    if t["schema"] > timeline["schema"] or t["fps"] != timeline["fps"]:
        raise StudioError(
            422, "template_mismatch",
            f"The template has schema {t['schema']} and {t['fps']} fps, the project "
            f"{timeline['schema']} and {timeline['fps']}.",
        )  # fmt: skip
    if unknown := sorted(set(fill) - set(t["slots"])):
        raise StudioError(422, "unknown_slot", f"The template has no {unknown[0]}.")
    # A slot nobody filled takes its own library file, if the project has it.
    here = {
        str(a.meta["library"]): a.id
        for a in assets.values()
        if a.available and (a.meta or {}).get("library")
    }
    chosen: dict[str, str] = {}
    for slot, want in t["slots"].items():
        aid = fill.get(slot) or here.get(str(want["item_id"]))
        a = assets.get(aid) if aid else None
        if a is None or not a.available:
            raise StudioError(409, "slot_empty", f"Choose a file of this project for {slot}.")
        if a.media_type.split("/")[0] != want["type"]:
            raise StudioError(422, "slot_type", f"{slot} needs a file of type {want['type']}.")
        chosen[slot] = a.id
    taken = {r["id"] for field in ("scenes", "tracks", "clips") for r in timeline[field]}
    n = next(i for i in range(1, 100_000) if not any(x.startswith(f"tpl{i}-") for x in taken))
    prefix = f"tpl{n}-"
    scene_id = f"{prefix}scene"
    edits: list[dict[str, Any]] = []
    tracks: dict[str, str] = {}
    for i, track in enumerate(t["tracks"]):
        same = [x for x in timeline["tracks"] if x["type"] == track["type"]]
        same = [x for x in same if not x.get("locked") and x["id"] not in tracks.values()]
        same.sort(key=lambda x: x["id"] != track["id"])
        if same:
            tracks[track["id"]] = same[0]["id"]
        else:
            tracks[track["id"]] = f"{prefix}track{i + 1}"
            new = {**track, "id": tracks[track["id"]], "locked": False, "solo": False}
            edits.append({"op": "track.add", "track": new})
    scene = {**copy.deepcopy(t["scene"]), "id": scene_id}
    edits.append({"op": "scene.add", "scene": scene} | ({} if index is None else {"index": index}))
    names = {c["id"]: f"{prefix}clip{i + 1}" for i, c in enumerate(t["clips"])}
    for old in t["clips"]:
        c = copy.deepcopy(old)
        _swap(c, chosen.__getitem__)
        c |= {"id": names[c["id"]], "sceneId": scene_id, "trackId": tracks[c["trackId"]]}
        if c.get("parentId"):
            c["parentId"] = names[c["parentId"]]
        if c.get("groupId"):
            c["groupId"] = f"{prefix}{c['groupId']}"[:120]
        edits.append({"op": "clip.add", "clip": c})
    warnings = []
    if t["width"] * timeline["height"] != t["height"] * timeline["width"]:
        warnings.append("aspect")  # positions are percent, so check where things land
    return edits, scene_id, warnings
