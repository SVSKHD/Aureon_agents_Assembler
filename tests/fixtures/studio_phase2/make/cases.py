"""The random edits both sides are given: every operation, on real projects of the editor."""

from __future__ import annotations

import copy
import random
from typing import Any

Doc = dict[str, Any]


def complete(p: Doc) -> Doc:
    """Three demos use tracks they do not list; the editor's own check refuses them like that."""
    have = {t["id"] for t in p["tracks"]}
    extra = [
        {"id": c["trackId"], "type": c["track"], "name": c["track"], "locked": False,
         "hidden": False, "muted": False, "solo": False, "volume": 1}
        for c in p["clips"]
    ]  # fmt: skip
    more = {t["id"]: t for t in extra if t["id"] not in have}
    return {**p, "tracks": [*p["tracks"], *more.values()]}


def variants(projects: list[Doc]) -> dict[str, Doc]:
    projects = [complete(p) for p in projects]
    out = {p["id"]: p for p in projects if len(p["clips"]) > 5 and p["brandId"] != "aquakart"}
    base = copy.deepcopy(out["demo-motiondozze"])  # with layers used twice, notes and a lock
    text = next(c for c in base["clips"] if c["track"] == "text" and c["sceneId"])
    inner = {**copy.deepcopy(text), "id": "inner", "sceneId": None, "start": 0, "duration": 30}
    inner.pop("parentId", None)
    base["compositions"] = [{"id": "comp", "name": "Label", "duration": 40, "clips": [inner]}]
    for n, s in enumerate(base["scenes"][:2]):
        use = {k: v for k, v in copy.deepcopy(text).items() if k not in ("text", "style")}
        use |= {"id": f"use{n}", "sceneId": s["id"], "comp": "comp", "start": 5, "duration": 40}
        use["keyframes"] = []
        base["clips"].append(use)
    base["scenes"][0]["meta"] = {"role": "Hook", "script": "Said"}
    base["scenes"][2]["meta"] = {"locked": True}
    return {**out, "with-compositions": base}


def one(p: Doc, r: random.Random) -> Doc:
    c, s = r.choice(p["clips"]), r.choice(p["scenes"])
    total = sum(x["duration"] for x in p["scenes"])
    at = r.randrange(total)
    files = [x["assetId"] for x in p["clips"] if x.get("assetId")]
    new = {**copy.deepcopy(c), "id": "new-clip", "name": "New"}
    new.pop("parentId", None)
    values: list[Doc] = [
        {"volume": 0.5}, {"hidden": True}, {"start": r.randrange(60)}, {"name": "Other"},
        {"duration": r.randrange(1, 200)}, {"speed": r.choice([0.5, 1.5, 2])}, {"fadeIn": 5},
        {"locked": True}, {"sourceIn": r.randrange(40)},
    ]  # fmt: skip
    where: list[Doc] = [
        {"name": "Scene"}, {"background": "#123456"}, {"duration": r.randrange(1, 300)},
        {"transition": {"type": "fade", "frames": r.randrange(1, 12)}},
    ]  # fmt: skip
    spec: Doc = {"mode": r.choice(["gap", "footage", "image", "freeze", "scene"])}
    if spec["mode"] in ("footage", "image"):
        spec["assetId"] = r.choice(files)
    a, b = sorted((at, r.randrange(total)))
    if r.random() < 0.7:
        b = min(b, a + 60)
    options: list[Doc] = [
        {"op": "insert", "clip": new},
        {"op": "update", "clipId": c["id"], "value": r.choice(values)},
        {"op": "update", "sceneId": s["id"], "value": r.choice(where)},
        {"op": "delete", "clipId": c["id"]},
        {"op": "replace", "clipId": c["id"], "assetId": r.choice(files)},
        {"op": "split", "clipId": c["id"], "frame": at},
        {"op": "trim", "clipId": c["id"], "edge": r.choice(["start", "end"]),
         "delta": r.randrange(-40, 41)},
        {"op": "reorder", "sceneId": s["id"], "to": r.randrange(len(p["scenes"]))},
        {"op": "transform", "clipId": c["id"], "value": {r.choice("xy"): r.randrange(100)}},
        {"op": "removeRange", "from": a, "to": b},
        {"op": "insertFrames", "at": at, "frames": r.randrange(1, 50), "spec": spec},
    ]  # fmt: skip
    return r.choice(options)


def scope(p: Doc, r: random.Random) -> Doc:
    c = r.choice(p["clips"])
    return r.choice(
        [{}, {}, {}, {}, {}, {}, {}, {},
         {"sceneId": r.choice(p["scenes"])["id"]}, {"clipId": c["id"]},
         {"trackId": c["trackId"]}, {"range": [0, r.randrange(1, 300)]}]
    )  # fmt: skip


def plain(x: Any, known: dict[str, str]) -> Any:
    """Whole numbers alike in both languages, and new IDs by the order they appear in."""
    if isinstance(x, dict):
        return {k: plain(v, known) for k, v in x.items() if v is not None or k == "sceneId"}
    if isinstance(x, list):
        return [plain(v, known) for v in x]
    if isinstance(x, float):
        x = round(x, 6)
        return int(x) if x == int(x) else x
    return known.get(x, x) if isinstance(x, str) else x


