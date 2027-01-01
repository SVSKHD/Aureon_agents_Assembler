"""Motion graphics: a page of HTML, CSS and JavaScript becomes a video of the project (docs/60).

The format is that of HyperFrames compositions, so what an AI agent writes for that works here:
an element with `data-composition-id`, `data-width`, `data-height` and `data-duration`, parts with
`data-start` and `data-duration`, CSS animations or a seekable timeline in `window.__timelines`, and
`data-composition-variables` for what a person may change. No code of that project is used.

The page comes from people and models, so it is never trusted: it runs only in a container of its
own (app/workers/studio_motion.py) without network, settings and media, in the headless browser of
the drawing engine (browser.py), and in the editor in a frame without the rights of Studio. The API
only reads it as text. This worker never runs it: it hands the page over in a folder (spool.py) and
takes a video back, which it trusts no more than an upload.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import shutil
import time
import uuid
from collections.abc import Callable, Iterator
from fractions import Fraction
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from app.studio import projects, rendering
from app.studio.browser import Page, Stopped
from app.studio.compositor import Studio, encode
from app.studio.documents import hash_obj
from app.studio.engine import Engine
from app.studio.errors import StudioError
from app.studio.files import StudioFiles, open_below
from app.studio.run import Cancelled, JobRun, Outcome
from app.studio.settings import StudioSettings
from app.studio.spool import Spool

VERSION = "motion-1"
RUNTIME = Path(__file__).with_name("motion-runtime.js")
MAX_HTML = 200_000
MAX_VALUES = 50_000
MAX_SECONDS = 60
MAX_PIXELS = 60 * 60 * 1080 * 1920  # of all frames together: a minute of a reel at 60 fps
ROOM_MB = 300  # what the browser may write for one graphic
MAX_OUT = 1024**3  # bytes of a finished graphic
AWAY_S = 60.0  # the runner gives a sign of life every 15 seconds
GRACE_S = 900.0  # for starting, and for the encoder's last pictures
POLL_S = 0.5
RUN_ID = re.compile(r"^[0-9a-f]{32}$")
# What the runner may say about a page. Everything else is a fault of the server.
SAID = {"motion_failed": 422, "motion_too_slow": 422}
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


def spool_of(files: StudioFiles) -> Spool:
    return Spool(files.root / "motion")


def maker(files: StudioFiles, s: StudioSettings) -> Engine | None:
    """What draws graphics now; None = nothing does, or its container is away. Reads files: call it
    in a thread."""
    if not s.STUDIO_MOTION_ENABLED:
        return None
    said = spool_of(files).runner() or {}
    at, version = said.get("at"), said.get("version")
    if not isinstance(at, int | float) or abs(time.time() - at) > AWAY_S:
        return None
    if not isinstance(version, str) or not re.fullmatch(r"[\w.:-]{1,200}", version):
        return None
    return Engine(version, {})


def _make_room(spool: Spool, rid: str) -> None:
    """Graphics are drawn one at a time, so another folder is left from a worker that stopped.
    Only what this module made is touched: the runner can write here too, and a link could lead to
    the brand's media. `jobs` itself is a mount in the container and cannot be swapped there."""
    if spool.jobs.is_symlink():
        raise StudioError(503, "render_failed", "The exchange folder of graphics is not a folder.")
    spool.jobs.mkdir(mode=0o750, exist_ok=True)
    for p in spool.jobs.iterdir():
        if p.is_symlink():
            p.unlink()
        elif p.name != rid and RUN_ID.fullmatch(p.name):
            said = spool.state(p.name)
            if said and said.get("state") == "running":
                spool.cancel(p.name)
            elif said or spool.withdraw(p.name):
                spool.remove(p.name)


