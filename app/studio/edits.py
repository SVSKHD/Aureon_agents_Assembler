"""Small edits of a native timeline: one scene, clip or track at a time.

The editor sends what changed, not the whole document (up to 12 MB, and more than nginx lets
through). All edits of a request are applied to a copy, the result is validated as a whole, and
it becomes one new revision, or nothing changes.
"""

from __future__ import annotations

import copy
from typing import Annotated, Any, Literal

from pydantic import Field

from app.studio.documents import IDENT, Strict
from app.studio.errors import StudioError

Id = Annotated[str, Field(pattern=IDENT)]
Changes = Annotated[dict[str, Any], Field(min_length=1, max_length=100)]


class SetTimeline(Strict):
    """Change document fields such as fps, size, caption, hashtags, cover or compositions."""

    op: Literal["timeline.set"]
    changes: Changes


class AddScene(Strict):
    op: Literal["scene.add"]
    scene: dict[str, Any]
    index: int | None = Field(default=None, ge=0, le=500)


class SetScene(Strict):
    op: Literal["scene.set"]
    id: Id
    changes: Changes


class MoveScene(Strict):
    op: Literal["scene.move"]
    id: Id
    index: int = Field(ge=0, le=500)


class RemoveScene(Strict):
    """Removes the scene and its clips."""

    op: Literal["scene.remove"]
    id: Id


class AddClip(Strict):
    op: Literal["clip.add"]
    clip: dict[str, Any]


class SetClip(Strict):
    """Text, timing, transform, effects, keyframes, volume: any field of one clip."""

    op: Literal["clip.set"]
    id: Id
    changes: Changes


class RemoveClip(Strict):
    op: Literal["clip.remove"]
    id: Id


class AddTrack(Strict):
    op: Literal["track.add"]
    track: dict[str, Any]
    index: int | None = Field(default=None, ge=0, le=100)


class SetTrack(Strict):
    op: Literal["track.set"]
    id: Id
    changes: Changes


class RemoveTrack(Strict):
    """Only an empty track."""

    op: Literal["track.remove"]
    id: Id


Edit = Annotated[
    SetTimeline | AddScene | SetScene | MoveScene | RemoveScene | AddClip | SetClip | RemoveClip
    | AddTrack | SetTrack | RemoveTrack,
    Field(discriminator="op"),
]  # fmt: skip
FIXED = frozenset({"id", "schema", "brandId", "scenes", "tracks", "clips"})


def merge(target: dict[str, Any], changes: dict[str, Any]) -> None:
    """JSON merge patch (RFC 7396): null removes a field, objects merge, lists are replaced."""
    for k, v in changes.items():
        if v is None:
            target.pop(k, None)
        elif isinstance(v, dict) and isinstance(target.get(k), dict):
            merge(target[k], v)
        else:
            target[k] = v


def merged(old: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
    """A changed copy. Nulls inside new objects remove nothing and are left out."""
    new: dict[str, Any] = copy.deepcopy(old)

    def into(target: dict[str, Any], patch: dict[str, Any]) -> None:
        for k, v in patch.items():
            if v is None:
                target.pop(k, None)
            elif isinstance(v, dict):
                if not isinstance(target.get(k), dict):
                    target[k] = {}
                into(target[k], v)
            else:
                target[k] = copy.deepcopy(v)

    into(new, changes)
    return new


def _bad(code: str, message: str) -> StudioError:
    return StudioError(422, code, message)


def apply(timeline: dict[str, Any], edits: list[Edit]) -> dict[str, Any]:
    """The changed copy. It still has to be validated (`projects.revise` does)."""
    doc: dict[str, Any] = copy.deepcopy(timeline)

    def find(field: str, rid: str) -> dict[str, Any]:
        for row in doc[field]:
            if row["id"] == rid:
                found: dict[str, Any] = row
                return found
        raise _bad("edit_target_missing", f"There is no {field[:-1]} {rid}.")

    def change(row: dict[str, Any], changes: dict[str, Any], fixed: frozenset[str]) -> None:
        if hit := fixed & changes.keys():
            raise _bad("field_fixed", f"{min(hit)} cannot be changed this way.")
        merge(row, changes)

    def add(field: str, row: dict[str, Any], index: int | None = None) -> None:
        rows = doc[field]
        if any(r["id"] == row.get("id") for r in rows):
            raise _bad("duplicate_id", f"The {field[:-1]} {row.get('id')} already exists.")
        rows.insert(len(rows) if index is None else index, row)
        if not isinstance(row.get("id"), str):  # later edits look rows up by id
            raise _bad("invalid_timeline", f"A new {field[:-1]} needs an id.")

    only_id = frozenset({"id"})
    for e in edits:
        match e:
            case SetTimeline():
                change(doc, e.changes, FIXED)
            case SetScene():
                change(find("scenes", e.id), e.changes, only_id)
            case SetTrack():
                change(find("tracks", e.id), e.changes, only_id)
            case SetClip():
                change(find("clips", e.id), e.changes, only_id)
            case AddScene():
                add("scenes", e.scene, e.index)
            case AddTrack():
                add("tracks", e.track, e.index)
            case AddClip():
                add("clips", e.clip)
            case MoveScene():
                row = find("scenes", e.id)
                doc["scenes"].remove(row)
                doc["scenes"].insert(e.index, row)
            case RemoveScene():
                doc["scenes"].remove(find("scenes", e.id))
                doc["clips"] = [c for c in doc["clips"] if c.get("sceneId") != e.id]
            case RemoveTrack():
                row = find("tracks", e.id)
                if any(c.get("trackId") == e.id for c in doc["clips"]):
                    raise _bad("track_in_use", f"Track {e.id} still has clips.")
                doc["tracks"].remove(row)
            case RemoveClip():
                doc["clips"].remove(find("clips", e.id))
    return doc


def outline(timeline: dict[str, Any]) -> dict[str, Any]:
    """The timeline without its clips: enough to find a scene, small enough for a prompt."""
    n: dict[Any, int] = {}
    for c in timeline["clips"]:
        n[c.get("sceneId")] = n.get(c.get("sceneId"), 0) + 1
    start, scenes = 0, []
    for s in timeline["scenes"]:
        scenes.append(
            {
                "id": s["id"], "name": str(s.get("name", ""))[:200], "start": start,
                "duration": s["duration"], "transition": s.get("transition"),
                "clips": n.get(s["id"], 0), "meta": s.get("meta"),
            }
        )  # fmt: skip
        start += s["duration"]
    return {
        "schema": timeline["schema"], "fps": timeline["fps"], "width": timeline["width"],
        "height": timeline["height"], "frames": start, "scenes": scenes,
        "tracks": timeline["tracks"], "clips_without_scene": n.get(None, 0),
        "compositions": [
            {"id": c["id"], "name": c["name"], "duration": c["duration"], "clips": len(c["clips"])}
            for c in timeline.get("compositions") or []
        ],
    }  # fmt: skip


def clips_of(
    timeline: dict[str, Any], *, scene_id: str | None, track_id: str | None, everywhere: bool
) -> list[dict[str, Any]]:
    return [
        c
        for c in timeline["clips"]
        if (track_id is None or c["trackId"] == track_id)
        and (scene_id is None or c.get("sceneId") == scene_id)
        and (not everywhere or c.get("sceneId") is None)
    ]
