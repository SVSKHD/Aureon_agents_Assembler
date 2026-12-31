"""The editor's eleven patch operations, on the server.

`edits.py` sets fields; these move time: split, trim, remove or insert frames. The rules are the
Phase 2 editor's (src/lib/patch.ts, ops.ts), so the same patch gives the same document here as
there: tests/test_studio_phase2.py compares them. No model is involved. A patch that would touch a
locked clip, track or scene, or anything outside the scope it was allowed for, changes nothing.
"""

from __future__ import annotations

import math
import time
import uuid
from collections.abc import Callable, Mapping
from typing import Annotated, Any, Literal

from pydantic import Field

from app.core.logging import get_logger
from app.studio import compose, drawable, footage
from app.studio.documents import IDENT, Strict, stable
from app.studio.errors import StudioError

log = get_logger("studio.patches")

Doc = dict[str, Any]
Info = Callable[[str], Mapping[str, Any] | None]  # asset id -> {"seconds": ...}
Id = Annotated[str, Field(pattern=IDENT)]
Frame = Annotated[int, Field(ge=0, le=1_000_000)]

AUDIO = ("voiceover", "music", "sfx")
LONGEST = 1_000_000  # frames, as in the schema
SECONDS = 20.0  # for all patches of one request
TOO_FAST = f"Speed may change over at most {footage.MOST} frames of a project."
TIMED = (*AUDIO, "video", "animation", "subtitle")
ACCEPTS = {
    "audio": AUDIO,
    "text": ("text", "subtitle", "logo", "overlay"),
    "shape": ("shape", "mask", "overlay", "animation"),
    "adjust": ("adjustment",),
    "media": ("video", "image", "overlay", "animation", "logo", "model3d", "mask"),
}
POSE = {
    "x": 50, "y": 50, "scale": 1, "scaleX": 1, "scaleY": 1, "rotation": 0, "anchorX": 50,
    "anchorY": 50, "opacity": 1,
}  # fmt: skip


# --- the operations, as the editor sends them --------------------------------------------------


class Insert(Strict):
    op: Literal["insert"]
    clip: dict[str, Any]


class Update(Strict):
    """Of one clip, or of one scene: name, background, transition, duration."""

    op: Literal["update"]
    clipId: Id | None = None
    sceneId: Id | None = None
    value: dict[str, Any] = Field(min_length=1, max_length=100)


class Delete(Strict):
    op: Literal["delete"]
    clipId: Id


class Replace(Strict):
    op: Literal["replace"]
    clipId: Id
    assetId: Id


class Split(Strict):
    """At a frame of the whole video."""

    op: Literal["split"]
    clipId: Id
    frame: Frame


class Trim(Strict):
    op: Literal["trim"]
    clipId: Id
    edge: Literal["start", "end"]
    delta: int = Field(ge=-1_000_000, le=1_000_000)


class Reorder(Strict):
    op: Literal["reorder"]
    sceneId: Id
    to: int = Field(ge=0, le=500)


class Transform(Strict):
    op: Literal["transform"]
    clipId: Id
    value: dict[str, float] = Field(min_length=1, max_length=9)


class RemoveRange(Strict):
    """The frames [from, to) of the whole video; what follows moves up."""

    op: Literal["removeRange"]
    from_: Frame = Field(alias="from")
    to: Frame


class InsertSpec(Strict):
    mode: Literal["gap", "footage", "image", "freeze", "scene"]
    assetId: Id | None = None
    sourceIn: float | None = Field(default=None, ge=0)
    sourceFps: float | None = Field(default=None, ge=1, le=240)
    name: str | None = Field(default=None, max_length=200)


class InsertFrames(Strict):
    op: Literal["insertFrames"]
    at: Frame
    frames: int = Field(ge=1, le=1_000_000)
    spec: InsertSpec


Patch = Annotated[
    Insert | Update | Delete | Replace | Split | Trim | Reorder | Transform | RemoveRange
    | InsertFrames,
    Field(discriminator="op"),
]  # fmt: skip


class Scope(Strict):
    """What the patches may touch; every field narrows it. Empty = the whole project."""

    sceneId: Id | None = None
    clipId: Id | None = None
    trackId: Id | None = None
    range: tuple[Frame, Frame] | None = None
    assetId: Id | None = None


