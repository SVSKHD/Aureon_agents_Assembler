"""The editor's own compositor, run on the server.

studio-engine/ holds the unmodified Phase 2 source of the compositor (its README lists the exact
files). Built, it is one page that draws every frame and mixes the sound with the code that the
person saw in the editor. The page runs in a headless Chromium without network (browser.py); its
files come from here and FFmpeg decodes its video frames by number, so frames are exact.

Everything blocks: call it in a thread.
"""

from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
import re
import secrets
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np

from app.core.logging import get_logger
from app.music.media import INPUT_GUARD, file_arg
from app.studio.browser import ORIGIN, Page
from app.studio.compositor import RATE, Frames, Source, Studio, _run, encode, finish, number
from app.studio.errors import StudioError
from app.studio.media import _QUIET

log = get_logger("studio.engine")

VERSION = "studio-engine-1"  # what is drawn also depends on the built page and the browser
# The version of the editor's drawing and sound code in studio-engine/: the first 16 characters of
# the SHA-256 of SOURCES.sha256. The editor knows its own (its docs/contracts/compositor.json).
EDITOR = "d26bef1f12d04215"
DECODERS = 6  # videos kept open at a time
RESTS = 12  # finished pictures without a new one of a video, after which nothing is kept of it
MAX_SOUND_S = 1800  # all sound files together: the page holds them decoded
NOTE = "engine.json"
KINDS = {"video": "video", "image": "image", "audio": "music"}
FAMILIES = {
    "Geist": ("Geist Variable", "Noto Sans Telugu Variable"),
    "Geist Mono": ("Geist Mono Variable",),
    "Montserrat": ("Montserrat Variable", "Noto Sans Telugu Variable"),
    "Anton": ("Anton", "Ramabhadra", "Noto Sans Telugu Variable"),
    "Baloo Tammudu 2": ("Baloo Tammudu 2 Variable", "Noto Sans Telugu Variable"),
    "Ramabhadra": ("Ramabhadra", "Noto Sans Telugu Variable"),
}


@dataclass(frozen=True)
class Engine:
    version: str
    fonts: dict[str, list[list[int]]]  # family -> ranges of characters
    page: Path | None = None  # None = another container has it
    chrome: str = ""
    sandbox: bool = True
    editor: str | None = None  # EDITOR of the code that draws; None = an older worker, unknown


def find(root: Path, page: str, chrome: str, *, sandbox: bool = True) -> Engine | None:
    """The engine installed here, or else what the worker wrote down about its own (the API runs in
    another image but has to know what the worker can draw). None = nothing known yet. `page` is
    the built page, or a folder with one page per version of the editor's code, named EDITOR."""
    if (Path(page) / EDITOR / "index.html").is_file():
        page = str(Path(page) / EDITOR)
    if (Path(page) / "index.html").is_file() and Path(chrome).is_file():
        version, fonts = _built(page, chrome)
        return Engine(f"{VERSION}:{version}", fonts, Path(page), chrome, sandbox, EDITOR)
    try:
        raw = json.loads((root / NOTE).read_text())
        return Engine(str(raw["version"]), raw["fonts"], editor=raw.get("editor"))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def announce(root: Path, e: Engine) -> None:
    """Write down what this worker's engine can do."""
    new = root / f"{NOTE}.{os.getpid()}"
    new.write_text(json.dumps({"version": e.version, "fonts": e.fonts, "editor": e.editor}))
    new.replace(root / NOTE)


@lru_cache(maxsize=4)
def _built(page: str, chrome: str) -> tuple[str, dict[str, list[list[int]]]]:
    """(a hash of the page and the browser, {font family: its characters})."""
    files = sorted(p for p in Path(page).rglob("*") if p.is_file())
    size = Path(chrome).stat().st_size
    h = hashlib.sha256(str(size).encode())
    if size < 65536:  # a script that starts the browser and names its version
        h.update(Path(chrome).read_bytes())
    for p in files:
        h.update(p.relative_to(page).as_posix().encode() + b"\0" + p.read_bytes())
    css = "".join(p.read_text() for p in files if p.suffix == ".css")
    fonts: dict[str, list[list[int]]] = {}
    for face in re.findall(r"@font-face\s*\{([^}]*)\}", css):
        family = re.search(r"font-family:\s*[\"']?([^;\"']+)", face)
        ranges = re.search(r"unicode-range:\s*([^;}]+)", face)
        if family:
            fonts.setdefault(family[1].strip(), []).extend(
                _range(x.strip()) for x in (ranges[1] if ranges else "U+0-10FFFF").split(",")
            )
    return h.hexdigest()[:16], fonts


