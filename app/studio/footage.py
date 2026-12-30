"""Where in its file a clip is at one of its frames: constant speed, speed keyframes and backwards.

The same sums as the editor's `src/lib/frames.ts` (docs/58-studio-phase2.md). A speed counts in the
middle of each frame, so both sides add up the same numbers and choose the same picture. Any change
here is a change there.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from itertools import pairwise
from typing import Any

from app.studio.drawable import ease
from app.studio.errors import StudioError

Clip = Mapping[str, Any]
SLOWEST, FASTEST = 0.25, 4.0
MOST = 200_000  # frames of changing speed that one sum, and one document, may have; each costs time


def _keys(c: Clip) -> list[dict[str, Any]]:
    """The speed keys in order; of several on one frame the last counts, and words do not."""
    at = {
        k["frame"]: k for k in c.get("keyframes") or []
        if k["prop"] == "speed" and isinstance(k["value"], (int, float))
    }  # fmt: skip
    return [at[f] for f in sorted(at)]


def ramped(c: Clip) -> bool:
    return bool(_keys(c))


def all_changing(data: Mapping[str, Any]) -> int:
    """The same for a whole document. A composition counts once for each of its uses."""
    inside = {x["id"]: sum(changing(c) for c in x["clips"]) for x in data.get("compositions") or []}
    return sum(changing(c) + inside.get(c.get("comp"), 0) for c in data["clips"])


def _clamp(v: float) -> float:
    return max(SLOWEST, min(FASTEST, v))


def _runs(
    keys: list[dict[str, Any]], a: int, b: int
) -> list[tuple[int, int, dict[str, Any] | None, float, float, int]]:
    """The frames [a, b) in stretches: from, to, key that eases, its value, its change, its length.
    Without a key the speed is constant."""
    first, last = keys[0], keys[-1]
    ends: list[tuple[float, float, dict[str, Any] | None, float, float, int]] = [
        (-math.inf, first["frame"], None, first["value"], 0, 1)
    ]
    for k, n in pairwise(keys):
        length = n["frame"] - k["frame"]
        ends.append((k["frame"], n["frame"], k, k["value"], n["value"] - k["value"], length))
    ends.append((last["frame"], math.inf, None, last["value"], 0, 1))
    out = [
        (int(max(a, x)), int(min(b, y)), k, v, by, n)
        for x, y, k, v, by, n in ends
        if max(a, x) < min(b, y)
    ]
    if sum(y - x for x, y, k, _, by, _ in out if k is not None and by) > MOST:
        raise StudioError(422, "ramp_too_long", "The speed changes over too long a time.")
    return out


def changing(c: Clip) -> int:
    """How many frames of a clip run at a changing speed: what working out its places costs."""
    keys = _keys(c)
    pairs = [(k["frame"], n["frame"]) for k, n in pairwise(keys) if k["value"] != n["value"]]
    return sum(max(0, min(c["duration"], b) - max(0, a)) for a, b in pairs)


def played(c: Clip, frames: int) -> float:
    """Project frames of footage at normal speed that are used up between the start of the clip and
    this frame of it; negative before the start."""
    keys = _keys(c)
    if not keys:
        return float(frames * c["speed"])
    a, b = min(0, frames), max(0, frames)
    out = 0.0
    for x, y, k, v, by, n in _runs(keys, a, b):
        if k is None or not by:
            out += (y - x) * _clamp(v)
        else:
            out += math.fsum(
                _clamp(v + by * ease(k, (f - k["frame"] + 0.5) / n)) for f in range(x, y)
            )
    return out if frames >= 0 else -out


def within(c: Clip, room: float, step: int = 1, most: float = math.inf) -> int:
    """The most whole frames whose footage fits in `room`, after the start of the clip or, with
    -1, before it. A ramp is not looked at beyond `most` frames, which is then the answer."""
    if not (keys := _keys(c)):
        return max(0, math.floor(room / c["speed"] + 1e-6))
    far, room = int(min(math.ceil(max(0.0, room) / SLOWEST) + 1, max(0, most))), room + 1e-6
    if room < 0:
        return 0
    runs = _runs(keys, 0, far) if step > 0 else _runs(keys, -far, 0)[::-1]
    count, used = 0, 0.0
    for x, y, k, v, by, n in runs:
        if k is None or not by:
            fits = min(y - x, math.floor((room - used) / _clamp(v)))
            count, used = count + fits, used + fits * _clamp(v)
            if fits < y - x:
                return count
            continue
        for f in range(x, y) if step > 0 else range(y - 1, x - 1, -1):
            used += _clamp(v + by * ease(k, (f - k["frame"] + 0.5) / n))
            if used > room:
                return count
            count += 1
    return count


def span(c: Clip, frames: int, fps: float) -> float:
    """How far the source position moves over this many frames, in source frames; backwards footage
    moves down."""
    return played(c, frames) * float(c["sourceFps"]) / fps * (-1 if c.get("reverse") else 1)


def left(c: Clip, seconds: float, fps: float, most: float = math.inf) -> int:
    """How many project frames of its file a clip has from its source position on. The length is
    stored in whole milliseconds; the last frame may have been rounded away."""
    at = c["sourceIn"] / c["sourceFps"]
    if c.get("reverse"):  # what lies before the position, which may be the very end of the file
        return 0 if at > seconds + 0.002 else within(c, at * fps, most=most)
    return within(c, (seconds + 0.0005 - at) * fps, most=most)


def before(c: Clip, seconds: float | None, fps: float, most: float = math.inf) -> float:
    """How many frames earlier a clip can start before its footage runs out."""
    at = c["sourceIn"] / c["sourceFps"]
    if not c.get("reverse"):
        return within(c, at * fps, -1, most)
    return within(c, max(0.0, seconds - at + 0.0005) * fps, -1, most) if seconds else math.inf


def settled(c: Clip, at: float, seconds: float | None) -> float:
    """Where a part of a backwards clip begins. Before the beginning of the file a loop goes on from
    its end, in (0, end]; anything else stays at the beginning."""
    if not c.get("reverse") or round(at, 6) > 0:
        return at
    if c["extend"] != "loop" or not seconds:
        return 0
    end = seconds * c["sourceFps"]
    return float(at % end or end)


def still(c: Clip, frame: int, fps: float, seconds: float | None) -> int:
    """The source frame that a clip shows at one of its frames, to hold it."""
    at, rate = c["sourceIn"] / c["sourceFps"], c["sourceFps"]
    if c["extend"] == "freeze" and (c.get("reverse") or ramped(c)):
        return max(0, math.floor(c["sourceIn"] + 1e-3))
    if not (c.get("reverse") or ramped(c)):
        return max(0, math.floor(c["sourceIn"] + span(c, frame + 1, fps) - 1 + 0.5))
    loop = c["extend"] == "loop"
    if c.get("reverse"):
        t = at - played(c, frame + 1) / fps + 0.001
        if t < 0:
            t = t % seconds if loop and seconds else 0
    else:
        t = at + played(c, frame) / fps
    if seconds and t >= seconds:
        t = t % seconds if loop else max(0, seconds - 1 / rate)
    return max(0, math.floor(t * rate + 1e-3))