# --- helpers ---------------------------------------------------------------------------------


def fail(message: str) -> StudioError:
    return StudioError(422, "patch_refused", message)


def new_id(kind: str) -> str:
    return f"{kind}_{uuid.uuid4().hex[:12]}"


def part_id(of: Doc) -> str:
    """A new id for a part of a clip. Chance in effects goes by what stands before the first "_",
    so the part keeps it and looks the same."""
    head = str(of["id"]).split("_", 1)[0]
    return new_id(head if 0 < len(head) <= 80 else "clip")


def total(p: Doc) -> int:
    return sum(s["duration"] for s in p["scenes"])


def starts(p: Doc) -> dict[str, int]:
    at, out = 0, {}
    for s in p["scenes"]:
        out[s["id"]] = at
        at += s["duration"]
    return out


def begin(p: Doc, c: Doc) -> int:
    """The clip's first frame in the whole video."""
    first: int = (starts(p).get(c["sceneId"], 0) if c["sceneId"] else 0) + c["start"]
    return first


def scene_at(p: Doc, frame: int) -> tuple[Doc, int]:
    at = 0
    for s in p["scenes"]:
        if frame < at + s["duration"]:
            return s, at
        at += s["duration"]
    last = p["scenes"][-1]
    return last, at - last["duration"]


def _number(v: float) -> float | int:
    """As JavaScript would write it: no .0, six decimals."""
    v = math.floor(v * 1e6 + 0.5) / 1e6
    return int(v) if v == int(v) else v


def _find(p: Doc, field: str, rid: str) -> Doc:
    found: Doc | None = next((x for x in p[field] if x["id"] == rid), None)
    if found is None:
        raise fail(f"That {field[:-1]} no longer exists: {rid}.")
    return found


def _locked(p: Doc, c: Doc) -> bool:
    return bool(c["locked"] or _find(p, "tracks", c["trackId"])["locked"])


def _guard(p: Doc, c: Doc) -> None:
    if _locked(p, c):
        raise fail(f"“{c['name']}” is locked. Unlock the track or clip first.")


def _kind(c: Doc) -> str:
    if c["track"] in AUDIO:
        return "audio"
    if c.get("shape"):
        return "shape"
    if c["track"] == "adjustment":
        return "adjust"
    return "text" if c.get("text") is not None else "media"


def _moves(c: Doc) -> bool:
    """Its picture or sound goes on with time (a frozen frame's does not)."""
    return c["track"] in TIMED and c["extend"] != "freeze"


def _end(p: Doc, c: Doc) -> int:
    return int(_find(p, "scenes", c["sceneId"])["duration"]) if c["sceneId"] else total(p)


def _source_max(p: Doc, c: Doc, info: Info, most: float = math.inf) -> float:
    """How long the source of a clip lasts. Of a speed ramp only `most` frames are looked at."""
    seconds = _seconds(c, info)
    if not seconds or c["extend"] != "none":
        return math.inf
    return footage.left(c, seconds, p["fps"], most)


def _check(p: Doc, c: Doc, info: Info) -> None:
    name = c["name"]
    if type(c["start"]) is not int or type(c["duration"]) is not int or c["start"] < 0:
        raise fail(f"“{name}” needs whole frames.")
    if c["duration"] < 1:
        raise fail(f"“{name}” must last at least one frame.")
    if not (c["sourceIn"] >= 0 and c["sourceFps"] > 0 and 0.25 <= c["speed"] <= 4):
        raise fail(f"“{name}” has an invalid source position or speed.")
    if c["duration"] > LONGEST or not math.isfinite(c["sourceIn"]):
        raise fail(f"“{name}” is too long.")
    if any(
        not (abs(k["frame"]) <= LONGEST and k["frame"] == int(k["frame"])) for k in c["keyframes"]
    ):
        raise fail(f"“{name}” has a keyframe at an impossible place.")
    if any(
        k["prop"] == "speed" and not (type(k["value"]) in (int, float) and 0.25 <= k["value"] <= 4)
        for k in c["keyframes"]
    ):
        raise fail(f"“{name}”: every speed key must be between 0.25 and 4.")
    if c["start"] + c["duration"] > _end(p, c):
        raise fail(f"“{name}” would run past its end.")
    if c["duration"] > _source_max(p, c, info, c["duration"]):
        raise fail(f"“{name}” would run past the end of its source. Set loop or freeze.")