def _range(text: str) -> list[int]:
    a, _, b = text[2:].partition("-")
    return [int(a.replace("?", "0"), 16), int((b or a).replace("?", "F"), 16)]


# --- what it cannot do -----------------------------------------------------------------------


def words(e: Engine, clips: list[dict[str, Any]]) -> list[str]:
    """Text that would not look as in the editor: its font is not part of the engine."""
    no: set[str] = set()
    for c in clips:
        text = str(c.get("text") or "") + "".join(w["t"] for w in c.get("words") or [])
        if not text or not c.get("style"):
            continue
        font = c["style"].get("font") or "Geist"
        if font not in FAMILIES:
            no.add(f"font:{font}")
            continue
        have = [r for f in FAMILIES[font] for r in e.fonts.get(f, [])]
        text = "".join(x for x in text if not x.isspace() and x not in "\u200b\u200c\u200d\ufe0f")
        if any(not any(a <= ord(x) <= b for a, b in have) for x in text):
            no.add("font:characters")
    return sorted(no)


# --- running ---------------------------------------------------------------------------------


def _write(fd: int, raw: bytes, at: int) -> None:
    data = memoryview(raw)
    try:
        while data:
            n = os.pwrite(fd, data, at)
            data, at = data[n:], at + n
    except OSError as e:
        raise StudioError(503, "engine_failed", "A picture could not be written to disk.") from e


