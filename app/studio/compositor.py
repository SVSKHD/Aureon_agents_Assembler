"""Draws the scenes and mixes the sound of a native timeline (what app/studio/drawable.py allows).

The simple half of the editor's compositor, for a server without a browser (engine.py has all of
it). Every frame is computed from the document alone: the same scene always gives the same pixels
before encoding, and a scene can be drawn without the others. FFmpeg decodes, scales and encodes;
numpy puts the layers together in the picture's own (sRGB) values, as a browser does. Timelines
come with their compositions expanded. Everything here blocks: call it in a thread. `stop` is
looked at between frames.
"""

from __future__ import annotations

import contextlib
import math
import os
import re
import signal
import subprocess
import tempfile
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from app.music.media import INPUT_GUARD, file_arg
from app.studio.browser import Stopped
from app.studio.drawable import background, colour, drawn, fade, moving, source_time, value
from app.studio.errors import StudioError
from app.studio.media import _QUIET, _x264

F32 = NDArray[np.floating[Any]]  # always float32
RATE = 48_000
MAX_LAYER = 4096  # pixels a side, for one decoded picture
KEPT = 96_000_000  # bytes of pictures kept of a video that runs backwards
CORNER = 1.5  # a rectangle's, in percent of the picture's width


@dataclass(frozen=True, slots=True)
class Source:
    path: Path
    media: dict[str, Any]  # its probed facts


@dataclass
class Studio:
    """What drawing needs besides the timeline."""

    ffmpeg: str
    sources: dict[str, Source]
    work: Path
    stop: Callable[[], bool] = lambda: False
    threads: int = 2
    _still: dict[Any, F32] = field(default_factory=dict)


def _start(argv: list[str], **kw: Any) -> subprocess.Popen[bytes]:
    env = {"PATH": os.defpath, "HOME": "/nonexistent", "LC_ALL": "C.UTF-8"}
    kw.setdefault("stderr", subprocess.PIPE)
    return subprocess.Popen(  # noqa: S603
        argv, start_new_session=True, env=env, preexec_fn=lambda: os.nice(10) and None, **kw
    )


def _kill(p: subprocess.Popen[bytes]) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(p.pid, signal.SIGKILL)
    for pipe in (p.stdin, p.stdout, p.stderr):
        if pipe:
            with contextlib.suppress(OSError):
                pipe.close()
    p.wait()


def _run(argv: list[str], **kw: Any) -> bytes:
    p = _start(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, **kw)
    try:
        out, err = p.communicate(timeout=1800)
    except subprocess.TimeoutExpired:
        raise StudioError(503, "render_failed", "FFmpeg took too long.") from None
    finally:
        _kill(p)
    if p.returncode:
        raise _failed(err or b"")
    return out


def _failed(err: bytes) -> StudioError:
    return StudioError(422, "render_failed", f"FFmpeg: {err.decode('utf-8', 'replace')[-300:]}")


# --- pictures --------------------------------------------------------------------------------


def _even(v: float) -> int:
    return max(1, round(v))


def _frame(c: dict[str, Any], src: Source, w: int, h: int) -> tuple[float, float]:
    """The box that shows the media: the picture, or a smaller one for a picture-in-picture."""
    if src.media["kind"] == "video" or c.get("fit") == "cover":
        return w, h
    return (w * 0.96, h * 0.54) if c["track"] == "video" else (w * 0.5, h * 0.36)


def _box(c: dict[str, Any], src: Source, w: int, h: int) -> tuple[float, float]:
    """The size of the whole media at scale 1."""
    mw, mh = src.media["width"], src.media["height"]
    fw, fh = _frame(c, src, w, h)
    cover = (c.get("fit") or ("cover" if src.media["kind"] == "video" else "contain")) == "cover"
    k = (max if cover else min)(fw / mw, fh / mh)
    return mw * k, mh * k