def _put(p: Doc, cid: str, *rows: Doc) -> Doc:
    return {**p, "clips": [y for x in p["clips"] for y in (rows if x["id"] == cid else (x,))]}


def _slice_keys(c: Doc, a: int, b: int) -> list[Doc]:
    """The keyframes of the piece [a, b), with those just outside it that still shape it."""
    out: list[Doc] = []
    for prop in dict.fromkeys(k["prop"] for k in c["keyframes"]):
        keys = sorted((k for k in c["keyframes"] if k["prop"] == prop), key=lambda k: k["frame"])
        lo, hi = 0, len(keys) - 1
        while lo < len(keys) - 1 and keys[lo + 1]["frame"] <= a:
            lo += 1
        # A speed counts in the middle of a frame: the last one still needs the key after it.
        while hi > 0 and keys[hi - 1]["frame"] >= (b if prop == "speed" else b - 1):
            hi -= 1
        out += [{**k, "frame": k["frame"] - a} for k in keys[lo : max(lo, hi) + 1]]
    return out


def _seconds(c: Doc, info: Info) -> float | None:
    """How long the file of a clip is, where that is known."""
    return (info(c["assetId"]) or {}).get("seconds") if c.get("assetId") else None


def _shifted(p: Doc, c: Doc, frames: int, info: Info) -> float | int:
    """The source position of a clip that begins this many frames later."""
    if not _moves(c):
        return c["sourceIn"]  # type: ignore[no-any-return]
    at = c["sourceIn"] + footage.span(c, frames, p["fps"])
    return max(0, _number(footage.settled(c, at, _seconds(c, info))))


def _piece(p: Doc, c: Doc, a: int, b: int, info: Info, cid: str | None = None) -> Doc:
    """The frames [a, b) of a clip: source, keyframes, fades and word times go with them."""
    out = {
        **c, "id": cid or c["id"], "start": c["start"] + a, "duration": b - a,
        "sourceIn": _shifted(p, c, a, info),
        # Repeated movement goes by the whole span of its keys.
        "keyframes": _slice_keys(c, a, b)
        if (c.get("playback") or {}).get("mode", "once") == "once"
        else [{**k, "frame": k["frame"] - a} for k in c["keyframes"]],
    }  # fmt: skip
    for name, more in (("lead", a), ("trail", c["duration"] - b)):
        out.pop(name, None)
        if value := (c.get(name) or 0) + more:
            out[name] = value
    if c.get("words") is not None:
        # All of them: an effect finds its word by counting, and the text stays whole.
        out["words"] = [{**w, "from": w["from"] - a, "to": w["to"] - a} for w in c["words"]]
    return out


def _pose_at(c: Doc, frame: int) -> Doc:
    """The transform a clip has at one of its frames."""
    if c.get("motionPath"):
        raise fail(f"“{c['name']}” follows a path. Insert the frames before or after it.")
    at = drawable.moving(c, frame)
    base = {**POSE, **c["transform"]}
    return {k: _plain(drawable.value(c["keyframes"], k, at, float(base[k]))) for k in POSE}


def _plain(v: float) -> float | int:
    return int(v) if v == int(v) else v


# --- the operations --------------------------------------------------------------------------


def _insert(p: Doc, c: Doc, info: Info) -> Doc:
    t = _find(p, "tracks", c["trackId"])
    if t["locked"]:
        raise fail(f"The {t['name']} track is locked.")
    if any(x["id"] == c["id"] for x in p["clips"]):
        raise fail("A clip with this ID already exists.")
    if t["type"] not in ACCEPTS[_kind(c)]:
        raise fail(f"This clip cannot go on the {t['name']} track.")
    _check(p, c, info)
    return {**p, "clips": [*p["clips"], c]}


