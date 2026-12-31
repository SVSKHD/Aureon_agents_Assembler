"""What Studio's own compositor can draw and mix, and the values over time it draws with.

Pure rules over the document, taken from the Phase 2 editor's source and measured against its
frames (docs/58-studio-phase2.md). A feature that is not listed here is refused by name: nothing is
left out or approximated without saying so. The editor's own compositor (engine.py) draws the rest.
"""

from __future__ import annotations

import math
import re
from typing import Any

VERSION = "studio-compositor-2"  # change it when the same timeline would look or sound different
# From bottom to top: the kind of a track decides first, its place in the list second.
VISUAL = (
    "video", "image", "animation", "model3d", "shape", "overlay", "adjustment", "mask", "text",
    "subtitle", "logo",
)  # fmt: skip
SOUNDS = frozenset({"voiceover", "music", "sfx", "video"})
EASINGS = frozenset(
    {"linear", "hold", "bezier", "in", "out", "inout", "spring", "bounce", "elastic", "back"}
)
MOVES = frozenset({"x", "y", "scale", "scaleX", "scaleY", "rotation", "opacity"})
TRANSITIONS = frozenset(
    {"cut", "fade", "crossfade", "dissolve", "slide", "push", "wipe", "directional"}
)
BLENDS = frozenset(
    {"normal", "multiply", "screen", "overlay", "soft-light", "lighten", "darken", "difference"}
)
_HEX = re.compile(r"#[0-9a-fA-F]{3,8}")


def colour(v: Any) -> tuple[float, float, float, float]:
    """(r, g, b, alpha), each 0 to 1. Transparent when it is not a hex colour."""
    h = str(v or "")[1:]
    if not _HEX.fullmatch(str(v or "")) or len(h) in (5, 7):
        return 0.0, 0.0, 0.0, 0.0
    if len(h) < 6:
        h = "".join(c * 2 for c in h)
    r, g, b, a = (int(h.ljust(8, "f")[i : i + 2], 16) / 255 for i in (0, 2, 4, 6))
    return r, g, b, a


def background(v: Any) -> tuple[str, list[tuple[float, float, float, float]]]:
    """("plain" | "linear" | "radial", colours) of a scene, as the editor reads it."""
    s = str(v or "")
    stops = [colour(x) for x in _HEX.findall(s)]
    for kind in ("linear", "radial"):
        if s.startswith(f"{kind}-gradient") and len(stops) > 1:
            return kind, stops
    return "plain", stops[:1] or [(0.0, 0.0, 0.0, 1.0)]


def _clip(c: dict[str, Any], no: set[str]) -> None:
    if c.get("reverse") and c.get("extend") != "freeze":
        no.add("reverse")
    for field in ("particles", "scene3d", "motionPath", "parentId"):
        if c.get(field):
            no.add(field)
    if any(e.get("on", True) for e in c.get("effects") or []) or c.get("effect", "none") != "none":
        no.add("effects")
    neutral = {"brightness": 1, "contrast": 1, "saturation": 1, "blur": 0}
    if any(v != neutral.get(k) for k, v in (c.get("adjust") or {}).items()):
        no.add("adjust")
    if c.get("blend", "normal") not in BLENDS:
        no.add(f"blend:{c['blend']}")
    t = c.get("transform") or {}
    if any(t.get(a) not in (None, 50) for a in ("anchorX", "anchorY")):
        no.add("anchor")
    for k in c.get("keyframes") or []:
        if k["prop"] not in MOVES and k["prop"] != "volume":
            no.add(f"keyframes:{k['prop'].partition(':')[0]}")
        elif not _known(k):
            no.add(f"easing:{k.get('easing')}")
    if c.get("shape"):
        s = c["shape"]
        if s.get("kind") not in ("rect", "circle"):
            no.add(f"shape:{s.get('kind')}")
        elif s.get("strokeWidth"):
            no.add("shape:outline")
    elif c.get("text") is not None and c["track"] != "video" and c.get("style"):
        if c["text"].strip():
            no.add("text")
    elif not c.get("assetId"):
        no.add("missing_media")
    elif c.get("mask", "none") not in ("none", "circle"):
        no.add(f"mask:{c['mask']}")


