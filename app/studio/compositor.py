"""Draws the scenes and mixes the sound of a native timeline (what app/studio/drawable.py allows).

Every frame is computed from the document alone: the same scene always gives the same pixels
before encoding, and a scene can be drawn without the others. FFmpeg decodes, scales, rasterises
text and encodes; numpy puts the layers together in the picture's own (sRGB) values, as a browser
does. Everything here blocks: call it in a thread. `stop` is looked at between frames.
"""

from __future__ import annotations

import contextlib
import math
import os
import signal
import struct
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
from app.studio.drawable import PICTURES, WORDS, colour, fade, value
from app.studio.errors import StudioError
from app.studio.media import _QUIET, _x264

F32 = NDArray[np.floating[Any]]  # always float32
RATE = 48_000
MAX_LAYER = 4096  # pixels a side, for one decoded picture
LINE = 1.2
FONT_WEIGHTS = (100, 200, 300, 400, 500, 600, 700, 800, 900)


class Stopped(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Source:
    path: Path
    media: dict[str, Any]  # its probed facts


@dataclass
class Studio:
    """What drawing needs besides the timeline."""

    ffmpeg: str
    sources: dict[str, Source]
    fonts: Path
    work: Path
    stop: Callable[[], bool] = lambda: False
    threads: int = 2
    _text: dict[Any, F32] = field(default_factory=dict)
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


def _box(c: dict[str, Any], src: Source, w: int, h: int) -> tuple[float, float]:
    """The size of the whole media at scale 1."""
    mw, mh = src.media["width"], src.media["height"]
    k = (max if c.get("fit") == "cover" else min)(w / mw, h / mh)
    return mw * k, mh * k


def _largest(c: dict[str, Any]) -> float:
    """The largest scale the clip reaches at a keyframe (an overshoot is only a little softer)."""
    t = c.get("transform") or {}
    out = 1.0
    for a, b in (("scale", None), ("scaleX", "scaleY")):
        best = 0.0
        for prop in (a, b) if b else (a,):
            keys = [float(k["value"]) for k in c.get("keyframes") or [] if k["prop"] == prop]
            best = max(best, *(keys or [float(t.get(prop, 1))]))
        out *= best
    return out


def _decode_size(c: dict[str, Any], src: Source, w: int, h: int) -> tuple[int, int]:
    """Pixels to decode at: as large as the clip gets, never beyond the source's own size."""
    bw, bh = _box(c, src, w, h)
    k = min(max(_largest(c), 0.05), max(1.0, src.media["width"] / bw), MAX_LAYER / max(bw, bh))
    return _even(bw * k), _even(bh * k)


def _shape_media(c: dict[str, Any], px: F32, w: int, h: int, box: tuple[float, float]) -> F32:
    """Cut away what `fit: cover`, crop and mask hide. Works in the decoded size."""
    ph, pw = px.shape[:2]
    keep = np.ones((ph, pw), np.float32)
    x = (np.arange(pw, dtype=np.float32) + 0.5) / pw
    y = (np.arange(ph, dtype=np.float32) + 0.5) / ph
    changed = False
    fx, fy = min(1.0, w / box[0]), min(1.0, h / box[1])  # the visible share of the media
    if fx < 0.9999 or fy < 0.9999:
        keep *= (np.abs(x - 0.5) * 2 <= fx) & (np.abs(y - 0.5) * 2 <= fy)[:, None]
        changed = True
    if crop := {k: v for k, v in (c.get("crop") or {}).items() if v}:
        sx, sy = (x - 0.5) / fx + 0.5, (y - 0.5) / fy + 0.5  # within the shown part
        keep *= (sx >= crop.get("l", 0) / 100) & (sx <= 1 - crop.get("r", 0) / 100)
        keep *= ((sy >= crop.get("t", 0) / 100) & (sy <= 1 - crop.get("b", 0) / 100))[:, None]
        changed = True
    if c.get("mask") == "circle":
        shown_w, shown_h = pw * fx, ph * fy
        r = min(shown_w, shown_h) / 2
        d = np.hypot((x - 0.5) * pw, ((y - 0.5) * ph)[:, None])
        keep *= np.clip(r - d + 0.5, 0, 1)
        changed = True
    return px * keep[..., None] if changed else px


def matrix(w: int, h: int, tag: Any = None) -> str:
    """The colour matrix of a video; without a tag, by its size, as players do."""
    if tag in ("smpte170m", "bt470bg", "bt601"):
        return "bt601"
    return "bt709" if tag == "bt709" or min(w, h) >= 720 else "bt601"


def _premultiplied(raw: bytes, w: int, h: int) -> F32:
    px = np.frombuffer(raw, np.uint8).reshape(h, w, 4).astype(np.float32) / 255
    px[..., :3] *= px[..., 3:]
    return px


class Frames:
    """A video's frames by number, read forwards; a smaller number starts it again."""

    def __init__(self, st: Studio, src: Source, rate: float, size: tuple[int, int]) -> None:
        self.st, self.src, self.rate, self.size = st, src, rate, size
        self.p: subprocess.Popen[bytes] | None = None
        self.at = -1
        self.last: F32 | None = None
        self.ended = False

    def _open(self, n: int) -> None:
        self.close()
        w, h = self.size
        m = self.src.media
        colours = matrix(m["width"], m["height"], m.get("colorSpace"))
        seek = ["-ss", f"{(n - 0.5) / self.rate:.6f}"] if n else []
        self.p = _start(
            [
                self.st.ffmpeg, *_QUIET, "-threads", str(self.st.threads), *seek, *INPUT_GUARD,
                "-i", file_arg(self.src.path), "-map", "0:v:0", "-an", "-filter_threads", "1",
                "-vf", f"setpts=PTS-STARTPTS,fps={self.rate:.6f},"
                f"scale={w}:{h}:flags=lanczos:in_color_matrix={colours},format=rgba",
                "-f", "rawvideo", "pipe:1",
            ],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )  # fmt: skip
        self.at, self.ended = n - 1, False

    def get(self, n: int) -> F32 | None:
        """Frame n; the last one after the end. None = the file has no such picture."""
        if self.p is None or n < self.at:
            self._open(n)
        assert self.p is not None and self.p.stdout is not None
        w, h = self.size
        raw = b""
        while self.at < n and not self.ended:
            piece = self.p.stdout.read(w * h * 4)
            if len(piece) < w * h * 4:
                self.ended = True
                break
            raw, self.at = piece, self.at + 1
        if raw:
            self.last = _premultiplied(raw, w, h)
        return self.last

    def close(self) -> None:
        if self.p is not None:
            _kill(self.p)
            self.p = None


# --- text ------------------------------------------------------------------------------------


def font_file(fonts: Path, font: str, weight: float) -> Path | None:
    """fonts/<Name>-<weight>.ttf, exactly that weight: another one would look different."""
    if weight not in FONT_WEIGHTS:
        return None
    for suffix in (".ttf", ".otf"):
        path = fonts / f"{font.replace(' ', '')}-{int(weight)}{suffix}"
        if path.is_file() and not path.is_symlink():
            return path
    return None


def characters(path: Path) -> set[int]:
    """The code points a TrueType/OpenType font has glyphs for (cmap formats 4 and 12)."""
    data = path.read_bytes()
    out: set[int] = set()
    try:
        (n,) = struct.unpack_from(">H", data, 4)
        tables = {data[12 + 16 * i : 16 + 16 * i]: struct.unpack_from(">I", data, 20 + 16 * i)[0]
                  for i in range(n)}  # fmt: skip
        cmap = tables[b"cmap"]
        (count,) = struct.unpack_from(">H", data, cmap + 2)
        for i in range(count):
            at = cmap + struct.unpack_from(">I", data, cmap + 8 + 8 * i)[0]
            (kind,) = struct.unpack_from(">H", data, at)
            if kind == 4:
                seg = struct.unpack_from(">H", data, at + 6)[0] // 2
                row = f">{seg}H"
                ends = struct.unpack_from(row, data, at + 14)
                starts = struct.unpack_from(row, data, at + 16 + 2 * seg)
                for a, b in zip(starts, ends, strict=True):
                    if a <= b < 0xFFFF:
                        out.update(range(a, b + 1))
            elif kind == 12:
                (groups,) = struct.unpack_from(">I", data, at + 12)
                for g in range(min(groups, 20_000)):
                    a, b = struct.unpack_from(">II", data, at + 16 + 12 * g)
                    if a <= b <= 0x10FFFF:
                        out.update(range(a, b + 1))
    except (struct.error, KeyError, IndexError):
        raise StudioError(422, "font_unreadable", f"{path.name} is not a usable font.") from None
    return out


def text_problem(fonts: Path, c: dict[str, Any]) -> str | None:
    """Why this text cannot be drawn exactly with the fonts there are."""
    style = c.get("style") or {}
    path = font_file(fonts, str(style.get("font", "")), style.get("weight", 400))
    if path is None:
        return f"font:{style.get('font')}-{style.get('weight', 400)}"
    lacking = {ord(x) for x in c.get("text") or "" if not x.isspace()} - characters(path)
    return f"font:{style.get('font')}_lacks_U+{min(lacking):04X}" if lacking else None


def _coverage(st: Studio, c: dict[str, Any], size: int, width: int) -> F32:
    """How much of each pixel the text covers, cropped to its lines (centred on the block)."""
    style = c.get("style") or {}
    font = font_file(st.fonts, str(style.get("font")), style.get("weight", 400))
    if font is None:
        raise StudioError(422, "font_missing", f"The font {style.get('font')} is not here.")
    text = (c.get("text") or "").replace("\r\n", "\n").strip("\n")
    key = (font, text, size, style.get("align", "center"), width)
    if key in st._text:
        return st._text[key]
    lines, step = text.split("\n"), max(1, round(size * LINE))
    w, h = width * 2, step * len(lines) + 2 * size
    rows: list[F32] = []
    with tempfile.TemporaryDirectory(dir=st.work) as d:
        for i, line in enumerate(lines):
            (Path(d) / f"{i}.txt").write_text(line)
        (Path(d) / "font").symlink_to(font.absolute())
        for i in range(len(lines)):
            # Every line on its own baseline, white on black: the picture is the coverage.
            draw = (
                f"drawtext=fontfile=font:textfile={i}.txt:expansion=none:fontsize={size}:"
                f"fontcolor=white:x={width // 2}:y={size + size * 9 // 10}-ascent"
            )
            raw = _run(
                [st.ffmpeg, *_QUIET, "-f", "lavfi", "-i", f"color=black:s={w}x{3 * size}:d=1",
                 "-vf", f"format=gray,{draw}", "-frames:v", "1", "-f", "rawvideo", "-pix_fmt",
                 "gray", "pipe:1"], cwd=d,
            )  # fmt: skip
            rows.append(np.frombuffer(raw, np.uint8).reshape(3 * size, w).astype(np.float32) / 255)
    spans = []
    for r in rows:
        hit = np.flatnonzero(r.max(axis=0) > 0)
        spans.append((int(hit[0]), int(hit[-1]) + 1) if hit.size else (width // 2, width // 2))
    if any(b >= w or a <= 0 for a, b in spans) or max(b - a for a, b in spans) > width:
        raise StudioError(
            422, "text_too_wide", f"The text of clip {c['id']} is wider than the picture."
        )
    block = max(b - a for a, b in spans)
    out = np.zeros((h, block), np.float32)
    for i, (r, (a, b)) in enumerate(zip(rows, spans, strict=True)):
        x = {"left": 0, "right": block - (b - a)}.get(
            style.get("align", "center"), (block - b + a) // 2
        )
        y = i * step
        part = r[: h - y, a:b]
        out[y : y + part.shape[0], x : x + b - a] = np.maximum(
            out[y : y + part.shape[0], x : x + b - a], part
        )
    st._text[key] = out
    return out


# --- one frame -------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Pose:
    x: float  # the layer's centre, in pixels
    y: float
    sx: float  # picture pixels per layer pixel
    sy: float
    turn: float  # degrees, clockwise
    opacity: float


def _pose(c: dict[str, Any], frame: int, w: int, h: int, base: tuple[float, float]) -> Pose:
    t, keys = c.get("transform") or {}, c.get("keyframes") or []

    def v(prop: str, default: float) -> float:
        return value(keys, prop, frame, float(t.get(prop, default)))

    k = v("scale", 1)
    return Pose(
        v("x", 50) / 100 * w, v("y", 50) / 100 * h, k * v("scaleX", 1) * base[0],
        k * v("scaleY", 1) * base[1], v("rotation", 0),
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
    alpha = part[..., 3:] * opacity
    colours = part[..., :3] * opacity
    if mode != "normal":  # the canvas is opaque, so the source shows only through B()
        plain = part[..., :3] / np.maximum(part[..., 3:], 1e-6)
        colours = _blend(mode, view, plain) * alpha
    view *= 1 - alpha
    view += colours


def place(canvas: F32, layer: F32, p: Pose, mode: str) -> None:
    """Draw a premultiplied RGBA layer into the picture."""
    H, W = canvas.shape[:2]
    h, w = layer.shape[:2]
    if p.opacity <= 0 or p.sx <= 0 or p.sy <= 0:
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
    """One scene of the timeline, frame by frame."""

    def __init__(self, st: Studio, timeline: dict[str, Any], index: int) -> None:
        self.st, self.t, self.scene = st, timeline, timeline["scenes"][index]
        self.w, self.h, self.fps = timeline["width"], timeline["height"], float(timeline["fps"])
        self.offset = sum(s["duration"] for s in timeline["scenes"][:index])
        order = {t["id"]: n for n, t in enumerate(timeline["tracks"])}
        hidden = {t["id"] for t in timeline["tracks"] if t.get("hidden")}
        self.clips = sorted(
            (
                c for c in timeline["clips"]
                if c.get("sceneId") in (None, self.scene["id"])
                and not c.get("hidden") and c["trackId"] not in hidden
                and c["track"] in (*PICTURES, *WORDS, "shape")
            ),
            key=lambda c: order[c["trackId"]],
        )  # fmt: skip
        self.videos: dict[str, Frames] = {}
        self._was: Any = None
        self._drawn: F32 | None = None

    def close(self) -> None:
        for v in self.videos.values():
            v.close()

    def _source_frame(self, c: dict[str, Any], src: Source, at: int) -> int | None:
        """Which frame of a video is shown; None after its end."""
        rate = float(c.get("sourceFps") or 0) or float(Fraction(src.media["fps"]))
        first = float(c.get("sourceIn") or 0)
        n = at / self.fps * float(c.get("speed", 1)) * rate
        total = src.media.get("frames")
        frames = total * rate / float(Fraction(src.media["fps"])) if total else math.inf
        left = frames - first
        # A hair more, so that 2.9999999 is frame 3.
        if n + 1e-6 < left:
            return int(first + n + 1e-6)
        if (c.get("playback") or {}).get("mode") == "loop" or c.get("extend") == "loop":
            return int(first + n % max(left, 1) + 1e-6)
        return int(max(frames - 1, 0)) if c.get("extend") == "hold" else None

    def frame(self, n: int) -> F32:
        """The scene's own picture at its frame n (RGB, 0 to 1). Do not change it."""
        todo: list[tuple[dict[str, Any], Pose, Any]] = []
        for c in self.clips:
            at = n + (self.offset if c.get("sceneId") is None else 0) - c["start"]
            if not 0 <= at < c["duration"]:
                continue
            what: Any = None
            base = (1.0, 1.0)
            if c["track"] in PICTURES:
                src = self.st.sources[c["assetId"]]
                bw, bh = _box(c, src, self.w, self.h)
                dw, dh = _decode_size(c, src, self.w, self.h)
                base = (bw / dw, bh / dh)
                if src.media["kind"] == "video":
                    what = self._source_frame(c, src, at)
                    if what is None:
                        continue
            elif c["track"] in WORDS and not (c.get("text") or "").strip():
                continue
            todo.append((c, _pose(c, at, self.w, self.h, base), what))
        state = [(c["id"], p, what) for c, p, what in todo]
        if self._drawn is not None and state == self._was:
            return self._drawn  # nothing moved
        r, g, b, a = colour(self.scene.get("background")) or (0, 0, 0, 0)
        canvas = np.empty((self.h, self.w, 3), np.float32)
        canvas[:] = (r * a, g * a, b * a)
        for c, p, what in todo:
            layer = self._layer(c, what)
            if layer is not None:
                place(canvas, layer, p, c.get("blend") or "normal")
        self._was, self._drawn = state, canvas
        return canvas

    def _layer(self, c: dict[str, Any], n: int | None) -> F32 | None:
        if c["track"] in PICTURES:
            src = self.st.sources[c["assetId"]]
            size, box = _decode_size(c, src, self.w, self.h), _box(c, src, self.w, self.h)
            if src.media["kind"] == "image":
                key = (c["assetId"], size, stable_look(c))
                if key not in self.st._still:
                    self.st._still[key] = _shape_media(
                        c, self._image(src, size), self.w, self.h, box
                    )
                return self.st._still[key]
            if c["id"] not in self.videos:
                rate = float(c.get("sourceFps") or 0) or float(Fraction(src.media["fps"]))
                self.videos[c["id"]] = Frames(self.st, src, rate, size)
            px = self.videos[c["id"]].get(n or 0)
            return None if px is None else _shape_media(c, px, self.w, self.h, box)
        if c["track"] in WORDS:
            style = c.get("style") or {}
            points = max(1, round(float(style.get("size", 5)) / 100 * self.w))
            cover = _coverage(self.st, c, points, self.w)
            return _filled(cover, style.get("color"))
        s = c["shape"]
        w, h = _even(s["w"] / 100 * self.w), _even(s["h"] / 100 * self.h)
        cover = np.ones((h, w), np.float32)
        if s["kind"] == "circle":
            x = (np.arange(w, dtype=np.float32) + 0.5 - w / 2) / (w / 2)
            y = (np.arange(h, dtype=np.float32) + 0.5 - h / 2) / (h / 2)
            cover = np.clip((1 - np.hypot(x, y[:, None])) * min(w, h) / 2 + 0.5, 0, 1)
        return _filled(cover, s.get("fill"))

    def _image(self, src: Source, size: tuple[int, int]) -> F32:
        w, h = size
        raw = _run(
            [self.st.ffmpeg, *_QUIET, *INPUT_GUARD, "-i", file_arg(src.path), "-frames:v", "1",
             "-vf", f"format=rgba,scale={w}:{h}:flags=lanczos", "-f", "rawvideo", "-pix_fmt",
             "rgba", "pipe:1"],
        )  # fmt: skip
        if len(raw) != w * h * 4:
            raise StudioError(422, "render_failed", "A picture could not be decoded.")
        return _premultiplied(raw, w, h)


def stable_look(c: dict[str, Any]) -> str:
    return repr([c.get("fit"), c.get("crop"), c.get("mask")])


def _filled(cover: F32, fill: Any) -> F32:
    r, g, b, a = colour(fill) or (0, 0, 0, 0)
    alpha = cover * a
    return np.stack([alpha * r, alpha * g, alpha * b, alpha], axis=-1).astype(np.float32)


def _through(kind: str, move: dict[str, Any], x: float, old: F32, new: F32) -> F32:
    """The transition at share x (0 = the earlier scene, 1 = the later)."""
    if kind in ("crossfade", "dissolve"):
        return old * (1 - x) + new * x
    if kind == "fade":
        plain = (colour(move.get("color") or "#000000") or (0, 0, 0, 1))[:3]
        return np.asarray(plain, np.float32) * (1 - x) + new * x
    side = move.get("direction", "left")
    across = side in ("left", "right")
    h, w = new.shape[:2]
    n = round((w if across else h) * x)  # so much of the later scene is there
    a, b = (old, new) if across else (old.swapaxes(0, 1), new.swapaxes(0, 1))
    size = a.shape[1]
    out = np.empty_like(a)
    if side in ("left", "up"):  # it comes in from the right, or from below
        out[:, size - n :] = b[:, size - n :] if kind == "wipe" else b[:, :n]
        out[:, : size - n] = a[:, n:] if kind == "push" else a[:, : size - n]
    else:
        out[:, :n] = b[:, :n] if kind == "wipe" else b[:, size - n :]
        out[:, n:] = a[:, : size - n] if kind == "push" else a[:, n:]
    return out if across else out.swapaxes(0, 1)


def frames(st: Studio, timeline: dict[str, Any], index: int) -> Iterator[F32]:
    """Every finished frame of one scene part, with the transition into it."""
    scene = Scene(st, timeline, index)
    move = scene.scene.get("transition") or {}
    kind, length = move.get("type", "cut"), move.get("frames") or 0
    old: F32 | None = None
    try:
        if kind != "cut" and length:
            if index > 0:
                before = Scene(st, timeline, index - 1)
                try:
                    old = before.frame(before.scene["duration"] - 1).copy()
                finally:
                    before.close()
            else:
                old = np.zeros((scene.h, scene.w, 3), np.float32)
        for n in range(scene.scene["duration"]):
            if st.stop():
                raise Stopped
            px = scene.frame(n)
            if old is not None and n < length:
                px = _through(kind, move, n / length, old, px)
            yield px
    finally:
        scene.close()


def draw(
    st: Studio, timeline: dict[str, Any], index: int, out: Path, fps: Fraction,
    on_frame: Callable[[int], None] = lambda n: None,
) -> None:  # fmt: skip
    """Render one scene part as a joinable MP4."""
    w, h = timeline["width"], timeline["height"]
    if w % 2 or h % 2:
        raise StudioError(422, "odd_size", "Width and height must be even.")
    log = tempfile.TemporaryFile(dir=st.work)
    p = _start(
        [
            st.ffmpeg, *_QUIET, "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}",
            "-r", str(fps), "-i", "pipe:0", "-vf",
            f"scale=out_color_matrix={matrix(w, h)}:out_range=tv,setsar=1,format=yuv420p",
            # The same settings as every other piece: they are joined without encoding again.
            *_x264(fps, st.threads, 18, "fast"), "-f", "mp4", file_arg(out),
        ],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=log,
    )  # fmt: skip
    try:
        assert p.stdin is not None
        last: F32 | None = None
        raw = b""
        for n, px in enumerate(frames(st, timeline, index)):
            if px is not last:
                raw = (np.clip(px, 0, 1) * 255 + 0.5).astype(np.uint8).tobytes()
                last = px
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


def _tempo(speed: float) -> str:
    """atempo takes 0.5 and more; slower is done in steps."""
    steps = []
    while speed < 0.5:
        steps.append("atempo=0.5")
        speed /= 0.5
    return ",".join([*steps, f"atempo={speed:.6f}"])


def mix(
    st: Studio, timeline: dict[str, Any], heard: Sequence[dict[str, Any]], out: Path
) -> dict[str, Any]:
    """The whole video's sound as one 48 kHz stereo WAV. Returns its peak and what was cut off."""
    fps = float(timeline["fps"])
    starts, at = {}, 0
    for s in timeline["scenes"]:
        starts[s["id"]] = at
        at += s["duration"]
    total = round(at / fps * RATE)
    tracks = {t["id"]: t for t in timeline["tracks"]}
    solo = any(t.get("solo") for t in tracks.values())
    raw = st.work / "mix.f32"
    bus = np.memmap(raw, np.float32, "w+", shape=(total, 2))
    for i, c in enumerate(heard):
        track = tracks[c["trackId"]]
        level = float(track.get("volume", 1)) * float(c.get("volume", 1))
        moves = [k for k in c.get("keyframes") or [] if k["prop"] == "volume"]
        if track.get("muted") or c.get("hidden") or (solo and not track.get("solo")) or not (
            level or moves
        ):  # fmt: skip
            continue
        if st.stop():
            raise Stopped
        first = (0 if c.get("sceneId") is None else starts[c["sceneId"]]) + c["start"]
        _add(st, c, bus, round(first / fps * RATE), fps, float(track.get("volume", 1)), i)
    peak, cut = 0.0, 0
    for a in range(0, total, RATE * 10):
        part = bus[a : a + RATE * 10]
        loud = np.abs(part)
        peak = max(peak, float(loud.max(initial=0)))
        cut += int((loud > 1).sum())
        np.clip(part, -1, 1, out=part)
    bus.flush()
    del bus
    _run([st.ffmpeg, *_QUIET, "-f", "f32le", "-ar", str(RATE), "-ac", "2", "-i", file_arg(raw),
          "-c:a", "pcm_s24le", "-f", "wav", file_arg(out)])  # fmt: skip
    raw.unlink()
    return {"peak": round(peak, 4), "clippedSamples": cut}


def _add(
    st: Studio, c: dict[str, Any], bus: F32, at: int, fps: float, track: float, i: int
) -> None:
    src = st.sources[c["assetId"]]
    speed = float(c.get("speed", 1))
    rate = float(c.get("sourceFps") or 0) or fps
    first = float(c.get("sourceIn") or 0) / rate
    filters = [f"aresample={RATE}"]
    if speed != 1:
        filters.append(_tempo(speed))
    raw = st.work / f"clip-{i}.f32"
    length = c["duration"] / fps
    _run([st.ffmpeg, *_QUIET, "-ss", f"{first:.6f}", *INPUT_GUARD, "-i", file_arg(src.path),
          "-map", "0:a:0", "-vn", "-t", f"{length * speed + 0.1:.6f}", "-af", ",".join(filters),
          "-ar", str(RATE), "-ac", "2", "-f", "f32le", file_arg(raw)])  # fmt: skip
    size = raw.stat().st_size // 8
    want = min(round(length * RATE), len(bus) - at)
    if size and want > 0:
        data = np.memmap(raw, np.float32, "r", shape=(size, 2))
        loop = (c.get("playback") or {}).get("mode") == "loop" or c.get("extend") == "loop"
        # The level at every frame, and a straight line between two frames.
        edges = np.arange(c["duration"] + 1)
        base, keys = float(c.get("volume", 1)), c.get("keyframes") or []
        gains = np.array(
            [track * value(keys, "volume", float(f), base) * fade(c, float(f)) for f in edges],
            np.float32,
        )
        for a in range(0, want, RATE * 10):
            if st.stop():
                raise Stopped
            n = np.arange(a, min(a + RATE * 10, want))
            gain = np.interp(n / RATE * fps, edges, gains).astype(np.float32)
            if loop:
                n = n % size
            n = n[n < size]
            bus[at + a : at + a + len(n)] += data[n] * gain[: len(n), None]
        del data
    raw.unlink()