def _update(p: Doc, cid: str, value: Doc, info: Info) -> Doc:
    c = _find(p, "clips", cid)
    _guard(p, c)
    new = {**c, **value, "id": c["id"]}
    if value.get("trackId"):
        t = _find(p, "tracks", value["trackId"])
        if t["locked"]:
            raise fail("The target track is locked.")
        new["track"] = t["type"]
    if new["trackId"] != c["trackId"] and new["track"] not in ACCEPTS[_kind(c)]:
        raise fail(f"This clip cannot go on a {new['track']} track.")
    if "fadeIn" in value:  # measured from this clip's own edge again
        new["lead"] = 0
    if "fadeOut" in value:
        new["trail"] = 0
    _check(p, new, info)
    return _put(p, cid, new)


def _split(p: Doc, cid: str, frame: int, info: Info) -> Doc:
    c = _find(p, "clips", cid)
    _guard(p, c)
    at = frame - begin(p, c)
    if not 0 < at < c["duration"]:
        raise fail("The frame must be inside the clip.")
    after = _piece(p, c, at, c["duration"], info, part_id(c))
    return _put(p, cid, _piece(p, c, 0, at, info), after)


def _trim(p: Doc, x: Trim, info: Info) -> Doc:
    c = _find(p, "clips", x.clipId)
    _guard(p, c)
    if x.edge == "end":
        most = min(_end(p, c) - c["start"], c["duration"] + x.delta)
        most = min(most, _source_max(p, c, info, max(1, most)))
        return _put(p, c["id"], {**c, "duration": int(max(1, most))})
    back = c["start"]  # it may start earlier only as far as there is unused source
    if _moves(c) and c.get("assetId"):
        room = footage.before(c, _seconds(c, info), p["fps"], back)
        back = int(min(back, room))
    d = max(-back, min(c["duration"] - 1, x.delta))
    new = {
        **c, "start": c["start"] + d, "duration": c["duration"] - d,
        "keyframes": [{**k, "frame": k["frame"] - d} for k in c["keyframes"]],
    }  # fmt: skip
    new["sourceIn"] = _shifted(p, c, d, info)
    if c.get("words") is not None:
        new["words"] = [{**w, "from": w["from"] - d, "to": w["to"] - d} for w in c["words"]]
    return _put(p, c["id"], new)


def _reorder(p: Doc, sid: str, to: int) -> Doc:
    scene = _find(p, "scenes", sid)
    at, to = p["scenes"].index(scene), min(to, len(p["scenes"]) - 1)
    if at == to:
        return p
    for c in p["clips"]:
        if not c["sceneId"] and not (c["start"] == 0 and c["duration"] == total(p)):
            _guard(p, c)
    scenes = [s for s in p["scenes"] if s is not scene]
    scenes.insert(to, scene)
    return {**p, "scenes": scenes}


def _animated(c: Doc) -> bool:
    return any(c.get(k) for k in ("keyframes", "effects", "fadeIn", "fadeOut", "words"))


def _remove(p: Doc, a: int, b: int, info: Info) -> Doc:
    whole = total(p)
    a, b = max(0, min(a, b)), min(whole, max(a, b))
    if b <= a:
        raise fail("Choose a range of at least one frame.")
    if b - a >= whole:
        raise fail("That would remove the whole timeline.")
    old, scenes = starts(p), []
    for s in p["scenes"]:
        s0 = old[s["id"]]
        x, y = max(0, a - s0), min(s["duration"], b - s0)
        cut = max(0, y - x)
        if s["duration"] - cut <= 0:
            continue
        new = {**s, "duration": s["duration"] - cut}
        if s.get("camera") and cut:
            keys = [k for k in s["camera"]["keyframes"] if k["frame"] < x or k["frame"] >= y]
            keys = [{**k, "frame": k["frame"] - cut} if k["frame"] >= y else k for k in keys]
            new["camera"] = {"keyframes": keys}
        scenes.append(new)
    q = {**p, "scenes": scenes, "clips": []}
    now, left = starts(q), total(q)
    clips: list[Doc] = []
    for c in p["clips"]:
        first = begin(p, c)
        end = first + c["duration"]
        sid = c["sceneId"]
        if end <= a or (sid and old[sid] >= b):
            clips.append(c)  # before it, or in a scene that moves as a whole
            continue
        _guard(p, c)
        base = now.get(sid, 0) if sid else 0
        if first >= b:
            clips.append({**c, "start": first - (b - a) - base})
            continue
        head, tail = max(0, a - first), max(0, end - b)
        if (sid and sid not in now) or not (head or tail):
            continue
        if not _moves(c) and not _animated(c):
            clips.append({**c, "start": min(first, a) - base, "duration": head + tail})
            continue
        if head:
            clips.append({**_piece(p, c, 0, head, info), "start": first - base})
        if tail:
            n = c["duration"]
            part = _piece(p, c, n - tail, n, info, part_id(c) if head else c["id"])
            clips.append({**part, "start": a - base})
    rows = [
        c if c["sceneId"] else {**c, "duration": min(c["duration"], left - c["start"])}
        for c in clips
    ]
    return {**q, "clips": [c for c in rows if c["duration"] > 0]}


