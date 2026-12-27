"""Which parts of a native timeline Studio itself can draw, and what it would have to assume.

Pure rules over the document (docs/54-studio.md). A feature that is not listed here is refused by
name: nothing is left out or approximated without saying so. The editor's source is not part of
this repository, so where the document does not say what a value means, the meaning used here is an
assumption with a name; the frontend confirms or corrects it with pictures of its own.
"""

from __future__ import annotations

import re
from itertools import pairwise
from typing import Any

VERSION = "studio-compositor-1"  # change it when the same timeline would look or sound different
PICTURES = frozenset({"video", "image", "logo", "overlay"})
WORDS = frozenset({"text", "subtitle"})
DRAWN = PICTURES | WORDS | {"shape"}
SOUNDS = frozenset({"voiceover", "music", "sfx", "video"})
EASINGS = frozenset({"linear", "hold", "bezier", "in", "out", "inout"})
MOVES = frozenset({"x", "y", "scale", "scaleX", "scaleY", "rotation", "opacity"})
TRANSITIONS = frozenset({"cut", "fade", "crossfade", "dissolve", "slide", "push", "wipe"})
WHOLE_PICTURE = frozenset({"cut", "fade", "crossfade", "dissolve"})
BLENDS = frozenset(
    {"normal", "multiply", "screen", "overlay", "soft-light", "lighten", "darken", "difference"}
)
_HEX = re.compile(r"#([0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})")
_RGB = re.compile(r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*(?:,\s*([0-9.]+)\s*)?\)")

ASSUMED = {
    "layout": "x and y place the layer's centre in percent of the picture; media fits the whole "
    "picture at scale 1; rotation is clockwise around the centre",
    "layers": "later tracks lie above earlier ones; in one track later clips lie above earlier",
    "fit": "media without `fit` is shown whole (contain)",
    "text": "font size is percent of the picture's width; lines are 1.2 sizes apart and break only "
    "at line breaks",
    "shape": "w and h are percent of the picture's width and height",
    "mask": "circle is the largest circle around the centre of the shown media",
    "easing": "in, out and inout are cubic; a keyframe's easing leads to the next keyframe",
    "fades": "fadeIn and fadeOut are linear, for picture and sound",
    "transition": "it plays in the first frames of the later scene, over the earlier scene's last "
    "frame; fade comes out of its colour, or black",
    "loop": "a loop starts again at sourceIn",
    "speed": "a changed speed keeps the pitch",
}


def colour(v: Any) -> tuple[float, float, float, float] | None:
    """(r, g, b, alpha), each 0 to 1. None = not a plain colour."""
    s = str(v or "").strip()
    if s in ("", "transparent", "none"):
        return 0.0, 0.0, 0.0, 0.0
    if _HEX.fullmatch(s):
        h = s[1:]
        if len(h) < 6:
            h = "".join(c * 2 for c in h)
        r, g, b, a = (int(h.ljust(8, "f")[i : i + 2], 16) / 255 for i in (0, 2, 4, 6))
        return r, g, b, a
    if m := _RGB.fullmatch(s):
        r, g, b = (min(int(x), 255) / 255 for x in m.groups()[:3])
        return r, g, b, min(float(m[4] or 1), 1.0)
    return None


def _neutral(row: dict[str, Any] | None, *levels: float) -> bool:
    """No change, whichever of `levels` means "as it is"."""
    return not row or any(
        all(v == (0 if k == "blur" else n) for k, v in row.items()) for n in levels
    )


def _easings(rows: list[dict[str, Any]], no: set[str], yes: set[str]) -> None:
    for k in rows:
        e = k.get("easing") or "linear"
        if e not in EASINGS or (e == "bezier" and len(k.get("bezier") or ()) != 4):
            no.add(f"easing:{e}")
        elif e != "linear":
            yes.add("easing")


def _clip(c: dict[str, Any], no: set[str], yes: set[str]) -> None:
    kind = c["track"]
    if kind not in DRAWN:
        no.add(f"track:{kind}")
        return
    yes |= {"layout", "layers"}
    for field in ("particles", "scene3d", "motionPath", "parentId", "words"):
        if c.get(field):
            no.add(field)
    if any(e.get("on", True) for e in c.get("effects") or []) or c.get("effect", "none") != "none":
        no.add("effects")
    if not _neutral(c.get("adjust"), 0, 1, 100):
        no.add("adjust")
    if c.get("blend", "normal") not in BLENDS:
        no.add(f"blend:{c['blend']}")
    if c.get("lead") or c.get("trail"):
        no.add("lead_trail")
    t = c.get("transform") or {}
    if any(t.get(a) not in (None, 50) for a in ("anchorX", "anchorY")):
        no.add("anchor")
    moves = [k for k in c.get("keyframes") or [] if k["prop"] != "volume"]
    no |= {f"keyframes:{k['prop'].partition(':')[0]}" for k in moves if k["prop"] not in MOVES}
    _easings(moves, no, yes)
    if c.get("fadeIn") or c.get("fadeOut"):
        yes.add("fades")
    if kind in PICTURES:
        _media(c, no, yes)
    elif kind in WORDS:
        yes.add("text")
        if colour((c.get("style") or {}).get("color")) is None:
            no.add("text:colour")
    else:
        yes.add("shape")
        s = c.get("shape") or {}
        if s.get("kind") not in ("rect", "circle"):
            no.add(f"shape:{s.get('kind')}")
        if s.get("strokeWidth") or s.get("label") or s.get("draw"):
            no.add("shape:outline")
        if colour(s.get("fill")) is None:
            no.add("shape:colour")
    if kind not in PICTURES and (c.get("crop") or c.get("mask", "none") != "none"):
        no.add("crop")


