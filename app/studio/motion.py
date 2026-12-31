"""Motion graphics: a page of HTML, CSS and JavaScript becomes a video of the project (docs/60).

The format is that of HyperFrames compositions, so what an AI agent writes for that works here:
an element with `data-composition-id`, `data-width`, `data-height` and `data-duration`, parts with
`data-start` and `data-duration`, CSS animations or a seekable timeline in `window.__timelines`, and
`data-composition-variables` for what a person may change. No code of that project is used.

The page comes from people and models, so it is never trusted: it runs only in the headless browser
of the drawing engine (browser.py), which has no network, no profile and no files but the fonts,
and in the editor in a frame without the rights of Studio. The API only reads it as text.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from collections.abc import Callable, Iterator
from fractions import Fraction
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from app.studio import engine, media, projects, rendering
from app.studio.browser import Page, Stopped
from app.studio.compositor import Studio, encode
from app.studio.documents import hash_obj
from app.studio.engine import Engine
from app.studio.errors import StudioError
from app.studio.files import StudioFiles
from app.studio.run import Cancelled, JobRun, Outcome
from app.studio.settings import StudioSettings

VERSION = "motion-1"
RUNTIME = Path(__file__).with_name("motion-runtime.js")
MAX_HTML = 200_000
MAX_VALUES = 50_000
MAX_SECONDS = 60
MAX_PIXELS = 60 * 60 * 1080 * 1920  # of all frames together: a minute of a reel at 60 fps
ROOM_MB = 300  # what the browser may write for one graphic
# What a page could load or start. The browser refuses all of it anyway; a person is told before.
FORBIDDEN = {"iframe", "object", "embed", "video", "audio", "base", "frame", "portal", "applet"}
LINKS = ("src", "href", "xlink:href", "data", "poster", "srcset", "action")


class _Read(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root: dict[str, str] | None = None
        self.problem: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        if "data-composition-id" in a and self.root is None:
            self.root = a
        if tag in FORBIDDEN:
            self.problem = self.problem or f"<{tag}> does not work in a graphic."
        if tag == "meta" and "http-equiv" in a:
            self.problem = self.problem or "<meta http-equiv> does not work in a graphic."
        for k in LINKS:
            v = a.get(k, "").strip()
            if v and tag != "a" and not v.startswith(("data:", "#")):
                self.problem = self.problem or (
                    f"<{tag}> loads {v[:120]}. A graphic has no network: put the code or the "
                    "picture (as data:) into the file itself."
                )


def check(html: str) -> dict[str, float | None]:
    """Width, height and seconds as the page gives them; refuses what could not work."""
    if len(html.encode()) > MAX_HTML:
        raise StudioError(413, "motion_too_large", f"A graphic may have {MAX_HTML} bytes.")
    if "\0" in html:
        raise StudioError(422, "invalid_motion", "Text must not contain NUL characters.")
    r = _Read()
    r.feed(html)
    r.close()
    if r.root is None:
        raise StudioError(422, "invalid_motion", "No element has data-composition-id.")
    if r.problem:
        raise StudioError(422, "invalid_motion", r.problem)
    out: dict[str, float | None] = {}
    for k in ("width", "height", "duration"):
        raw = r.root.get(f"data-{k}")
        try:
            out[k] = float(raw) if raw else None
            if not math.isfinite(out[k] or 0):
                raise ValueError(raw)
        except ValueError:
            raise StudioError(422, "invalid_motion", f"data-{k} is no number.") from None
    return out


def document(html: str, values: dict[str, Any], fonts: str = "") -> str:
    """The page with the runtime in front of its own code."""
    given = json.dumps(values, ensure_ascii=True).replace("<", "\\u003c")
    head = (
        f"<style>{fonts}</style><script>window.__values = {given}</script>"
        f"<script>{RUNTIME.read_text()}</script>"
    )
    # "<" ends the search: many unclosed tags would otherwise be read again and again
    at = re.search(r"<head(?:\s[^<>]*)?>", html, re.I)
    if at:
        return html[: at.end()] + head + html[at.end() :]
    kind = re.match(r"\s*<!doctype[^>]*>", html, re.I)
    n = kind.end() if kind else 0
    return "<!doctype html>" + head + html[n:]


def _fonts(page: Path) -> tuple[str, dict[str, Path]]:
    """The editor's own fonts, and the files they are in."""
    css = "".join(p.read_text() for p in sorted(page.rglob("*.css")))
    faces = "".join(re.findall(r"@font-face\s*\{[^}]*\}", css))
    faces = re.sub(r"url\(\s*[\"']?(?:[^\"')]*/)?([^/\"')]+)[\"']?\s*\)", r"url(/font/\1)", faces)
    files = {p.name: p for p in page.rglob("*") if p.suffix in (".woff2", ".woff", ".ttf")}
    return faces, files