def _gap(p: Doc, at: int, n: int, host: str | None, info: Info) -> Doc:
    """Move everything from frame `at` on by n frames. `host`: the scene that grows, if one does."""
    old, clips = starts(p), []
    for c in p["clips"]:
        first, sid = begin(p, c), c["sceneId"]
        if (sid and sid != host) or first + c["duration"] <= at:
            clips.append(c)
            continue
        _guard(p, c)
        base = old[sid] if sid else 0
        if first >= at:
            clips.append({**c, "start": first + n - base})
            continue
        cut = at - first
        before = _piece(p, c, 0, cut, info)
        after = _piece(p, c, cut, c["duration"], info, part_id(c))
        after["start"] = at + n - base
        if _moves(c):
            clips += [before, after]
        elif not _animated(c):
            clips.append({**c, "duration": c["duration"] + n})
        else:  # it holds its pose through the new frames, then goes on
            held = {k: v for k, v in c.items() if k not in ("words", "lead", "trail")}
            held |= {
                "id": part_id(c), "name": f"{c['name']} (held)", "start": first + cut - base,
                "duration": n, "transform": _pose_at(c, cut), "keyframes": [], "fadeIn": 0,
                "fadeOut": 0,
            }  # fmt: skip
            clips += [before, held, after]
    return {**p, "clips": clips}


def _insert_frames(p: Doc, x: InsertFrames, info: Info) -> Doc:
    n, spec, whole = x.frames, x.spec, total(p)
    at = min(x.at, whole)
    if spec.mode == "scene":
        index = done = 0
        for s in p["scenes"]:
            if done >= at:
                break
            done += s["duration"]
            index += 1
        scene = {
            "id": new_id("scene"), "name": spec.name or "Inserted scene", "duration": n,
            "background": "#101013", "transition": {"type": "cut", "frames": 0},
        }  # fmt: skip
        q = p if done >= whole else _gap(p, done, n, None, info)
        return {**q, "scenes": [*q["scenes"][:index], scene, *q["scenes"][index:]]}
    host, first = scene_at(p, min(at, whole - 1))
    local = host["duration"] if at >= whole else at - first
    frozen: Doc | None = None
    if spec.mode == "freeze":
        for c in p["clips"]:
            s = begin(p, c)
            if c["track"] == "video" and c.get("assetId") and s < at <= s + c["duration"]:
                frozen = c
                break
        if frozen is None:
            raise fail("A freeze frame needs video footage just before that frame.")
    q = p if at >= whole else _gap(p, at, n, host["id"], info)
    q = {
        **q,
        "scenes": [
            {**s, "duration": s["duration"] + n} if s["id"] == host["id"] else s
            for s in q["scenes"]
        ],
    }
    if spec.mode == "gap":
        return q
    if spec.mode != "freeze" and spec.assetId is None:
        raise fail("Name the file to insert.")
    kind = "image" if spec.mode == "image" else "video"
    new: Doc = {
        "id": new_id("clip"), "sceneId": host["id"], "start": local, "duration": n, "sourceIn": 0,
        "sourceFps": 30, "extend": "none", "trackId": kind, "track": kind,
        "transform": {"x": 50, "y": 50, "scale": 1, "rotation": 0, "opacity": 1}, "volume": 1,
        "speed": 1, "fadeIn": 0, "fadeOut": 0, "keyframes": [], "locked": False, "hidden": False,
        "fit": "contain", "assetId": spec.assetId, "name": f"Inserted {kind}",
    }  # fmt: skip
    if frozen is not None:
        source = footage.still(frozen, at - begin(p, frozen) - 1, p["fps"], _seconds(frozen, info))
        new |= {
            "trackId": frozen["trackId"], "name": "Freeze frame", "assetId": frozen["assetId"],
            "sourceFps": frozen["sourceFps"], "sourceIn": source,
            "extend": "freeze", "transform": dict(frozen["transform"]),
        }  # fmt: skip
        new.pop("fit")
        if frozen.get("fit"):
            new["fit"] = frozen["fit"]
        return _insert(q, new, lambda _: None)
    if kind == "video":
        new["name"] = "Inserted footage"
        new["sourceIn"] = _number(spec.sourceIn or 0)
        new["sourceFps"] = _number(spec.sourceFps or p["fps"])
        return _insert(q, new, info)
    return _insert(q, new, lambda _: None)