def _media(c: dict[str, Any], no: set[str], yes: set[str]) -> None:
    if not c.get("assetId"):
        no.add("missing_media")
    if c.get("fit") is None:
        yes.add("fit")
    if c.get("mask", "none") == "circle":
        yes.add("mask")
    elif c.get("mask", "none") != "none":
        no.add(f"mask:{c['mask']}")
    _playing(c, no, yes)


def _playing(c: dict[str, Any], no: set[str], yes: set[str]) -> None:
    mode = (c.get("playback") or {}).get("mode", "once")
    if mode not in ("once", "loop"):
        no.add(f"playback:{mode}")
    if c.get("extend", "none") == "freeze":
        no.add("extend:freeze")
    if "loop" in (mode, c.get("extend")):
        yes.add("loop")


def picture(timeline: dict[str, Any], scene_id: str) -> tuple[list[str], list[str]]:
    """(what cannot be drawn, what is assumed) for one scene part."""
    no: set[str] = set()
    yes: set[str] = set()
    scenes = timeline["scenes"]
    i = next(n for n, s in enumerate(scenes) if s["id"] == scene_id)
    tracks = {t["id"]: t for t in timeline["tracks"]}
    if any(t.get("solo") for t in tracks.values() if t["type"] in DRAWN):
        no.add("solo")
    move = scenes[i].get("transition") or {"type": "cut"}
    kind = move["type"] if move.get("frames") else "cut"
    shown = [scene_id]
    if kind != "cut":
        yes.add("transition")
        if kind not in TRANSITIONS:
            no.add(f"transition:{kind}")
        if i > 0:
            shown.append(scenes[i - 1]["id"])
    for s in scenes:
        if s["id"] in shown:
            if (s.get("camera") or {}).get("keyframes"):
                no.add("camera")
            if colour(s.get("background")) is None:
                no.add("background")
    for c in timeline["clips"]:
        if c.get("hidden") or tracks[c["trackId"]].get("hidden"):
            continue
        everywhere = c.get("sceneId") is None
        if c["track"] in ("voiceover", "music", "sfx") or not (
            everywhere or c.get("sceneId") in shown
        ):
            continue
        _clip(c, no, yes)
        if everywhere and kind not in WHOLE_PICTURE:
            no.add(f"transition:{kind}_under_overlay")
    return sorted(no), sorted(yes)


def sound(timeline: dict[str, Any], heard: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    no: set[str] = set()
    yes: set[str] = set()
    for c in heard:
        if c["track"] not in SOUNDS:
            no.add(f"sound:{c['track']}")
        fx = c.get("audioFx") or {}
        if any(fx.get(k) for k in ("low", "mid", "high", "compress", "limit")):
            no.add("audioFx")
        if not c.get("assetId"):
            no.add("missing_media")
        _easings([k for k in c.get("keyframes") or [] if k["prop"] == "volume"], no, yes)
        _playing(c, no, yes)
        if c.get("fadeIn") or c.get("fadeOut"):
            yes.add("fades")
        if c.get("speed", 1) != 1:
            yes.add("speed")
    return sorted(no), sorted(yes)


# --- values over time ------------------------------------------------------------------------


def _bezier(x1: float, y1: float, x2: float, y2: float, x: float) -> float:
    """CSS cubic-bezier: y where the curve's x is `x`."""
    lo, hi = 0.0, 1.0
    for _ in range(40):
        t = (lo + hi) / 2
        at = 3 * (1 - t) ** 2 * t * x1 + 3 * (1 - t) * t * t * x2 + t**3
        lo, hi = (t, hi) if at < x else (lo, t)
    return float(3 * (1 - t) ** 2 * t * y1 + 3 * (1 - t) * t * t * y2 + t**3)


def ease(k: dict[str, Any], x: float) -> float:
    match k.get("easing") or "linear":
        case "hold":
            return 0.0
        case "in":
            return x**3
        case "out":
            return 1 - (1 - x) ** 3
        case "inout":
            return 4 * x**3 if x < 0.5 else 1 - (2 - 2 * x) ** 3 / 2
        case "bezier":
            x1, y1, x2, y2 = k["bezier"]
            return _bezier(x1, y1, x2, y2, x)
    return x


def value(rows: list[dict[str, Any]], prop: str, frame: float, base: float) -> float:
    """The property at a frame of the clip: its keyframes, or `base` without any."""
    keys = sorted((k for k in rows if k["prop"] == prop), key=lambda k: k["frame"])
    if not keys:
        return base
    if frame <= keys[0]["frame"]:
        return float(keys[0]["value"])
    for a, b in pairwise(keys):
        if frame < b["frame"]:
            x = (frame - a["frame"]) / (b["frame"] - a["frame"])
            return float(a["value"] + (b["value"] - a["value"]) * ease(a, x))
    return float(keys[-1]["value"])


def fade(c: dict[str, Any], frame: float) -> float:
    up, down = c.get("fadeIn") or 0, c.get("fadeOut") or 0
    level = 1.0
    if up:
        level = min(level, frame / up)
    if down:
        level = min(level, (c["duration"] - frame) / down)
    return max(level, 0.0)