def _hand_over(files: StudioFiles, rid: str, request: dict[str, Any]) -> None:
    """The folder is made where the runner cannot reach, and appears in one step."""
    spool, new = spool_of(files), files.temp_dir()
    try:
        _make_room(spool, rid)
        (new / "work" / "out").mkdir(parents=True, mode=0o750)
        (new / "request.json").write_text(json.dumps(request))
        new.rename(spool.job(rid))
    except BaseException:
        shutil.rmtree(new, ignore_errors=True)
        raise


def _give_up(spool: Spool, rid: str, ended: bool) -> None:
    """A page that is being drawn is stopped; its folder goes with the next graphic."""
    if spool.job(rid).is_symlink():
        spool.job(rid).unlink()
    elif ended or spool.withdraw(rid):
        spool.remove(rid)
    else:
        spool.cancel(rid)


def _take(spool: Spool, rid: str, out: Path) -> None:
    """The finished file. Its folder is the runner's: no link is followed, no size believed."""
    try:
        with (
            os.fdopen(open_below(spool.job(rid), "work/out/motion.mp4"), "rb") as src,
            out.open("xb") as dst,
        ):
            left = MAX_OUT
            while chunk := src.read(min(1 << 20, left + 1)):
                left -= len(chunk)
                if left < 0:
                    raise StudioError(422, "motion_failed", "The graphic's file is too large.")
                dst.write(chunk)
    except OSError:
        raise StudioError(503, "render_failed", "The graphic has no file.") from None


async def isolated(
    run: JobRun, page: dict[str, Any], out: Path, on_frame: Callable[[int], None]
) -> None:
    """Have a page (html, values, width, height, fps, frames) drawn in its own container."""
    spool, rid, frames = spool_of(run.files), uuid.uuid4().hex, int(page["frames"])
    ask = {k: page[k] for k in ("html", "values", "width", "height", "fps", "frames")}
    until = time.monotonic() + time_for(frames) + GRACE_S
    ended = False
    await asyncio.to_thread(_hand_over, run.files, rid, ask)
    try:
        while True:
            st = await asyncio.to_thread(spool.state, rid)
            if st and st.get("state") == "ended":
                ended = True
                break
            if run.stop.is_set():
                raise Cancelled
            if await asyncio.to_thread(maker, run.files, run.studio) is None:
                raise StudioError(503, "motion_runner_away", "What draws graphics does not answer.")
            if time.monotonic() > until:
                raise StudioError(503, "render_failed", "The graphic was not finished in time.")
            n = (await asyncio.to_thread(spool.activity, rid) or {}).get("frame")
            if isinstance(n, int) and 0 <= n <= frames:
                on_frame(n)
            await asyncio.sleep(POLL_S)
        code, said = str(st.get("code") or ""), str(st.get("message") or "")[:400]
        if code in SAID:
            raise StudioError(SAID[code], code, said)
        if code:
            raise StudioError(503, "render_failed", said or "The graphic was not drawn.")
        await asyncio.to_thread(_take, spool, rid, out)
    finally:
        await asyncio.shield(asyncio.to_thread(_give_up, spool, rid, ended))


async def run_motion(run: JobRun) -> Outcome:
    """The graphic as a file of the project. The same page with the same values is one file."""
    brand, pid, p = run.job.brand_id, str(run.job.project_id), run.job.payload
    if not run.studio.STUDIO_MOTION_ENABLED:
        raise StudioError(409, "motion_disabled", "Graphics are not drawn on this server now.")
    e = await asyncio.to_thread(maker, run.files, run.studio)
    if e is None:  # it may be starting: tried again
        raise StudioError(503, "motion_runner_away", "What draws graphics does not answer.")
    frames = int(p["frames"])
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
        await isolated(run, p, out, share)
        got = await run.tools.probe(out, "video/mp4")
        if got["frames"] != frames:
            raise StudioError(503, "render_failed", "The graphic came out with other frames.")
        kept = {k: p[k] for k in ("name", "html", "values", "fps", "frames", "width", "height")}
        return await rendering.store(
            run, out, asset_id=rendering._free_id(assets, base), role="scene", facts=got,
            meta={"motion": kept},
        )  # fmt: skip