def _largest(c: dict[str, Any]) -> float:
    """The largest scale the clip reaches at a keyframe (an overshoot is only a little softer)."""
    t = c.get("transform") or {}
    out = 1.0
    for a, b in (("scale", None), ("scaleX", "scaleY")):
        best = 0.0
        for prop in (a, b) if b else (a,):
            keys = [float(k["value"]) for k in c.get("keyframes") or [] if k["prop"] == prop]
            best = max(best, *(abs(v) for v in keys or [float(t.get(prop, 1))]))
        out *= best
    return out


def _decode_size(c: dict[str, Any], src: Source, w: int, h: int) -> tuple[int, int]:
    """Pixels to decode at: as large as the clip gets, never beyond the source's own size."""
    bw, bh = _box(c, src, w, h)
    k = min(max(_largest(c), 0.05), max(1.0, src.media["width"] / bw), MAX_LAYER / max(bw, bh))
    return _even(bw * k), _even(bh * k)


def number(src: Source, seconds: float) -> int:
    """The frame of a video that is shown at this second."""
    n = int(max(seconds, 0) * float(Fraction(src.media["fps"])) + 1e-4)
    return int(min(n, (src.media.get("frames") or math.inf) - 1))


def _shape_media(c: dict[str, Any], px: F32, frame: tuple[float, float], k: float) -> F32:
    """Cut away what lies outside the box, its crop or its mask. `k`: pixels here per pixel of the
    picture."""
    ph, pw = px.shape[:2]
    x = (np.arange(pw, dtype=np.float32) + 0.5 - pw / 2) / k  # from the box's centre
    y = (np.arange(ph, dtype=np.float32) + 0.5 - ph / 2) / k
    fw, fh = frame
    if c.get("mask") == "circle":
        keep = np.clip((min(fw, fh) / 2 - np.hypot(x, y[:, None])) * k + 0.5, 0, 1)
    else:
        crop = {"l": 0, "t": 0, "r": 0, "b": 0} | (c.get("crop") or {})
        left, right = (crop["l"] / 100 - 0.5) * fw, (0.5 - crop["r"] / 100) * fw
        top, bottom = (crop["t"] / 100 - 0.5) * fh, (0.5 - crop["b"] / 100) * fh
        if left <= x[0] and right >= x[-1] and top <= y[0] and bottom >= y[-1]:
            return px
        across = np.clip(np.minimum(x - left, right - x) * k + 0.5, 0, 1)
        down = np.clip(np.minimum(y - top, bottom - y) * k + 0.5, 0, 1)
        keep = across * down[:, None]
    out: F32 = px * keep[..., None].astype(np.float32)
    return out


def matrix(tag: Any = None) -> str:
    """The colour matrix of a video. Without a tag it is BT.709, as in the editor."""
    return "bt601" if tag in ("smpte170m", "bt470bg", "bt601") else "bt709"


def _premultiplied(raw: bytes, w: int, h: int) -> F32:
    px = np.frombuffer(raw, np.uint8).reshape(h, w, 4).astype(np.float32) / 255
    px[..., :3] *= px[..., 3:]
    return px