def _known(k: dict[str, Any]) -> bool:
    e = k.get("easing") or "linear"
    return e in EASINGS and (e != "bezier" or len(k.get("bezier") or [0] * 4) == 4)


def drawn(timeline: dict[str, Any], scene_id: str, *, everywhere: bool) -> list[dict[str, Any]]:
    """The visible clips of a scene, from bottom to top."""
    order = {t["id"]: n for n, t in enumerate(timeline["tracks"])}
    hidden = {t["id"] for t in timeline["tracks"] if t.get("hidden")}
    rows = [
        c for c in timeline["clips"]
        if c["track"] in VISUAL and not c.get("hidden") and c["trackId"] not in hidden
        and (c.get("sceneId") == scene_id or (everywhere and c.get("sceneId") is None))
    ]  # fmt: skip
    return sorted(rows, key=lambda c: (VISUAL.index(c["track"]), order[c["trackId"]]))


def shown(timeline: dict[str, Any], scene_id: str) -> list[dict[str, Any]]:
    """Every clip one scene part shows: its own, those over all scenes, and during a transition
    those of the scene before it."""
    scenes = timeline["scenes"]
    i = next(n for n, s in enumerate(scenes) if s["id"] == scene_id)
    rows = drawn(timeline, scene_id, everywhere=True)
    move = scenes[i].get("transition") or {}
    if i > 0 and move.get("type", "cut") != "cut" and move.get("frames"):
        rows += drawn(timeline, scenes[i - 1]["id"], everywhere=False)
    return rows


def picture(timeline: dict[str, Any], scene_id: str) -> list[str]:
    """What of one scene part this compositor cannot draw. `timeline`: with its compositions
    expanded."""
    no: set[str] = set()
    scenes = timeline["scenes"]
    i = next(n for n, s in enumerate(scenes) if s["id"] == scene_id)
    move = scenes[i].get("transition") or {}
    kind = move.get("type", "cut") if move.get("frames") else "cut"
    if kind not in TRANSITIONS:
        no.add(f"transition:{kind}")
    for s in scenes[max(0, i - (kind != "cut")) : i + 1]:
        if (s.get("camera") or {}).get("keyframes"):
            no.add("camera")
    for c in shown(timeline, scene_id):
        if c["track"] in ("adjustment", "mask"):
            no.add(f"track:{c['track']}")
        elif not c.get("comp"):  # an instance itself shows nothing, only its layers do
            _clip(c, no)
    return sorted(no)


def sound(heard: list[dict[str, Any]], tracks: list[dict[str, Any]]) -> list[str]:
    no: set[str] = set()
    aside = {t["id"] for t in tracks if t.get("pan")}
    for c in heard:
        if c["trackId"] in aside:
            no.add("pan")
        if c.get("reverse"):
            no.add("reverse")
        if any(k["prop"] == "speed" for k in c.get("keyframes") or []):
            no.add("keyframes:speed")
        if c.get("keepPitch") and c.get("speed", 1) != 1:
            no.add("keepPitch")
        fx = c.get("audioFx") or {}
        if any(fx.get(k) for k in ("low", "mid", "high", "compress", "limit")):
            no.add("audioFx")
        if not all(_known(k) for k in c.get("keyframes") or [] if k["prop"] == "volume"):
            no.add("easing")
    return sorted(no)


# --- values over time ------------------------------------------------------------------------


def _bezier(x1: float, y1: float, x2: float, y2: float, x: float) -> float:
    """CSS cubic-bezier: y where the curve's x is `x`."""
    lo, hi = 0.0, 1.0
    for _ in range(30):
        t = (lo + hi) / 2
        at = 3 * (1 - t) ** 2 * t * x1 + 3 * (1 - t) * t * t * x2 + t**3
        lo, hi = (t, hi) if at < x else (lo, t)
    t = (lo + hi) / 2
    return float(3 * (1 - t) ** 2 * t * y1 + 3 * (1 - t) * t * t * y2 + t**3)