def draw(
    e: Engine, st: Studio, html: str, values: dict[str, Any], *, size: tuple[int, int],
    fps: Fraction, frames: int, out: Path, on_frame: Callable[[int], None] = lambda n: None,
) -> None:  # fmt: skip
    """Every frame of the graphic as an MP4. Blocks: call it in a thread."""
    assert e.page is not None
    faces, files = _fonts(e.page)
    whole = document(html, values, faces).encode()

    def answer(path: str) -> tuple[str, bytes] | None:
        if path == "motion/index.html":
            return "text/html; charset=utf-8", whole
        area, _, name = path.partition("/")
        if area == "font" and (f := files.get(name)):
            return "font/woff2" if f.suffix == ".woff2" else "font/ttf", f.read_bytes()
        return None

    # Exports wait in the same lane, so a page that is too heavy ends instead of holding them up.
    until = time.monotonic() + time_for(frames)
    begun = False
    try:
        with Page(
            e.chrome, st.work, answer, sandbox=e.sandbox, room_mb=ROOM_MB,
            stop=lambda: st.stop() or time.monotonic() > until,
        ) as page:  # fmt: skip
            page.size(*size)
            begun = True
            page.open("motion/index.html", "!!(window.motion && window.motion.ready)")

            def pictures() -> Iterator[bytes]:
                for n in range(frames):
                    page.call("motion.seek", float(n / fps))
                    if page.errors:
                        raise StudioError(422, "motion_failed", f"The graphic: {page.errors[0]}")
                    yield page.picture()

            encode(st, size, "png", pictures(), out, fps, on_frame)
    except StudioError as exc:
        if exc.code != "engine_failed" or not begun:
            raise
        # The browser had started, so it is the page's own fault: trying again would not help.
        raise StudioError(422, "motion_failed", f"The graphic: {exc.message}") from None
    except Stopped:
        if st.stop():
            raise
        raise StudioError(
            422, "motion_too_slow", "The graphic takes too long to draw. Make it simpler, smaller "
            "or shorter.",
        ) from None  # fmt: skip


def time_for(frames: int) -> float:
    """Seconds one graphic may take: several times what a frame needs on a busy server."""
    return min(2700.0, 120 + 1.5 * frames)


def maker(files: StudioFiles, s: StudioSettings) -> Engine | None:
    """What draws graphics here; None = nothing does. Reads files: call it in a thread."""
    if not (s.STUDIO_MOTION_ENABLED and s.STUDIO_ENGINE_DIR):
        return None
    return engine.find(
        files.root, s.STUDIO_ENGINE_DIR, s.STUDIO_ENGINE_BROWSER, sandbox=s.STUDIO_ENGINE_SANDBOX
    )


async def run_motion(run: JobRun) -> Outcome:
    """The graphic as a file of the project. The same page with the same values is one file."""
    brand, pid, p = run.job.brand_id, str(run.job.project_id), run.job.payload
    e = await asyncio.to_thread(maker, run.files, run.studio)
    if e is None or e.page is None:
        raise StudioError(409, "motion_disabled", "Graphics are not drawn on this server now.")
    size, frames = (int(p["width"]), int(p["height"])), int(p["frames"])
    rate = media.frame_rate(p["fps"])
    assert rate is not None
    base = f"motion-{hash_obj([VERSION, e.version, p])[:24]}"
    async with run.maker() as db:
        assets = await projects.get_assets(db, brand, pid)
        db.expunge_all()
    for a in assets.values():
        if a.id.startswith(base) and run.files.present(a):
            return Outcome({"asset_id": a.id, "reused": True})

    def share(n: int) -> None:
        run.progress = int(95 * n / frames)

    async with rendering.work_dir(run) as work:
        out = work / "motion.mp4"
        st = Studio(
            run.settings.MUSIC_FFMPEG_PATH, {}, work, stop=run.stop.is_set,
            threads=run.tools.threads,
        )  # fmt: skip
        try:
            await asyncio.to_thread(
                draw, e, st, p["html"], p["values"], size=size, fps=rate, frames=frames, out=out,
                on_frame=share,
            )  # fmt: skip
        except Stopped:
            raise Cancelled from None
        got = await run.tools.probe(out, "video/mp4")
        if got["frames"] != frames:
            raise StudioError(503, "render_failed", "The graphic came out with other frames.")
        kept = {k: p[k] for k in ("name", "html", "values", "fps", "frames", "width", "height")}
        return await rendering.store(
            run, out, asset_id=rendering._free_id(assets, base), role="scene", facts=got,
            meta={"motion": kept},
        )  # fmt: skip