def _length(p: Doc, sid: str, frames: Any, info: Info) -> Doc:
    scene = _find(p, "scenes", sid)
    if type(frames) is not int or not 1 <= frames <= LONGEST:
        raise fail(f"A scene must last from one frame to {LONGEST}.")
    was, first = scene["duration"], starts(p)[sid]
    end, more, whole = first + was, frames - was, total(p)
    if not more:
        return p
    if more < 0:
        return _remove(p, first + frames, end, info)
    for c in p["clips"]:
        if not c["sceneId"] and c["start"] + c["duration"] > end:
            _guard(p, c)

    changing = 0

    def longer(c: Doc) -> Doc:
        nonlocal changing
        most = c["duration"] + more
        changing += footage.changing({**c, "duration": most})
        if changing > footage.MOST:
            raise fail(TOO_FAST)
        return {**c, "duration": int(min(most, _source_max(p, c, info, most)))}

    clips = []
    for c in p["clips"]:
        if (
            c["sceneId"] == sid
            and c["start"] + c["duration"] == was
            and c["track"] not in ("voiceover", "sfx")
        ):
            _guard(p, c)
            c = longer(c)
        elif not c["sceneId"] and c["start"] == 0 and c["duration"] == whole:
            c = c if _locked(p, c) else longer(c)
        elif not c["sceneId"] and c["start"] >= end:
            c = {**c, "start": c["start"] + more}
        clips.append(c)
    scenes = [{**s, "duration": frames} if s["id"] == sid else s for s in p["scenes"]]
    return {**p, "clips": clips, "scenes": scenes}


def _one(p: Doc, x: Patch, info: Info) -> Doc:
    match x:
        case Insert():
            return _insert(p, x.clip, info)
        case Update(clipId=str(cid), sceneId=None):
            return _update(p, cid, x.value, info)
        case Update(clipId=None, sceneId=str(sid)):
            _find(p, "scenes", sid)
            if extra := x.value.keys() - {"name", "background", "transition", "duration"}:
                raise fail(f"{min(extra)} of a scene cannot be changed this way.")
            q = _length(p, sid, x.value["duration"], info) if "duration" in x.value else p
            rest = {k: v for k, v in x.value.items() if k != "duration"}
            scenes = [{**s, **rest} if s["id"] == sid else s for s in q["scenes"]]
            return {**q, "scenes": scenes}
        case Update():
            raise fail("Name a clip or a scene, not both.")
        case Delete():
            _guard(p, _find(p, "clips", x.clipId))
            return _put(p, x.clipId)
        case Replace():
            c = _find(p, "clips", x.clipId)
            _guard(p, c)
            new = {**c, "assetId": x.assetId, "sourceIn": 0, "sourceFps": p["fps"]}
            if c.get("reverse") and c["extend"] != "freeze":
                # backwards it begins as far in as it needs, or at the end of a shorter file
                need, seconds = -footage.span(new, c["duration"], p["fps"]), _seconds(new, info)
                new["sourceIn"] = _number(min(need, seconds * p["fps"]) if seconds else need)
            if c["duration"] > _source_max(p, new, info, c["duration"]):
                new["extend"] = "hold"  # shorter footage holds its last frame
            return _put(p, x.clipId, new)
        case Split():
            return _split(p, x.clipId, x.frame, info)
        case Trim():
            return _trim(p, x, info)
        case Reorder():
            return _reorder(p, x.sceneId, x.to)
        case Transform():
            pose = _find(p, "clips", x.clipId)["transform"]
            value = {k: _plain(v) for k, v in x.value.items()}
            return _update(p, x.clipId, {"transform": {**pose, **value}}, info)
        case RemoveRange():
            return _remove(p, x.from_, x.to, info)
        case InsertFrames():
            return _insert_frames(p, x, info)