class Running:
    """One open page with a timeline loaded."""

    def __init__(self, e: Engine, st: Studio, timeline: dict[str, Any]) -> None:
        if e.page is None:
            raise StudioError(503, "engine_missing", "The engine is not installed here.")
        self.root, self.st = e.page.resolve(), st
        self.videos: dict[str, tuple[str, Frames]] = {}
        self.turn = 0  # finished pictures asked for
        self.sounding = False
        self.last = b""
        self.size = timeline["width"] * timeline["height"] * 4
        self.shared: int | None = None  # the file that pictures go through
        self.page = Page(e.chrome, st.work, self._answer, sandbox=e.sandbox, stop=st.stop)
        try:
            self.page.open("engine/index.html", "typeof window.engine === 'object'")
            self._share()
            # A document does not change while it is drawn; `brandId` finds the files.
            self.page.call("engine.load", timeline, self._assets(timeline["brandId"]))
        except BaseException:
            self.close()
            raise

    def _share(self) -> None:
        """Pictures go through one file of the browser's private file area: 8 MB a frame, twice, are
        slow as text in the debugging pipe. The browser decides where the file lies, so it is found
        by a mark. Where it is not found, the pipe is used as before, several times slower."""
        rooms = [
            s.media["width"] * s.media["height"] * 4
            for s in self.st.sources.values() if s.media.get("kind") == "video"
        ]  # fmt: skip
        self.room = max(rooms, default=64)
        mark = secrets.token_hex(16)
        try:
            self.page.call("engine.exchange", mark, self.room, self.size)
        except StudioError as e:
            log.warning("studio_engine_slow", reason=e.message)
            return
        self.shared = self._marked(mark.encode())
        if self.shared is None:
            log.warning("studio_engine_slow", reason="the shared file was not found")
        else:
            self.page.call("engine.share")

    def _marked(self, mark: bytes) -> int | None:
        for f in self.page.home.rglob("*"):
            try:  # the browser makes and deletes files here meanwhile
                if f.is_symlink() or not f.is_file() or f.stat().st_size != self.room + self.size:
                    continue
                fd = os.open(f, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
            except OSError:
                continue
            try:
                if os.pread(fd, len(mark), 0) == mark:
                    return fd
            except OSError:
                pass
            os.close(fd)
        return None

    def close(self) -> None:
        self.page.close()
        if self.shared is not None:
            os.close(self.shared)
            self.shared = None
        for _, v in self.videos.values():
            v.close()

    def __enter__(self) -> Running:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _assets(self, brand: str) -> list[dict[str, Any]]:
        return [
            {
                "id": k, "brandId": brand, "name": k, "folder": "", "tags": [], "bytes": 1,
                "kind": KINDS.get(str(s.media.get("kind")), "model3d"), "version": 1,
                "url": f"{ORIGIN}/asset/{k}", "license": "", "attribution": "", "cached": True,
                "createdAt": "", "width": s.media.get("width"), "height": s.media.get("height"),
                "durationSec": s.media.get("seconds"),
            }
            for k, s in self.st.sources.items()
        ]  # fmt: skip

    def _answer(self, path: str) -> tuple[str, bytes] | None:
        area, _, rest = path.partition("/")
        if area == "engine":
            # Only what was built; the page asks for nothing else.
            f = (self.root / rest).resolve()
            if not f.is_relative_to(self.root) or not f.is_file():
                return None
            return mimetypes.guess_type(f.name)[0] or "application/octet-stream", f.read_bytes()
        if area == "asset" and (src := self.st.sources.get(rest)):
            if self.sounding:
                # A silent video arrives and holds no sound. "Not found" would be a file that is
                # missing, and the page then refuses to finish the mix.
                sound = self._sound(src) if src.media.get("audio") else b"no sound"
                return "audio/wav", sound
            kind = mimetypes.guess_type(src.path.name)[0] or "application/octet-stream"
            return kind, src.path.read_bytes()
        if area == "frame":
            clip, asset, second = rest.rsplit("/", 2)
            raw = self._frame(clip, asset, float(second))
            if raw is not None and self.shared is not None:
                _write(self.shared, raw, 0)
                raw = b""
            return None if raw is None else ("application/octet-stream", raw)
        return None

    def _frame(self, clip: str, asset: str, second: float) -> bytes | None:
        src = self.st.sources.get(asset)
        if src is None:
            return None
        have = self.videos.pop(clip, None)
        if have is None or have[0] != asset:
            if have:
                have[1].close()
            while len(self.videos) >= DECODERS:
                self.videos.pop(next(iter(self.videos)))[1].close()
            size = src.media["width"], src.media["height"]
            have = asset, Frames(self.st, src, float(Fraction(src.media["fps"])), size)
        # Pictures kept for footage that runs backwards share one allowance.
        have[1].used = self.turn
        for _, v in self.videos.values():
            if self.turn - v.used > RESTS:  # its clip is over, or stands still
                v.kept.clear()
        have[1].share(1 + sum(bool(v.kept) for _, v in self.videos.values()))
        self.videos[clip] = have  # the last one used is the last one closed
        return have[1].get(number(src, second))

    def _sound(self, src: Source) -> bytes:
        """The whole file as WAV: FFmpeg reads more kinds than a browser, always the same way."""
        return _run([
            self.st.ffmpeg, *_QUIET, *INPUT_GUARD, "-i", file_arg(src.path), "-map", "0:a:0",
            "-vn", "-ar", str(RATE), "-ac", "2", "-c:a", "pcm_s16le", "-f", "wav", "pipe:1",
        ])  # fmt: skip

    def frame(self, n: int) -> bytes:
        """Frame n of the whole video as RGBA."""
        self.turn += 1
        new = self.page.call("engine.frame", n)
        if new is True and self.shared is not None:
            self.last = os.pread(self.shared, self.size, self.room)
            if len(self.last) != self.size:
                raise StudioError(503, "engine_failed", "A finished picture is not complete.")
        elif new is not None:  # else: the same as the one before
            self.last = base64.b64decode(new)
        return self.last

    def mix(self, frames: int, fps: Fraction, out: Path) -> dict[str, Any]:
        self.sounding = True
        seconds = float(frames / fps)
        total = self.page.call("engine.mix", seconds, timeout_s=900)
        raw = self.st.work / "mix.f32"
        bus = np.memmap(raw, np.float32, "w+", shape=(total, 2))
        for a in range(0, total, RATE * 20):
            part = base64.b64decode(self.page.call("engine.samples", a, a + RATE * 20))
            bus[a : a + len(part) // 8] = np.frombuffer(part, np.float32).reshape(-1, 2)
        report = finish(self.st, raw, bus, out)
        raw.unlink()
        return report


def draw(
    e: Engine, st: Studio, timeline: dict[str, Any], index: int, out: Path, fps: Fraction,
    on_frame: Callable[[int], None] = lambda n: None,
) -> None:  # fmt: skip
    """Render one scene part as a joinable MP4."""
    first = sum(s["duration"] for s in timeline["scenes"][:index])
    with Running(e, st, timeline) as page:

        def pictures() -> Iterator[bytes]:
            for n in range(first, first + timeline["scenes"][index]["duration"]):
                yield page.frame(n)

        encode(st, (timeline["width"], timeline["height"]), "rgba", pictures(), out, fps, on_frame)


def mix(
    e: Engine, st: Studio, timeline: dict[str, Any], fps: Fraction, out: Path
) -> dict[str, Any]:
    """The whole video's sound as a 48 kHz stereo WAV. Returns its peak and what was cut off."""
    with Running(e, st, timeline) as page:
        return page.mix(sum(s["duration"] for s in timeline["scenes"]), fps, out)