def _bounce(x: float) -> float:
    n, d = 7.5625, 2.75
    for until, back, base in ((1, 0, 0), (2, 1.5, 0.75), (2.5, 2.25, 0.9375)):
        if x < until / d:
            return n * (x - back / d) ** 2 + base
    return n * (x - 2.625 / d) ** 2 + 0.984375


def ease(k: dict[str, Any], x: float) -> float:
    """x runs from 0 to just under 1: at 1 the next keyframe counts."""
    match k.get("easing") or "linear":
        case "hold":
            return 0.0
        case "in":
            return x * x
        case "out":
            return 1 - (1 - x) ** 2
        case "inout":
            return 2 * x * x if x < 0.5 else 1 - (2 - 2 * x) ** 2 / 2
        case "spring":
            return 1 - math.exp(-6 * x) * math.cos(11 * x)
        case "bounce":
            return _bounce(x)
        case "elastic":
            wave = math.sin((x * 10 - 0.75) * (2 * math.pi / 3))
            return float(2 ** (-10 * x)) * wave + 1 if x > 0 else 0.0
        case "back":
            return 1 + 2.70158 * (x - 1) ** 3 + 1.70158 * (x - 1) ** 2 if x > 0 else 0.0
        case "bezier":
            x1, y1, x2, y2 = k.get("bezier") or (0.25, 0.1, 0.25, 1)
            return _bezier(x1, y1, x2, y2, x) if x > 0 else 0.0
    return x


def value(rows: list[dict[str, Any]], prop: str, frame: float, base: float) -> float:
    """The property at a frame of the clip: its keyframes, or `base` without any."""
    keys = sorted((k for k in rows if k["prop"] == prop), key=lambda k: k["frame"])
    before = [k for k in keys if k["frame"] <= frame]
    after = [k for k in keys if k["frame"] >= frame]
    if not before or not after or before[-1]["frame"] == frame:
        return float((before or after)[-1 if before else 0]["value"]) if keys else base
    a, b = before[-1], after[0]
    x = (frame - a["frame"]) / (b["frame"] - a["frame"])
    return float(a["value"] + (b["value"] - a["value"]) * ease(a, x))


def moving(c: dict[str, Any], frame: float) -> float:
    """The frame at which the keyframes are read. `playback` repeats the animation, not the film."""
    at = frame  # counted from the start of a part, as its keys are
    mode = (c.get("playback") or {}).get("mode", "once")
    frames = [k["frame"] for k in c.get("keyframes") or [] if k["prop"] != "speed"]
    if mode != "once" and frames and (span := max(frames) - min(frames)) > 0:
        a = min(frames)
        if mode == "reverse":
            at = a + max(frames) - at
        elif at >= a:
            m = (at - a) % (span if mode == "loop" else 2 * span)
            at = a + (m if m <= span else 2 * span - m)
    return at


def fade(c: dict[str, Any], frame: float) -> float:
    up, down = c.get("fadeIn") or 0, c.get("fadeOut") or 0
    level = 1.0
    if up:
        level = min(level, (frame + (c.get("lead") or 0) + 1) / up)
    if down:
        level = min(level, (c["duration"] - frame + (c.get("trail") or 0)) / down)
    return max(level, 0.0)


def source_time(c: dict[str, Any], local: float, fps: float, seconds: float | None) -> float:
    """The second of its file that a clip shows at one of its frames."""
    t = float(c.get("sourceIn") or 0) / float(c.get("sourceFps") or fps)
    if c.get("extend") == "freeze":
        return t
    t += local / fps * float(c.get("speed", 1))
    if seconds and t >= seconds:
        if c.get("extend") == "loop":
            return t % seconds
        return max(0.0, seconds - 1 / float(c.get("sourceFps") or fps))
    return t