def normal(before: Doc, after: Doc) -> Doc:
    old = {row["id"] for f in ("clips", "scenes") for row in before[f]}
    new = [row["id"] for f in ("scenes", "clips") for row in after[f] if row["id"] not in old]
    known = {rid: f"new{n}" for n, rid in enumerate(new)}
    fields = ("scenes", "clips", "tracks", "compositions")
    return {f: plain(after.get(f), known) for f in fields}


def change(doc: Doc, row: Doc) -> None:
    """Sets one value, or removes one, in place. {"at": [path], "set": value} or {"at", "drop"}."""
    *way, last = row["at"]
    for k in way:
        doc = doc[k]
    if row.get("drop"):
        del doc[last]
    else:
        doc[last] = row["set"]


def _set(value: Any, *at: Any) -> Doc:
    return {"at": list(at), "set": value}


# What a schema 5 document may and may not say; both sides must agree on each.
CHANGES: list[Doc] = [
    _set("Name", "name"), _set("#a #b", "hashtags"), _set("x" * 20_000, "hashtags"),
    _set("no-such-asset", "coverAssetId"), _set(5, "hashtags"), _set("x", "unknownField"),
    _set("Hook", "scenes", 0, "meta", "role"), _set({"role": "Hook"}, "scenes", 0, "meta"),
    _set({"role": "Villain"}, "scenes", 0, "meta"), _set({"locked": True}, "scenes", 0, "meta"),
    _set({"sources": [{"claim": "a", "url": "b"}]}, "scenes", 0, "meta"),
    _set({"sources": [{"claim": "a"}]}, "scenes", 0, "meta"),
    _set({"visualAssetId": "no-such-asset"}, "scenes", 0, "meta"),
    _set({"status": "approved"}, "scenes", 0, "meta"),
    _set(0, "scenes", 0, "duration"), _set(1.5, "scenes", 0, "duration"),
    _set({"type": "fade", "frames": 5000}, "scenes", 1, "transition"),
    _set({"type": "liquid", "frames": 5}, "scenes", 1, "transition"),
    _set({"type": "nothing", "frames": 5}, "scenes", 1, "transition"),
    _set(100_000, "clips", 0, "duration"), _set(-1, "clips", 0, "start"),
    _set("no-such-scene", "clips", 0, "sceneId"), _set("no-such-track", "clips", 0, "trackId"),
    _set("no-such-asset", "clips", 0, "assetId"), _set("no-such-clip", "clips", 0, "parentId"),
    _set("no-such-comp", "clips", 0, "comp"), _set("comic", "clips", 0, "blend"),
    _set("screen", "clips", 0, "blend"), _set(9, "clips", 0, "speed"),
    _set([{"frame": 3, "prop": "x", "value": 5}], "clips", 0, "keyframes"),
    _set([{"frame": 3, "prop": "danger", "value": 5}], "clips", 0, "keyframes"),
    _set([], "compositions"), _set("no-such-comp", "compositions", 0, "id"),
    _set("comp", "compositions", 0, "clips", 0, "comp"),
    _set("no-such-asset", "compositions", 0, "clips", 0, "assetId"),
    _set(0, "compositions", 0, "duration"),
    _set({"kind": "package", "importedAt": "now", "contentKey": "", "sceneHashes": {},
          "sources": [], "warnings": [], "flattened": False}, "origin"),
    _set({"kind": "package"}, "origin"),
    {"at": ["clips", 0, "transform"], "drop": True}, {"at": ["tracks", 0], "drop": True},
    {"at": ["caption"], "drop": True}, {"at": ["scenes"], "drop": True}, _set([], "scenes"),
    _set(6, "schema"), _set(0, "fps"), _set(20_000, "width"),
]  # fmt: skip
MANIFESTS: list[Doc] = [
    _set("Name", "title"), _set("", "title"), _set(2, "version"), _set("1", "version"),
    _set("other", "format"), _set(0, "fps"), _set("30", "fps"), _set(29.97, "fps"),
    _set("/etc/passwd", "final"), _set("../x.mp4", "final"), _set("a/./x.mp4", "final"),
    _set("a\\x.mp4", "final"), _set("c:x.mp4", "final"), _set("a//x.mp4", "final"),
    _set("Villain", "scenes", 0, "role"), _set("Payoff", "scenes", 0, "role"),
    _set("liquid", "scenes", 0, "transition"), _set("iris", "scenes", 0, "transition"),
    _set("s2", "scenes", 0, "id"), _set("a b", "scenes", 0, "id"), _set(".a", "scenes", 0, "id"),
    _set(0.1, "scenes", 0, "durationSec"), _set("3", "scenes", 0, "durationSec"),
    _set([], "scenes"), _set("red", "scenes", 0, "text", 0, "color"),
    _set(101, "scenes", 0, "text", 0, "x"), _set({"x": "http://a"}, "refs"),
    _set({"final.mp4": "spasta://a/b"}, "refs"), _set("ignored", "somethingElse"),
    _set(None, "music"), _set("yes", "sample"), {"at": ["brandId"], "drop": True},
    _set([{"path": "audio/s1.wav"}], "sfx"),
    _set({"engine": "Blender"}, "scenes", 0, "unrecreatable"),
]  # fmt: skip