class Frames:
    """A video's frames by number, read forwards; a smaller number starts it again. For footage that
    runs backwards it then starts a little earlier and keeps what it reads, so that not every frame
    needs its own start."""

    def __init__(self, st: Studio, src: Source, rate: float, size: tuple[int, int]) -> None:
        self.st, self.src, self.rate, self.size = st, src, rate, size
        self.p: subprocess.Popen[bytes] | None = None
        self.at = -1
        self.last: bytes | None = None
        self.ended = False
        self.asked = -1  # the number asked for last
        self.used = 0  # when, as its owner counts
        self.kept: dict[int, bytes] = {}
        self.share(1)

    def share(self, readers: int) -> None:
        """How many readers keep pictures: each may keep its part of KEPT."""
        self.most = max(2, KEPT // (readers * self.size[0] * self.size[1] * 4))

    def _open(self, n: int) -> None:
        self.close()
        w, h = self.size
        colours = matrix(self.src.media.get("colorSpace"))
        seek = ["-ss", f"{(n - 0.5) / self.rate:.6f}"] if n else []
        self.p = _start(
            [
                self.st.ffmpeg, *_QUIET, "-threads", str(self.st.threads), *seek, *INPUT_GUARD,
                "-i", file_arg(self.src.path), "-map", "0:v:0", "-an", "-filter_threads", "1",
                "-vf",
                # The browser's own steps, measured: chroma first, then the colours.
                f"setpts=PTS-STARTPTS,fps={self.rate:.6f},scale=flags=bilinear,format=yuv444p,"
                f"scale={w}:{h}:flags=bilinear+accurate_rnd+full_chroma_int:"
                f"in_color_matrix={colours},format=rgba",
                "-f", "rawvideo", "pipe:1",
            ],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )  # fmt: skip
        self.at, self.ended = n - 1, False

    def get(self, n: int) -> bytes | None:
        """Frame n as RGBA; the last one after the end. None = the file has no picture."""
        out = self._get(n)
        for earlier in (n - self.most, 0):  # it may hold fewer pictures than it says
            if out is None and n > 0:
                self._open(max(0, earlier))
                out = self._get(n)
        return out

    def _get(self, n: int) -> bytes | None:
        back, self.asked = self.asked - n, n
        if n in self.kept:
            return self.kept[n]
        self.kept.clear()
        keep = False
        if self.p is None or n < self.at:
            keep = 0 < back < self.most  # a longer way back is a jump, as where a loop begins again
            self._open(max(0, n - self.most + 1) if keep else n)
        assert self.p is not None and self.p.stdout is not None
        w, h = self.size
        while self.at < n and not self.ended:
            piece = self.p.stdout.read(w * h * 4)
            if len(piece) < w * h * 4:
                self.ended = True
                break
            self.last, self.at = piece, self.at + 1
            if keep:
                self.kept[self.at] = piece
        return self.last

    def close(self) -> None:
        if self.p is not None:
            _kill(self.p)
            self.p = None
        self.kept.clear()


# --- one frame -------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Pose:
    x: float  # the layer's centre, in pixels
    y: float
    sx: float  # picture pixels per layer pixel
    sy: float
    turn: float  # degrees, clockwise
    opacity: float


def _pose(c: dict[str, Any], frame: int, w: int, h: int, base: float) -> Pose:
    """`base`: picture pixels per layer pixel at scale 1."""
    t, keys, at = c.get("transform") or {}, c.get("keyframes") or [], moving(c, frame)

    def v(prop: str, default: float) -> float:
        return value(keys, prop, at, float(t.get(prop, default)))

    k = v("scale", 1)
    return Pose(
        v("x", 50) / 100 * w, v("y", 50) / 100 * h, k * v("scaleX", 1) * base,
        k * v("scaleY", 1) * base, v("rotation", 0),
        min(max(v("opacity", 1), 0), 1) * fade(c, frame),
    )  # fmt: skip


def _blend(mode: str, back: F32, src: F32) -> F32:
    """W3C compositing: B(backdrop, source) of plain colours."""
    if mode == "multiply":
        return back * src
    if mode == "screen":
        return back + src - back * src
    if mode == "overlay":
        return np.where(back <= 0.5, 2 * back * src, 1 - 2 * (1 - back) * (1 - src))
    if mode == "lighten":
        return np.maximum(back, src)
    if mode == "darken":
        return np.minimum(back, src)
    if mode == "difference":
        return np.abs(back - src)
    d = np.where(back <= 0.25, ((16 * back - 12) * back + 4) * back, np.sqrt(np.maximum(back, 0)))
    return np.where(
        src <= 0.5, back - (1 - 2 * src) * back * (1 - back), back + (2 * src - 1) * (d - back)
    )


def _put(canvas: F32, part: F32, y: int, x: int, opacity: float, mode: str) -> None:
    """Composite premultiplied `part` with its corner at (x, y)."""
    h, w = part.shape[:2]
    view = canvas[y : y + h, x : x + w]
    src = part * opacity
    if mode != "normal":  # where there is nothing below, the source stays as it is
        below, alpha = view[..., 3:], src[..., 3:]
        plain = part[..., :3] / np.maximum(part[..., 3:], 1e-6)
        mixed = _blend(mode, view[..., :3] / np.maximum(below, 1e-6), plain)
        src[..., :3] = src[..., :3] * (1 - below) + alpha * below * mixed
    view *= 1 - src[..., 3:]
    view += src


def place(canvas: F32, layer: F32, p: Pose, mode: str) -> None:
    """Draw a premultiplied RGBA layer into the picture."""
    H, W = canvas.shape[:2]
    h, w = layer.shape[:2]
    if p.opacity <= 0 or not p.sx or not p.sy:  # below zero: mirrored
        return
    left, top = p.x - w * p.sx / 2, p.y - h * p.sy / 2
    plain = p.turn % 360 == 0
    if plain and abs(p.sx - 1) * w < 0.02 and abs(p.sy - 1) * h < 0.02:
        ix, iy = round(left), round(top)
        if abs(left - ix) < 0.02 and abs(top - iy) < 0.02:  # pixel on pixel: a copy
            x0, y0, x1, y1 = max(ix, 0), max(iy, 0), min(ix + w, W), min(iy + h, H)
            if x0 < x1 and y0 < y1:
                _put(canvas, layer[y0 - iy : y1 - iy, x0 - ix : x1 - ix], y0, x0, p.opacity, mode)
            return
    a = math.radians(p.turn)
    cos, sin = math.cos(a), math.sin(a)
    hw, hh = w * p.sx / 2, h * p.sy / 2
    ex, ey = abs(hw * cos) + abs(hh * sin), abs(hw * sin) + abs(hh * cos)
    x0, x1 = max(math.floor(p.x - ex) - 1, 0), min(math.ceil(p.x + ex) + 1, W)
    y0, y1 = max(math.floor(p.y - ey) - 1, 0), min(math.ceil(p.y + ey) + 1, H)
    if x0 >= x1 or y0 >= y1:
        return
    px = np.arange(x0, x1, dtype=np.float32) + 0.5 - p.x
    py = np.arange(y0, y1, dtype=np.float32) + 0.5 - p.y
    # One transparent pixel around the layer: its edges are smooth.
    soft = np.pad(layer, ((1, 1), (1, 1), (0, 0)))
    if plain:
        part = _straight(soft, px / p.sx + w / 2 + 0.5, py / p.sy + h / 2 + 0.5)
    else:
        u = (px * cos + py[:, None] * sin) / p.sx + w / 2 + 0.5
        v = (py[:, None] * cos - px * sin) / p.sy + h / 2 + 0.5
        part = _sample(soft, u, v)
    _put(canvas, part, y0, x0, p.opacity, mode)


def _steps(at: F32, size: int) -> tuple[Any, Any, F32]:
    at = np.clip(at, 0, size - 1)
    low = np.minimum(at.astype(np.int32), size - 2)
    return low, low + 1, (at - low).astype(np.float32)


def _straight(layer: F32, u: F32, v: F32) -> F32:
    y0, y1, fy = _steps(v, layer.shape[0])
    x0, x1, fx = _steps(u, layer.shape[1])
    lo, hi = int(x0.min()), int(x1.max()) + 1
    rows = layer[y0, lo:hi] * (1 - fy)[:, None, None] + layer[y1, lo:hi] * fy[:, None, None]
    out: F32 = rows[:, x0 - lo] * (1 - fx)[:, None] + rows[:, x1 - lo] * fx[:, None]
    return out


def _sample(layer: F32, u: F32, v: F32) -> F32:
    y0, y1, fy = _steps(v, layer.shape[0])
    x0, x1, fx = _steps(u, layer.shape[1])
    fx, fy = fx[..., None], fy[..., None]
    top = layer[y0, x0] * (1 - fx) + layer[y0, x1] * fx
    out: F32 = top * (1 - fy) + (layer[y1, x0] * (1 - fx) + layer[y1, x1] * fx) * fy
    return out


class Scene:
    """One scene of the timeline, frame by frame. `everywhere`: with the clips over all scenes."""

    def __init__(
        self, st: Studio, timeline: dict[str, Any], index: int, *, everywhere: bool = True
    ) -> None:
        self.st, self.scene = st, timeline["scenes"][index]
        self.w, self.h, self.fps = timeline["width"], timeline["height"], float(timeline["fps"])
        self.offset = sum(s["duration"] for s in timeline["scenes"][:index])
        rows = drawn(timeline, self.scene["id"], everywhere=everywhere)
        self.clips = [c for c in rows if not c.get("comp") and (c.get("shape") or c.get("assetId"))]
        self.back = _background(self.scene.get("background"), self.w, self.h)
        self.videos: dict[str, Frames] = {}
        self._was: Any = None
        self._drawn: F32 | None = None

    def close(self) -> None:
        for v in self.videos.values():
            v.close()

    def frame(self, n: int) -> F32:
        """The scene's own picture at its frame n (RGB, 0 to 1). Do not change it."""
        todo: list[tuple[dict[str, Any], Pose, int]] = []
        for c in self.clips:
            at = n + (self.offset if c.get("sceneId") is None else 0) - c["start"]
            if not 0 <= at < c["duration"]:
                continue
            what = 0
            if c.get("shape"):
                base = 1 / _detail(c, self.w)
            else:
                src = self.st.sources[c["assetId"]]
                base = _box(c, src, self.w, self.h)[0] / _decode_size(c, src, self.w, self.h)[0]
                if src.media["kind"] == "video":
                    what = number(src, source_time(c, at, self.fps, src.media.get("seconds")))
            todo.append((c, _pose(c, at, self.w, self.h, base), what))
        state = [(c["id"], p, what) for c, p, what in todo]
        if self._drawn is not None and state == self._was:
            return self._drawn  # nothing moved
        # Layers mix with each other only; the background comes in below them at the end.
        canvas = np.zeros((self.h, self.w, 4), np.float32)
        for c, p, what in todo:
            layer = self._layer(c, what)
            if layer is not None:
                place(canvas, layer, p, c.get("blend") or "normal")
        self._was = state
        out: F32 = canvas[..., :3] + self.back * (1 - canvas[..., 3:])
        self._drawn = out
        return out

    def _layer(self, c: dict[str, Any], n: int) -> F32 | None:
        if c.get("shape"):
            key: Any = (c["id"], repr(c["shape"]))
            if key not in self.st._still:
                self.st._still[key] = _shape(c["shape"], self.w, _detail(c, self.w))
            return self.st._still[key]
        src = self.st.sources[c["assetId"]]
        size, frame = _decode_size(c, src, self.w, self.h), _frame(c, src, self.w, self.h)
        k = size[0] / _box(c, src, self.w, self.h)[0]
        if src.media["kind"] == "image":
            key = (c["assetId"], size, frame, repr([c.get("fit"), c.get("crop"), c.get("mask")]))
            if key not in self.st._still:
                self.st._still[key] = _shape_media(c, self._image(src, size), frame, k)
            return self.st._still[key]
        if c["id"] not in self.videos:
            self.videos[c["id"]] = Frames(self.st, src, float(Fraction(src.media["fps"])), size)
        raw = self.videos[c["id"]].get(n)
        return None if raw is None else _shape_media(c, _premultiplied(raw, *size), frame, k)

    def _image(self, src: Source, size: tuple[int, int]) -> F32:
        w, h = size
        raw = _run(
            [self.st.ffmpeg, *_QUIET, *INPUT_GUARD, "-i", file_arg(src.path), "-frames:v", "1",
             "-vf", f"format=rgba,scale={w}:{h}:flags=bilinear", "-f", "rawvideo", "-pix_fmt",
             "rgba", "pipe:1"],
        )  # fmt: skip
        if len(raw) != w * h * 4:
            raise StudioError(422, "render_failed", "A picture could not be decoded.")
        return _premultiplied(raw, w, h)


def _background(v: Any, w: int, h: int) -> F32:
    kind, stops = background(v)
    colours = np.array(stops, np.float32)
    colours = colours[:, :3] * colours[:, 3:]  # over black
    if kind == "plain":
        return np.broadcast_to(colours[0], (h, w, 3))
    y = np.arange(h, dtype=np.float32)[:, None] + 0.5
    if kind == "linear":
        at = np.broadcast_to(y / h, (h, w))
    else:
        x = np.arange(w, dtype=np.float32) + 0.5 - w / 2
        at = np.clip(np.hypot(x, y - h * 0.42) / (math.hypot(w, h) * 0.6), 0, 1)
    places = np.linspace(0, 1, len(colours))
    return np.stack([np.interp(at, places, colours[:, i]) for i in range(3)], -1).astype(np.float32)


def _detail(c: dict[str, Any], w: int) -> float:
    """Layer pixels per picture pixel for a shape: sharp at the largest size it reaches."""
    s = c["shape"]
    return min(max(_largest(c), 1.0), MAX_LAYER / (max(s["w"], s["h"], 1) / 100 * w))


def _shape(s: dict[str, Any], width: int, k: float) -> F32:
    """A rectangle or an ellipse. Both sizes are percent of the picture's width."""
    unit = width / 100 * k
    w, h = s["w"] * unit, max(s["h"], 0.5) * unit
    pw, ph = math.ceil(w), math.ceil(h)
    x = np.abs(np.arange(pw, dtype=np.float32) + 0.5 - pw / 2)
    y = np.abs(np.arange(ph, dtype=np.float32) + 0.5 - ph / 2)[:, None]
    if s["kind"] == "circle":
        away = (np.hypot(x / (w / 2), y / (h / 2)) - 1) * min(w, h) / 2
    else:
        r = min(CORNER * unit, w / 2, h / 2)
        dx, dy = x - (w / 2 - r), y - (h / 2 - r)
        away = (
            np.hypot(np.maximum(dx, 0), np.maximum(dy, 0)) + np.minimum(np.maximum(dx, dy), 0) - r
        )
    fill = str(s.get("fill"))
    known = fill == "none" or re.fullmatch(r"#[0-9a-fA-F]{3,8}", fill)
    r_, g, b, a = colour(fill if known else "#888888")
    alpha = np.clip(0.5 - away, 0, 1) * a
    return np.stack([alpha * r_, alpha * g, alpha * b, alpha], axis=-1).astype(np.float32)


def _through(move: dict[str, Any], n: int, back: F32, old: F32 | None, new: F32) -> Any:
    """Frame n of a transition: the later scene comes in over the earlier one's last picture."""
    kind, side = move["type"], move.get("direction") or "left"
    e = (n + 1) / (move["frames"] + 1)
    h, w = new.shape[:2]
    if kind == "crossfade":
        return new * e + (old * (1 - e) if old is not None else 0)
    below = back if old is None or kind == "fade" else old
    if kind in ("fade", "dissolve"):
        return below * (1 - e) + new * e
    if kind in ("wipe", "directional"):  # a wipe always goes from left to right
        x = (np.arange(w, dtype=np.float32) + 0.5)[None, :]
        y = (np.arange(h, dtype=np.float32) + 0.5)[:, None]
        edge = {
            "wipe": w * e - x, "left": x - w * (1 - e), "right": w * e - x,
            "up": y - h * (1 - e), "down": h * e - y,
        }["wipe" if kind == "wipe" else side]  # fmt: skip
        keep = np.clip(edge + 0.5, 0, 1)[..., None]
        return below * (1 - keep) + new * keep
    sign = 1 if side in ("left", "up") else -1
    out = np.dstack([back, np.ones((h, w), np.float32)])

    def slid(px: F32, share: float) -> None:
        dx, dy = (share * w, 0.0) if side in ("left", "right") else (0.0, share * h)
        layer = np.dstack([px, np.ones((h, w), np.float32)])
        place(out, layer, Pose(w / 2 + dx, h / 2 + dy, 1, 1, 0, 1), "normal")

    if old is not None:
        slid(old, -e * sign if kind == "push" else 0.0)
    slid(new, (1 - e) * sign)
    return out[..., :3]


def frames(st: Studio, timeline: dict[str, Any], index: int) -> Iterator[F32]:
    """Every finished frame of one scene part, with the transition into it."""
    scene = Scene(st, timeline, index)
    move = scene.scene.get("transition") or {}
    length = 0 if move.get("type", "cut") == "cut" else move.get("frames") or 0
    old: F32 | None = None
    try:
        if length and index > 0:
            before = Scene(st, timeline, index - 1, everywhere=False)
            try:
                old = before.frame(before.scene["duration"] - 1).copy()
            finally:
                before.close()
        for n in range(scene.scene["duration"]):
            if st.stop():
                raise Stopped
            px = scene.frame(n)
            yield _through(move, n, scene.back, old, px) if n < length else px
    finally:
        scene.close()


def draw(
    st: Studio, timeline: dict[str, Any], index: int, out: Path, fps: Fraction,
    on_frame: Callable[[int], None] = lambda n: None,
) -> None:  # fmt: skip
    """Render one scene part as a joinable MP4."""

    def pictures() -> Iterator[bytes]:
        last: F32 | None = None
        raw = b""
        for px in frames(st, timeline, index):
            if px is not last:
                raw = (np.clip(px, 0, 1) * 255 + 0.5).astype(np.uint8).tobytes()
                last = px
            yield raw

    encode(st, (timeline["width"], timeline["height"]), "rgb24", pictures(), out, fps, on_frame)


def encode(
    st: Studio, size: tuple[int, int], pixels: str, pictures: Iterator[bytes], out: Path,
    fps: Fraction, on_frame: Callable[[int], None] = lambda n: None,
) -> None:  # fmt: skip
    """Raw pictures (or "png" files) as an MP4 that can be joined to every other part without
    encoding again."""
    raw_in = ["-f", "rawvideo", "-pix_fmt", pixels, "-s", f"{size[0]}x{size[1]}"]
    given = ["-f", "image2pipe", "-c:v", "png"] if pixels == "png" else raw_in
    log = tempfile.TemporaryFile(dir=st.work)
    p = _start(
        [
            st.ffmpeg, *_QUIET, *given, "-framerate" if pixels == "png" else "-r", str(fps),
            "-i", "pipe:0", "-vf",
            f"scale=out_color_matrix={matrix()}:out_range=tv,setsar=1,format=yuv420p",
            *_x264(fps, st.threads, 18, "fast"), "-f", "mp4", file_arg(out),
        ],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=log,
    )  # fmt: skip
    try:
        assert p.stdin is not None
        for n, raw in enumerate(pictures):
            p.stdin.write(raw)
            on_frame(n + 1)
        p.stdin.close()
        code = p.wait(timeout=600)
    except (BrokenPipeError, subprocess.TimeoutExpired):
        code = 1
    finally:
        _kill(p)
        log.seek(0)
        err = log.read(4096)
        log.close()
    if code:
        raise _failed(err)


# --- sound -----------------------------------------------------------------------------------


def mix(
    st: Studio, timeline: dict[str, Any], heard: Sequence[dict[str, Any]], out: Path
) -> dict[str, Any]:
    """The whole video's sound as one 48 kHz stereo WAV. `heard`: only clips that make sound.
    Returns its peak and what was cut off."""
    fps = float(timeline["fps"])
    starts, at = {}, 0
    for s in timeline["scenes"]:
        starts[s["id"]] = at
        at += s["duration"]
    total = round(at / fps * RATE)
    volume = {t["id"]: float(t.get("volume", 1)) for t in timeline["tracks"]}
    raw = st.work / "mix.f32"
    bus = np.memmap(raw, np.float32, "w+", shape=(total, 2))
    for i, c in enumerate(heard):
        if st.stop():
            raise Stopped
        first = (0 if c.get("sceneId") is None else starts[c["sceneId"]]) + c["start"]
        _add(st, c, bus, round(first / fps * RATE), fps, volume[c["trackId"]], i)
    report = finish(st, raw, bus, out)
    raw.unlink()
    return report


def finish(st: Studio, raw: Path, bus: F32, out: Path) -> dict[str, Any]:
    """Cut off what is louder than full scale, and write the WAV."""
    peak, cut = 0.0, 0
    for a in range(0, len(bus), RATE * 10):
        part = bus[a : a + RATE * 10]
        loud = np.abs(part)
        peak = max(peak, float(loud.max(initial=0)))
        cut += int((loud > 1).sum())
        np.clip(part, -1, 1, out=part)
    bus.flush()  # type: ignore[attr-defined]  # a file in memory
    _run([st.ffmpeg, *_QUIET, "-f", "f32le", "-ar", str(RATE), "-ac", "2", "-i", file_arg(raw),
          "-c:a", "pcm_s24le", "-f", "wav", file_arg(out)])  # fmt: skip
    return {"peak": round(peak, 4), "clippedSamples": cut}


def _add(
    st: Studio, c: dict[str, Any], bus: F32, at: int, fps: float, track: float, i: int
) -> None:
    src = st.sources[c["assetId"]]
    speed = float(c.get("speed", 1))
    loop = c.get("extend") == "loop"
    first = float(c.get("sourceIn") or 0) / float(c.get("sourceFps") or fps)
    length = c["duration"] / fps
    raw = st.work / f"clip-{i}.f32"
    # Faster is higher, as on tape: that is how the editor plays it. A loop repeats the whole file.
    part = [] if loop else ["-ss", f"{first:.6f}"]
    until = [] if loop else ["-t", f"{length + 0.1:.6f}"]
    faster = f",asetrate={round(RATE * speed)},aresample={RATE}" if speed != 1 else ""
    _run([st.ffmpeg, *_QUIET, *part, *INPUT_GUARD, "-i", file_arg(src.path),
          "-map", "0:a:0", "-vn", *until, "-af", f"aresample={RATE}{faster}",
          "-ar", str(RATE), "-ac", "2", "-f", "f32le", file_arg(raw)])  # fmt: skip
    size = raw.stat().st_size // 8
    want = min(round(length * RATE), len(bus) - at)
    if size and want > 0:
        data = np.memmap(raw, np.float32, "r", shape=(size, 2))
        begin = round(first / speed * RATE) % size if loop else 0
        # The level is set 20 times a second, with a straight line in between.
        points = np.linspace(0, length, max(2, math.ceil(length * 20 - 1e-9) + 1))
        base, keys = float(c.get("volume", 1)), c.get("keyframes") or []
        gains = np.array(
            [
                track * value(keys, "volume", f, base) * fade(c, min(c["duration"] - 1, f))
                for f in (points * fps).tolist()
            ],
            np.float32,
        )
        for a in range(0, want, RATE * 10):
            if st.stop():
                raise Stopped
            n = np.arange(a, min(a + RATE * 10, want))
            gain = np.interp(n / RATE, points, gains).astype(np.float32)
            if loop:
                n = (n + begin) % size
            n = n[n < size]
            bus[at + a : at + a + len(n)] += data[n] * gain[: len(n), None]
        del data
    raw.unlink()
