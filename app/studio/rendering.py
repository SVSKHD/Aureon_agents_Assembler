"""Job handlers of the `media` lane: exports, delivered parts and editing proxies.

One runs at a time, at the lowest priority, with bounded threads, memory and time. Finished
pieces are kept, so a render that was stopped goes on where it was. A work directory is always
removed, whatever happens.
"""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from fractions import Fraction
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.studio import StudioAsset, StudioRevision
from app.services import audit
from app.services.audit import ClientInfo
from app.studio import compose, compositor, engine, jobs, media, projects, renders
from app.studio.browser import Stopped
from app.studio.documents import asset_refs, hash_obj
from app.studio.errors import StudioError
from app.studio.files import Hashed
from app.studio.media import frame_rate
from app.studio.renders import Part, Plan
from app.studio.run import Cancelled, JobRun, Outcome

PIECE_TIMEOUT_S = 1800.0
FILE_TIMEOUT_S = 3600.0
VERSION_RENDERER = "version-1"


def _remove(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


@asynccontextmanager
async def work_dir(run: JobRun) -> AsyncIterator[Path]:
    path = await asyncio.to_thread(run.files.temp_dir)
    try:
        yield path
    finally:
        await asyncio.shield(asyncio.to_thread(_remove, path))


async def _load(
    run: JobRun,
) -> tuple[StudioRevision, dict[str, StudioAsset], Plan, StudioAsset | None]:
    brand, pid = run.job.brand_id, str(run.job.project_id)
    async with run.maker() as db:
        rev = await projects.get_revision(db, brand, pid, int(run.job.payload["revision"]))
        assets = await projects.get_assets(db, brand, pid)
        plan = renders.plan(rev, assets)
        done = await renders.export_of(db, run.files, brand, pid, plan.visual_hash)
        db.expunge_all()
    return rev, assets, plan, done


def _free_id(assets: dict[str, StudioAsset], base: str) -> str:
    """Assets are never overwritten: a file that has to be made again gets the next id."""
    return next(i for i in (base, *(f"{base}-{n}" for n in range(2, 10_000))) if i not in assets)


def record(run: JobRun, event: str, **details: Any) -> Any:
    def write(db: AsyncSession) -> None:
        audit.record(
            db, f"studio.{event}", ClientInfo(), actor_user_id=run.job.created_by,
            details={"brand": run.job.brand_id, "project": run.job.project_id,
                     "job": str(run.job.id), **details},
        )  # fmt: skip

    return write


async def store(
    run: JobRun, file: Path, *, asset_id: str, role: str, facts: dict[str, Any],
    meta: dict[str, Any], visual_hash: str | None = None, check: bool = True,
) -> Outcome:  # fmt: skip
    """Move a finished video to its place; the asset is registered with the job's end."""
    job, pid = run.job, str(run.job.project_id)
    path = f"renders/{job.brand_id}/{pid}/{asset_id}-{str(job.id)[:8]}-{job.attempts}.mp4"
    found: Hashed = await asyncio.to_thread(run.files.adopt, file, path)

    async def apply(db: AsyncSession) -> dict[str, Any]:
        await projects.get_project(db, job.brand_id, pid, lock=True)
        db.add(
            StudioAsset(
                brand_id=job.brand_id, project_id=pid, id=asset_id, path=path, role=role,
                origin="render", media_type="video/mp4", sha256=found.sha256,
                bytes=found.identity.size, mtime_ns=found.identity.mtime_ns,
                inode=found.identity.inode, visual_hash=visual_hash,
                meta={"media": facts, **meta}, created_by=job.created_by,
            )
        )  # fmt: skip
        await db.flush()
        record(run, f"{role}_made", asset=asset_id, sha256=found.sha256)(db)
        # What is going to be approved is checked without being asked.
        if role == "export" and check:
            ask = {"asset_id": asset_id}  # the key a person's request for it has too
            await jobs.submit(
                db, brand=job.brand_id, project_id=pid, kind="qa", payload=ask,
                idempotency_key=hash_obj([pid, ask]), created_by=job.created_by,
            )  # fmt: skip
        return {"asset_id": asset_id, "reused": False}

    return Outcome({}, apply)


def _expect(ok: bool, what: str) -> None:
    if not ok:
        raise StudioError(422, "render_failed", f"The rendered file is wrong: {what}.")


async def run_render(run: JobRun) -> Outcome:
    rev, assets, plan, done = await _load(run)
    if plan.mode == "original":
        return Outcome({"asset_id": rev.video_asset_id, "reused": True})
    if done is not None:  # another request made it meanwhile
        return Outcome({"asset_id": done.id, "reused": True})
    brand, tools = run.job.brand_id, run.tools
    source = assets[str(rev.video_asset_id)] if plan.mode == "cut" else None
    if source is not None:
        await run.verify(source)
    total = plan.frames
    pictures = [p for p in plan.parts if p.kind == "picture"]
    made = drawn = 0
    by, mixed = await asyncio.to_thread(renders.maker, run.files, run.studio), None
    async with work_dir(run) as work:
        pieces: list[Path] = []
        finished = 0
        for i, part in enumerate(pictures):
            run.check()
            piece = await asyncio.to_thread(renders.ready, run.files, brand, part.key, by)
            if piece is None:
                out = work / f"piece-{i}.mp4"
                share = _share(run, finished, part.frames, total)
                key = part.key
                if source is None:
                    await _draw(run, rev, assets, part, by, out, work, share)
                    key = by.key(key)
                    drawn += 1
                else:
                    await tools.run(
                        media.picture_args(
                            run.files.path(source.path), out, start=part.start,
                            frames=part.frames, fps=plan.fps, threads=tools.threads,
                        ),
                        cwd=work, timeout_s=PIECE_TIMEOUT_S, stop=run.stop,
                        seconds=float(part.frames / plan.fps), on_part=share,
                    )  # fmt: skip
                got = await tools.probe(out, "video/mp4")
                _expect(got["frames"] == part.frames, f"{got['frames']} of {part.frames} frames")
                await run.unchanged()
                piece = await asyncio.to_thread(run.files.cache, out, brand, key)
                made += 1
            pieces.append(piece)
            finished += part.frames
            run.progress = int(90 * finished / total)
        run.check()
        sound, cut = None, None
        if source is not None:
            if source.meta["media"].get("audio"):
                sound = run.files.path(source.path)
                cut = media.cut_sound(plan.segments, plan.fps)
        elif mix := [p for p in plan.parts if p.kind == "sound"]:
            sound = await asyncio.to_thread(renders.ready, run.files, brand, mix[0].key, by)
            if sound is None:
                sound, mixed = await _mix(run, rev, assets, plan, mix[0], by, work)
        listing = work / "pieces.txt"
        listing.write_text(media.list_file(pieces))
        out = work / "export.mp4"
        await tools.run(
            media.join_args(
                listing, out, fps=plan.fps, threads=tools.threads, sound=sound, cut=cut
            ),
            cwd=work, timeout_s=FILE_TIMEOUT_S, stop=run.stop,
        )  # fmt: skip
        facts = await tools.probe(out, "video/mp4")
        _expect(facts["frames"] == total, f"{facts['frames']} of {total} frames")
        _expect(bool(facts["audio"]) == (sound is not None), "its sound")
        await run.unchanged()
        run.progress = 95
        meta = {
            "renderer": renders.CUT_RENDERER if source is not None else renders.JOIN_RENDERER,
            "revision": rev.number, "parts": len(pictures), "partsMade": made,
            **(
                {"compositor": by.version, "editor": by.editor, "partsDrawn": drawn}
                if drawn or mixed else {}
            ),
            **({"sound": mixed} if mixed else {}),
        }  # fmt: skip
        outcome = await store(
            run, out, asset_id=_free_id(assets, f"export-{plan.visual_hash[:24]}"), role="export",
            facts=facts, meta=meta, visual_hash=plan.visual_hash,
        )  # fmt: skip
    await asyncio.to_thread(
        run.files.trim_cache, {k for p in plan.parts for k in (p.key, by.key(p.key))}
    )
    return outcome


async def _drawing(
    run: JobRun, rev: StudioRevision, assets: dict[str, StudioAsset], part: Part, by: renders.Maker,
    work: Path,
) -> tuple[compositor.Studio, dict[str, Any], Fraction]:  # fmt: skip
    """Everything that is needed to make this part, checked."""
    problems: tuple[str, ...] = ("compositor_off",)
    if by.on:
        problems = await asyncio.to_thread(renders.drawing, rev, assets, part, by)
    if problems:
        why = ", ".join(problems[:5])
        raise StudioError(409, "parts_missing", f"Part {part.id} must be delivered: {why}.")
    assert rev.timeline is not None
    t = compose.expand(rev.timeline)
    used = {r for c in t["clips"] for r in asset_refs(c)}
    sources = {}
    for aid in sorted(used & assets.keys()):
        if (a := assets[aid]).available:
            await run.verify(a)
            facts = (a.meta or {}).get("media") or {}
            sources[aid] = compositor.Source(run.files.path(a.path), facts)
    fps = frame_rate(t["fps"])
    assert fps is not None  # validated with the timeline
    st = compositor.Studio(
        ffmpeg=run.settings.MUSIC_FFMPEG_PATH, sources=sources, work=work, stop=run.stop.is_set,
        threads=run.tools.threads,
    )  # fmt: skip
    return st, t, fps


async def _draw(
    run: JobRun, rev: StudioRevision, assets: dict[str, StudioAsset], part: Part, by: renders.Maker,
    out: Path, work: Path, share: Any,
) -> None:  # fmt: skip
    st, t, fps = await _drawing(run, rev, assets, part, by, work)
    i = next(n for n, s in enumerate(t["scenes"]) if s["id"] == part.scene_id)

    def draw() -> None:
        def on_frame(n: int) -> None:
            share(n / part.frames)

        if by.engine is not None:
            engine.draw(by.engine, st, t, i, out, fps, on_frame)
        else:
            compositor.draw(st, t, i, out, fps, on_frame)

    try:
        await asyncio.to_thread(draw)
    except Stopped:
        raise Cancelled from None


async def _mix(
    run: JobRun, rev: StudioRevision, assets: dict[str, StudioAsset], plan: Plan, part: Part,
    by: renders.Maker, work: Path,
) -> tuple[Path, dict[str, Any]]:  # fmt: skip
    st, t, fps = await _drawing(run, rev, assets, part, by, work)
    facts = {k: (a.meta or {}).get("media") or {} for k, a in assets.items()}

    def mix() -> dict[str, Any]:
        if by.engine is not None:
            return engine.mix(by.engine, st, t, fps, work / "mix.wav")
        return compositor.mix(st, t, renders.heard(t, facts), work / "mix.wav")

    try:
        report = await asyncio.to_thread(mix)
    except Stopped:
        raise Cancelled from None
    out = work / "mix.mp4"
    await run.tools.run(
        media.sound_args(
            work / "mix.wav", out, seconds=float(plan.frames / plan.fps), threads=run.tools.threads
        ),
        cwd=work, timeout_s=PIECE_TIMEOUT_S, stop=run.stop,
    )  # fmt: skip
    key = by.key(part.key)
    await run.unchanged()
    return await asyncio.to_thread(run.files.cache, out, run.job.brand_id, key), report


def _share(run: JobRun, done: int, frames: int, total: int) -> Any:
    def update(share: float) -> None:
        run.progress = int(90 * (done + share * frames) / total)

    return update


# --- delivered parts -------------------------------------------------------------------------


def _fits(part: Part, plan: Plan, facts: dict[str, Any]) -> None:
    """A delivered scene must be exactly the scene's frames: nothing is stretched or cropped."""
    fps: Fraction | None = frame_rate(facts["fps"])
    wrong = None
    if (facts["width"], facts["height"]) != (plan.width, plan.height):
        wrong = f"it is {facts['width']}x{facts['height']}, not {plan.width}x{plan.height}"
    elif fps is None or abs(fps - plan.fps) > Fraction(1, 100):
        wrong = f"it has {facts['fps']} frames per second, not {plan.fps}"
    elif facts["frames"] != part.frames:
        wrong = f"it has {facts['frames']} frames, not {part.frames}"
    elif not facts["constantRate"]:
        wrong = "its frame rate is not constant"
    if wrong:
        raise StudioError(422, "part_mismatch", f"The file does not fit {part.id}: {wrong}.")


async def run_part(run: JobRun) -> Outcome:
    _, assets, plan, _ = await _load(run)
    want = run.job.payload
    part = next((p for p in plan.parts if p.id == want["part"]), None)
    if plan.mode != "native" or part is None or part.key != want["key"]:
        raise StudioError(409, "part_outdated", "This part changed; read the render plan again.")
    result = {"part": part.id, "key": part.key}
    if await asyncio.to_thread(run.files.cached, run.job.brand_id, part.key) is not None:
        return Outcome({**result, "reused": True})
    asset = assets[want["asset_id"]]
    await run.verify(asset)
    src = run.files.path(asset.path)
    facts = await run.tools.probe(src, asset.media_type)
    seconds = float(part.frames / plan.fps)
    async with work_dir(run) as work:
        out = work / "part.mp4"
        if part.kind == "picture":
            if facts["kind"] != "video":
                raise StudioError(422, "part_mismatch", "A scene part must be a video.")
            _fits(part, plan, facts)
            argv = media.picture_args(
                src, out, start=0, frames=part.frames, fps=plan.fps, threads=run.tools.threads
            )
        else:
            if not facts.get("audio"):
                raise StudioError(422, "part_mismatch", "The file has no sound.")
            if abs(facts["seconds"] - seconds) > 0.5:
                raise StudioError(
                    422, "part_mismatch",
                    f"The sound is {facts['seconds']:.2f} s long, the video {seconds:.2f} s.",
                )  # fmt: skip
            argv = media.sound_args(src, out, seconds=seconds, threads=run.tools.threads)

        def share(done: float) -> None:
            run.progress = int(95 * done)

        await run.tools.run(
            argv, cwd=work, timeout_s=PIECE_TIMEOUT_S, stop=run.stop, seconds=seconds,
            on_part=share,
        )  # fmt: skip
        if part.kind == "picture":
            got = await run.tools.probe(out, "video/mp4")
            _expect(got["frames"] == part.frames, f"{got['frames']} of {part.frames} frames")
        await run.unchanged()
        await asyncio.to_thread(run.files.cache, out, run.job.brand_id, part.key)
    return Outcome({**result, "reused": False})


# --- proxies ---------------------------------------------------------------------------------


def proxy_id(source: StudioAsset) -> str:
    return f"proxy-{source.sha256[:24]}"


async def run_proxy(run: JobRun) -> Outcome:
    brand, pid = run.job.brand_id, str(run.job.project_id)
    async with run.maker() as db:
        assets = await projects.get_assets(db, brand, pid)
        db.expunge_all()
    source = assets[run.job.payload["asset_id"]]
    base = proxy_id(source)
    for a in assets.values():
        if a.role == "proxy" and a.id.startswith(base) and run.files.present(a):
            return Outcome({"asset_id": a.id, "reused": True})
    await run.verify(source)
    src = run.files.path(source.path)
    facts = await run.tools.probe(src, source.media_type)
    fps = frame_rate(facts.get("fps"))
    if fps is None:
        raise StudioError(422, "not_a_video", "A proxy is made of a video.")

    def share(done: float) -> None:
        run.progress = int(95 * done)

    async with work_dir(run) as work:
        out = work / "proxy.mp4"
        await run.tools.run(
            media.proxy_args(src, out, fps=fps, threads=run.tools.threads),
            cwd=work, timeout_s=FILE_TIMEOUT_S, stop=run.stop, seconds=facts["seconds"],
            on_part=share,
        )  # fmt: skip
        got = await run.tools.probe(out, "video/mp4")
        if facts["constantRate"]:
            _expect(got["frames"] == facts["frames"], "its frame numbers")
        await run.unchanged()
        return await store(
            run, out, asset_id=_free_id(assets, base), role="proxy", facts=got,
            meta={"proxyOf": source.id},
        )  # fmt: skip


# --- versions of a finished video ----------------------------------------------------------------


def short_side(source: StudioAsset) -> int:
    m = (source.meta or {}).get("media") or {}
    return min(int(m.get("width") or 0), int(m.get("height") or 0)) // 2 * 2


async def run_version(run: JobRun) -> Outcome:
    """The finished video in another size, quality or codec. It is a file to download: what is
    approved and posted stays the export itself."""
    brand, pid, p = run.job.brand_id, str(run.job.project_id), run.job.payload
    async with run.maker() as db:
        assets = await projects.get_assets(db, brand, pid)
        db.expunge_all()
    source = assets[p["asset_id"]]
    wish = {k: p[k] for k in ("side", "quality", "codec")}
    base = f"version-{hash_obj([VERSION_RENDERER, source.sha256, wish])[:24]}"
    for a in assets.values():
        if a.id.startswith(base) and run.files.present(a):
            return Outcome({"asset_id": a.id, "reused": True})
    await run.verify(source)
    src = run.files.path(source.path)
    facts = await run.tools.probe(src, source.media_type)
    fps = frame_rate(facts.get("fps"))
    if fps is None:
        raise StudioError(422, "not_a_video", "A version is made of a video.")

    def share(done: float) -> None:
        run.progress = int(95 * done)

    async with work_dir(run) as work:
        out = work / "version.mp4"
        await run.tools.run(
            media.version_args(
                src, out, side=wish["side"], quality=wish["quality"], codec=wish["codec"],
                fps=fps, constant=facts["constantRate"], copy_sound=facts["audio"] == "aac",
                threads=run.tools.threads,
            ),
            cwd=work, timeout_s=FILE_TIMEOUT_S, stop=run.stop, seconds=facts["seconds"],
            on_part=share,
        )  # fmt: skip
        got = await run.tools.probe(out, "video/mp4")
        if facts["constantRate"]:
            _expect(got["frames"] == facts["frames"], "its frames")
        _expect(got["codec"] == wish["codec"], "its codec")
        _expect(bool(got["audio"]) == bool(facts["audio"]), "its sound")
        await run.unchanged()
        return await store(
            run, out, asset_id=_free_id(assets, base), role="export", facts=got,
            meta={"versionOf": source.id, "settings": wish}, check=False,
        )  # fmt: skip
