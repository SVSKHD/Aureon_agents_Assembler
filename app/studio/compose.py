"""Compositions of timeline schema 5: layers used several times, kept once.

An instance is an ordinary clip that names a composition. Before anything is drawn, mixed or
hashed its layers are put below it, exactly as the editor does (src/lib/compose.ts).
"""

from __future__ import annotations

import json
from typing import Any

from app.studio.errors import StudioError

# What nobody sees or hears: changing it renders nothing again.
NOT_SHOWN = frozenset(
    {
        "caption", "hashtags", "coverAssetId", "name", "brief", "revision", "versions", "rendered",
        "updatedAt", "licensing", "origin", "markers", "archived", "category", "templateId",
        "schema", "renderDependencies",
    }
)  # fmt: skip


def expand(timeline: dict[str, Any]) -> dict[str, Any]:
    """The timeline with the layers of every instance written out. Unchanged without instances."""
    known = {c["id"]: c for c in timeline.get("compositions") or []}
    if not any(c.get("comp") for c in timeline["clips"]):
        return timeline
    clips: list[dict[str, Any]] = []
    for c in timeline["clips"]:
        clips.append(c)
        for k in known[c["comp"]]["clips"] if c.get("comp") else ():
            duration = min(k["duration"], c["duration"] - k["start"])
            if duration < 1:
                continue
            up = k.get("parentId")
            clips.append(
                {
                    **k, "id": f"{c['id']}:{k['id']}", "sceneId": c.get("sceneId"),
                    "start": c["start"] + k["start"], "duration": duration,
                    "parentId": f"{c['id']}:{up}" if up else c["id"],
                    "hidden": bool(k.get("hidden") or c.get("hidden")),
                    "volume": k.get("volume", 1) * c.get("volume", 1),
                }
            )  # fmt: skip
    return {**timeline, "clips": clips}


def shown(timeline: dict[str, Any]) -> dict[str, Any]:
    """Only what decides the picture and the sound, with the compositions written out: two
    documents that look and sound the same are equal here."""
    t = expand(timeline)
    out = {k: v for k, v in t.items() if k not in NOT_SHOWN and k != "compositions"}
    out["scenes"] = [{k: v for k, v in s.items() if k != "meta"} for s in t["scenes"]]
    return out


def _content(t: dict[str, Any], scene: dict[str, Any]) -> str:
    clips = [c for c in t["clips"] if c.get("sceneId") == scene["id"]]
    used = {c.get("comp") for c in clips}
    comps = [c for c in t.get("compositions") or [] if c["id"] in used]
    plain = {k: v for k, v in scene.items() if k != "meta"}
    return json.dumps([plain, clips, comps], sort_keys=True)


def check_locks(old: dict[str, Any], new: dict[str, Any]) -> None:
    """A locked scene stays as it is. Unlocking it, or changing its notes, is allowed."""
    after = {s["id"]: s for s in new["scenes"]}
    for s in old["scenes"]:
        if not (s.get("meta") or {}).get("locked"):
            continue
        n = after.get(s["id"])
        if n is None or _content(old, s) != _content(new, n):
            raise StudioError(
                409, "scene_locked", f"Scene {s['id']} is locked. Unlock it before changing it."
            )