def outside(old: Doc, new: Doc, scope: Scope) -> list[str]:
    """What the patches changed beyond their scope."""
    first = starts(old)

    def inside(c: Doc) -> bool:
        pairs = ((scope.clipId, "id"), (scope.sceneId, "sceneId"), (scope.trackId, "trackId"),
                 (scope.assetId, "assetId"))  # fmt: skip
        if any(want and c.get(field) != want for want, field in pairs):
            return False
        if scope.range is None:
            return True
        a = (first.get(c["sceneId"], 0) if c["sceneId"] else 0) + c["start"]
        return bool(a < scope.range[1] and a + c["duration"] > scope.range[0])

    out: list[str] = []
    after = {c["id"]: c for c in new["clips"]}
    before = {c["id"]: c for c in old["clips"]}
    mine = {(c["trackId"], c.get("assetId")) for c in before.values() if inside(c)}
    for c in before.values():
        n = after.get(c["id"])
        if (n is None or stable(n) != stable(c)) and not inside(c):
            out.append(f"changes “{c['name']}”")
    for c in after.values():
        known = c["id"] in before or (c["trackId"], c.get("assetId")) in mine
        if not known and not inside(c):
            out.append(f"adds “{c['name']}”")
    narrow = any((scope.clipId, scope.trackId, scope.assetId, scope.range))
    ids = [s["id"] for s in new["scenes"]]
    there = {s["id"]: s for s in new["scenes"]}
    for s in old["scenes"]:
        same = s["id"] in there and stable(there[s["id"]]) == stable(s)
        if not same and (narrow or scope.sceneId not in (None, s["id"])):
            out.append(f"changes scene “{s['name']}”")
    if (narrow or scope.sceneId) and set(ids) - first.keys():
        out.append("adds a scene")
    if scope.sceneId and ids != list(first):
        out.append("reorders or removes scenes")
    return list(dict.fromkeys(out))


def apply(old: Doc, rows: list[Patch], scope: Scope, info: Info) -> Doc:
    """The changed copy, or nothing. It still has to be validated (`projects.revise` does)."""
    new, until = old, time.monotonic() + SECONDS
    try:
        for x in rows:
            if time.monotonic() > until:
                raise fail("That is too much work at once. Send fewer patches.")
            new = _one(new, x, info)
            if footage.all_changing(new) > footage.MOST:  # the next patch may have to add it all up
                raise fail(TOO_FAST)
        beyond = outside(old, new, scope)
    except (
        KeyError,
        TypeError,
        ValueError,
        OverflowError,
    ) as exc:  # a schema 3 or 4 import, or a clip without its fields
        log.info("studio_patch_unreadable", error=type(exc).__name__, exc_info=True)
        raise fail(f"A field is missing or has the wrong type: {exc}.") from None
    # A layer whose parent is gone stays where its own transform puts it.
    ids = {c["id"] for c in new["clips"]}
    new = {
        **new,
        "clips": [
            {k: v for k, v in c.items() if k != "parentId"}
            if c.get("parentId") and c["parentId"] not in ids
            else c
            for c in new["clips"]
        ],
    }
    compose.check_locks(old, new)
    if beyond:
        raise StudioError(422, "patch_out_of_scope", f"The patch {', '.join(beyond[:3])}.")
    return new
