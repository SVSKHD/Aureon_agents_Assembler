"""Studio editor: edits, uploads, render plans and renders (docs/54-studio.md).

POST   .../projects                                       a new, empty native project
POST   .../projects/{id}/edits | patches | cuts           a new revision from small changes
POST   .../projects/{id}/patches/preview                  what patches would change
GET    .../projects/{id}/revisions/{n}/outline | clips    parts of a timeline
GET    .../projects/{id}/revisions/{n}/render-plan        what exists, what has to be made
POST   .../projects/{id}/parts | renders | proxies | overviews | versions   background jobs
GET    .../projects/{id}/assets/{aid}/overview | strip | wave    what a timeline draws of a file
POST   .../projects/{id}/uploads, PUT .../{uid}, POST .../{uid}/complete
POST   .../projects/{id}/assets                           a file already in the folder
"""

from __future__ import annotations

import uuid
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

import anyio
from fastapi import APIRouter, Header, Path, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.studio import (
    HIDDEN,
    AssetIdPath,
    FilesDep,
    Heavy,
    ProjectId,
    StudioRoute,
    asset_out,
)
from app.api.v1.studio_context import TaskHeader
from app.auth.deps import DbSession
from app.models.studio import StudioAsset, StudioJob, StudioRevision
from app.schemas.studio import (
    StudioAssetIn,
    StudioClipsOut,
    StudioCutIn,
    StudioEditOut,
    StudioEditsIn,
    StudioJobOut,
    StudioOutlineOut,
    StudioOverviewOut,
    StudioPartIn,
    StudioPartOut,
    StudioPatchesIn,
    StudioPatchOut,
    StudioPatchPreviewOut,
    StudioProjectNewIn,
    StudioProjectNewOut,
    StudioProxyIn,
    StudioRenderIn,
    StudioRenderOut,
    StudioRenderPlanOut,
    StudioRevisionSummary,
    StudioUploadDone,
    StudioUploadIn,
    StudioUploadOut,
    StudioVersionIn,
    StudioVersionSettings,
)
from app.studio import (
    context,
    creative_delivery,
    edits,
    jobs,
    native,
    overview,
    patches,
    projects,
    rendering,
    renders,
    uploads,
)
from app.studio.access import BrandContext, CanEdit, CanView
from app.studio.documents import hash_obj, lengths_of, validate_timeline
from app.studio.errors import StudioError
from app.studio.files import StudioFiles, require_available
from app.studio.settings import StudioSettings, StudioSettingsDep

router = APIRouter(prefix="/v1/studio", tags=["studio"], route_class=StudioRoute)
PROJECT = "/brands/{brand}/projects/{project_id}"
RevisionNo = Annotated[int, Path(ge=1)]
UploadId = Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")]
MAX_OPEN_FILES = 100
MAX_OPEN_LONG = 5  # work that may take many minutes each: graphics and speech
BINARY = {"type": "string", "format": "binary"}


# --- new projects ----------------------------------------------------------------------------


@router.post(
    "/brands/{brand}/projects",
    response_model=StudioProjectNewOut,
    status_code=201,
    responses={200: {"model": StudioProjectNewOut, "description": "Created before"}},
    openapi_extra=HIDDEN,
)
async def create_project(
    body: StudioProjectNewIn, response: Response, ctx: CanEdit, db: DbSession
) -> Any:
    """Start a native project. Its files are uploaded to it afterwards."""
    timeline = body.timeline
    if timeline is None:
        assert body.title is not None
        timeline = native.blank(
            ctx.brand, f"prj_{uuid.uuid4().hex[:12]}", body.title, fps=body.fps,
            aspect=body.aspect, brief=body.brief,
        )  # fmt: skip
    rev, created = await native.create(db, ctx.brand, timeline, ctx.user_id)
    if created:
        ctx.record(db, "project_created", project=rev.project_id)
    out = StudioProjectNewOut(
        project_id=rev.project_id,
        revision=StudioRevisionSummary.model_validate(rev),
        created=created,
    )
    await db.commit()
    if not created:
        response.status_code = 200
    return out


# --- edits -----------------------------------------------------------------------------------


async def _revised(
    db: AsyncSession, ctx: BrandContext, project_id: str,
    body: StudioEditsIn | StudioPatchesIn | StudioCutIn, what: str,
    task_id: uuid.UUID | None = None, **changes: Any,
) -> StudioEditOut:  # fmt: skip
    base = body.base_revision
    task = await context.working(db, ctx.brand, project_id, task_id)
    old = await projects.get_revision(db, ctx.brand, project_id, base)
    if task is not None and "timeline" in changes:
        await anyio.to_thread.run_sync(context.check_scope, task, old.timeline, changes["timeline"])
    elif task is not None and task.scene_ids is not None:
        raise StudioError(422, "task_out_of_scope", "This task may change its scenes only.")
    rev, created, ended = await projects.revise(
        db,
        ctx.brand,
        project_id,
        base_revision=base,
        actor=ctx.user_id,
        note=body.note,
        expect_approval=projects.said(body),
        **changes,
    )
    changed: list[str] = []
    if created:
        assets = await projects.get_assets(db, ctx.brand, project_id)
        before = {p.key for p in renders.parts_of(old, assets)}
        changed = [p.id for p in renders.parts_of(rev, assets) if p.key not in before]
        if task is not None:
            context.edited(task, rev)
        if wish := getattr(body, "correction", "").strip():
            await context.correct(
                db, ctx.brand, project_id, actor=ctx.user_id, task=task, request=wish,
                how="agent" if task else "person", result=body.note, revision=rev.number,
            )  # fmt: skip
        ctx.record(
            db,
            "revision_created",
            project=project_id,
            revision=rev.number,
            content_hash=rev.content_hash,
            changed=[what],
            approvals_ended=[str(a) for a in ended],
            **({"task": str(task.id)} if task else {}),
        )
        await db.flush()
    out = StudioEditOut(
        revision=StudioRevisionSummary.model_validate(rev), created=created, changed_parts=changed
    )
    await db.commit()
    return out


async def _timeline(db: AsyncSession, brand: str, pid: str, number: int) -> dict[str, Any]:
    rev = await projects.get_revision(db, brand, pid, number)
    if rev.timeline is None:
        raise StudioError(422, "flattened_project", "A flattened video has no native timeline.")
    return rev.timeline


@router.post(PROJECT + "/edits", response_model=StudioEditOut, openapi_extra=HIDDEN)
async def edit_timeline(
    project_id: ProjectId, body: StudioEditsIn, ctx: CanEdit, db: DbSession,
    x_studio_task: TaskHeader = None,
) -> Any:  # fmt: skip
    """Change scenes, clips, tracks or document fields of a native project. All or nothing; ends
    the active approval."""
    old = await _timeline(db, ctx.brand, project_id, body.base_revision)
    new = await anyio.to_thread.run_sync(edits.apply, old, body.edits)
    await anyio.to_thread.run_sync(creative_delivery.keep_editable, old, new)
    return await _revised(db, ctx, project_id, body, "timeline", x_studio_task, timeline=new)


async def _patched(
    db: AsyncSession, brand: str, pid: str, body: StudioPatchesIn
) -> tuple[dict[str, Any], dict[str, Any], dict[str, StudioAsset]]:
    """(timeline before, after, the project's assets)."""
    old = await _timeline(db, brand, pid, body.base_revision)
    assets = await projects.get_assets(db, brand, pid)
    lengths = lengths_of(assets)

    def info(asset_id: str) -> dict[str, Any] | None:
        return {"seconds": lengths.get(asset_id)} if asset_id in assets else None

    new = await anyio.to_thread.run_sync(patches.apply, old, body.patches, body.scope, info)
    return old, new, assets


@router.post(PROJECT + "/patches", response_model=StudioPatchOut, openapi_extra=HIDDEN)
async def patch_timeline(
    project_id: ProjectId, body: StudioPatchesIn, ctx: CanEdit, db: DbSession,
    x_studio_task: TaskHeader = None,
) -> Any:  # fmt: skip
    """Apply the editor's patches, all or none, within their scope. Uses no AI; ends the active
    approval."""
    old, new, _ = await _patched(db, ctx.brand, project_id, body)
    await anyio.to_thread.run_sync(creative_delivery.keep_editable, old, new)
    out = await _revised(db, ctx, project_id, body, "timeline", x_studio_task, timeline=new)
    known = {row["id"] for field in ("scenes", "clips") for row in old[field]}
    return StudioPatchOut(
        **out.model_dump(),
        new_scenes=[s["id"] for s in new["scenes"] if s["id"] not in known],
        new_clips=[c["id"] for c in new["clips"] if c["id"] not in known],
    )


@router.post(
    PROJECT + "/patches/preview", response_model=StudioPatchPreviewOut, openapi_extra=HIDDEN
)
async def preview_patches(
    project_id: ProjectId, body: StudioPatchesIn, ctx: CanView, db: DbSession
) -> Any:
    """Try patches without saving anything: the problem, or what would be made again."""
    try:
        old, new, assets = await _patched(db, ctx.brand, project_id, body)
        seconds = lengths_of(assets)
        await anyio.to_thread.run_sync(
            validate_timeline, new, ctx.brand, project_id, set(assets), seconds
        )
    except StudioError as exc:
        if exc.status == 404 or exc.code == "flattened_project":
            raise
        return StudioPatchPreviewOut(
            ok=False, problem=exc.message, problem_code=exc.code, changed_parts=[], kept_parts=[],
            frames=None,
        )  # fmt: skip
    rev = await projects.get_revision(db, ctx.brand, project_id, body.base_revision)
    before = {p.key for p in renders.parts_of(rev, assets, old)}
    after = renders.parts_of(rev, assets, new)
    return StudioPatchPreviewOut(
        ok=True, problem=None, problem_code=None,
        changed_parts=[p.id for p in after if p.key not in before],
        kept_parts=[p.id for p in after if p.key in before],
        frames=sum(s["duration"] for s in new["scenes"]),
    )  # fmt: skip


@router.post(PROJECT + "/cuts", response_model=StudioEditOut, openapi_extra=HIDDEN)
async def cut_video(
    project_id: ProjectId, body: StudioCutIn, ctx: CanEdit, db: DbSession,
    studio: StudioSettingsDep, x_studio_task: TaskHeader = None,
) -> Any:  # fmt: skip
    """Keep only these frames of a flattened video. The imported file never changes."""
    rev = await projects.get_revision(db, ctx.brand, project_id, body.base_revision)
    if rev.timeline is not None or rev.video_asset_id is None:
        raise StudioError(422, "native_project", "Edit the scenes of a native project instead.")
    source = (await projects.get_assets(db, ctx.brand, project_id, [rev.video_asset_id]))[
        rev.video_asset_id
    ]
    edit = renders.frame_edit(source, body.segments, studio.STUDIO_RENDER_MAX_SECONDS)
    return await _revised(db, ctx, project_id, body, "cuts", x_studio_task, frame_edit=edit)


@router.get(
    PROJECT + "/revisions/{number}/outline", response_model=StudioOutlineOut, openapi_extra=HIDDEN
)
async def get_outline(
    project_id: ProjectId, number: RevisionNo, ctx: CanView, db: DbSession
) -> Any:
    """A native timeline without its clips."""
    out = edits.outline(await _timeline(db, ctx.brand, project_id, number))
    return StudioOutlineOut(revision=number, schema_version=out.pop("schema"), **out)


@router.get(
    PROJECT + "/revisions/{number}/clips", response_model=StudioClipsOut, openapi_extra=HIDDEN
)
async def get_clips(
    project_id: ProjectId,
    number: RevisionNo,
    ctx: CanView,
    db: DbSession,
    scene_id: Annotated[str | None, Query(max_length=120)] = None,
    track_id: Annotated[str | None, Query(max_length=120)] = None,
    without_scene: bool = False,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> Any:
    """Clips of one scene or track, or those that belong to no scene."""
    rows = edits.clips_of(
        await _timeline(db, ctx.brand, project_id, number),
        scene_id=scene_id,
        track_id=track_id,
        everywhere=without_scene,
    )
    return StudioClipsOut(total=len(rows), items=rows[offset : offset + limit])


# --- renders ---------------------------------------------------------------------------------


@router.get(
    PROJECT + "/revisions/{number}/render-plan",
    response_model=StudioRenderPlanOut,
    openapi_extra=HIDDEN,
)
async def render_plan(
    project_id: ProjectId,
    number: RevisionNo,
    ctx: CanView,
    db: DbSession,
    files: FilesDep,
    studio: StudioSettingsDep,
) -> Any:
    """What an export of this revision needs, and which parts of it exist already."""
    rev = await projects.get_revision(db, ctx.brand, project_id, number)
    assets = await projects.get_assets(db, ctx.brand, project_id)
    plan = renders.plan(rev, assets)
    export: StudioAsset | None
    if plan.mode == "original":
        export = assets[str(rev.video_asset_id)]
    else:
        export = await renders.export_of(db, files, ctx.brand, project_id, plan.visual_hash)
    ready, drawings, editor = await anyio.to_thread.run_sync(
        _parts, files, ctx.brand, rev, assets, plan, studio
    )
    if export is not None:  # it stays as it was drawn, whatever draws here now
        editor = (export.meta or {}).get("editor")
    return StudioRenderPlanOut(
        revision=number,
        mode=plan.mode,
        visual_hash=plan.visual_hash,
        fps=None if plan.mode == "original" else str(plan.fps),
        width=plan.width,
        height=plan.height,
        frames=plan.frames,
        parts=[
            StudioPartOut(
                id=p.id, kind=p.kind, key=p.key, frames=p.frames,
                scene_id=p.scene_id, ready=p.key in ready,
                drawable=None if (d := drawings.get(p.id)) is None else d == (),
                unsupported=list(d or ()),
            )
            for p in plan.parts
        ],
        compositor=editor,
        export=asset_out(export) if export else None,
    )  # fmt: skip


def _parts(
    files: StudioFiles, brand: str, rev: StudioRevision, assets: dict[str, StudioAsset],
    plan: renders.Plan, studio: StudioSettings,
) -> tuple[set[str], dict[str, tuple[str, ...]], str | None]:  # fmt: skip
    """(keys that exist, {part: what stands in the way of making it here}, the version of the
    editor's code that would draw)."""
    by = renders.maker(files, studio)
    ready = {p.key for p in plan.parts if renders.ready(files, brand, p.key, by) is not None}
    if plan.mode != "native":
        return ready, {}, None
    if not by.on:
        off = "engine_offline" if studio.STUDIO_COMPOSITOR_ENABLED else "compositor_off"
        return ready, {p.id: (off,) for p in plan.parts}, None
    return ready, {p.id: renders.drawing(rev, assets, p, by) for p in plan.parts}, by.editor


@router.post(
    PROJECT + "/renders",
    response_model=StudioRenderOut,
    status_code=202,
    responses={200: {"model": StudioRenderOut, "description": "The video exists already"}},
    openapi_extra=HIDDEN,
    dependencies=[Heavy],
)
async def start_render(
    project_id: ProjectId,
    body: StudioRenderIn,
    response: Response,
    ctx: CanEdit,
    db: DbSession,
    files: FilesDep,
    studio: StudioSettingsDep,
) -> Any:
    """Export a revision. 200 with the video when it exists already, else 202 with a job."""
    export, job, created = await renders.submit(
        db, files, brand=ctx.brand, project_id=project_id, revision=body.revision,
        idempotency_key=body.idempotency_key, actor=ctx.user_id,
        max_seconds=studio.STUDIO_RENDER_MAX_SECONDS,
        by=await anyio.to_thread.run_sync(renders.maker, files, studio),
    )  # fmt: skip
    if created:
        assert job is not None
        ctx.record(
            db, "render_requested", project=project_id, revision=body.revision, job=str(job.id)
        )
    out = StudioRenderOut(
        export=asset_out(export) if export else None,
        job=StudioJobOut.model_validate(job) if job else None,
    )
    await db.commit()
    if export is not None:
        response.status_code = 200
    return out


async def queue_work(
    db: AsyncSession, ctx: BrandContext, project_id: str, kind: str,
    payload: dict[str, Any], *, repeat: bool = False, key: str | None = None,
    priority: int = 0, max_attempts: int = 3, rest: timedelta | None = None,
    active: bool = True, max_open: int = MAX_OPEN_FILES,
) -> StudioJob:  # fmt: skip
    """The request itself is the idempotency key: asking twice for the same is one job.

    `repeat`: the result may have been removed since, so a finished job may run again; it
    returns at once when the result is still there. `key`: names work that must happen once,
    whatever the request says. `rest`: how long failed work is left alone; until then its failed
    job is the answer. The project is locked, so that nobody archives it in between;
    `active` False: this work may be done for an archived one too."""
    await projects.get_project(db, ctx.brand, project_id, lock=True, active=active)
    job, created = await jobs.submit(
        db,
        brand=ctx.brand,
        project_id=project_id,
        kind=kind,
        payload=payload,
        idempotency_key=key or hash_obj([project_id, payload]),
        created_by=ctx.user_id,
        max_open=max_open,
        priority=priority,
        max_attempts=max_attempts,
    )
    resting = (
        rest is not None
        and job.status == "failed"
        and job.finished_at is not None
        and datetime.now(UTC) - job.finished_at < rest
    )
    if (
        not created
        and not resting
        and (job.status in ("failed", "cancelled") or (repeat and job.status == "succeeded"))
    ):
        # These keys describe the work itself: asking again means trying again.
        job = await jobs.again(db, job)
    if created:
        ctx.record(db, f"{kind}_requested", project=project_id, job=str(job.id))
    await db.commit()
    return job


@router.post(
    PROJECT + "/parts",
    response_model=StudioJobOut,
    status_code=202,
    openapi_extra=HIDDEN,
    dependencies=[Heavy],
)
async def deliver_part(
    project_id: ProjectId, body: StudioPartIn, ctx: CanEdit, db: DbSession
) -> Any:
    """Use a registered file as one part of a native project's export. It must have exactly the
    part's size, frame rate and number of frames."""
    await projects.get_project(db, ctx.brand, project_id, active=True)
    rev: StudioRevision = await projects.get_revision(db, ctx.brand, project_id, body.revision)
    assets = await projects.get_assets(db, ctx.brand, project_id)
    if body.asset_id not in assets:
        raise StudioError(404, "asset_not_found", "This asset is not in this project.")
    part = next((p for p in renders.plan(rev, assets).parts if p.id == body.part), None)
    if part is None or part.key != body.key or rev.timeline is None:
        raise StudioError(409, "part_outdated", "This part changed; read the render plan again.")
    return await queue_work(
        db,
        ctx,
        project_id,
        "part",
        body.model_dump(),
        repeat=True,
    )


@router.post(
    PROJECT + "/proxies",
    response_model=StudioJobOut,
    status_code=202,
    openapi_extra=HIDDEN,
    dependencies=[Heavy],
)
async def make_proxy(
    project_id: ProjectId, body: StudioProxyIn, ctx: CanEdit, db: DbSession
) -> Any:
    """Make a small copy of a video for the editor (540 pixels, a key frame every second)."""
    await projects.get_project(db, ctx.brand, project_id, active=True)
    source = (await projects.get_assets(db, ctx.brand, project_id, [body.asset_id]))[body.asset_id]
    if not source.media_type.startswith("video/"):
        raise StudioError(422, "not_a_video", "A proxy is made of a video.")
    return await queue_work(
        db,
        ctx,
        project_id,
        "proxy",
        body.model_dump(),
        repeat=True,
    )


@router.post(
    PROJECT + "/versions",
    response_model=StudioJobOut,
    status_code=202,
    openapi_extra=HIDDEN,
    dependencies=[Heavy],
)
async def make_version(
    project_id: ProjectId, body: StudioVersionIn, ctx: CanEdit, db: DbSession
) -> Any:
    """Make a finished video smaller, or give it another quality or codec, to download it. What is
    approved and posted stays the export."""
    await projects.get_project(db, ctx.brand, project_id, active=True)
    source = (await projects.get_assets(db, ctx.brand, project_id, [body.asset_id]))[body.asset_id]
    if source.role not in ("original_video", "export") or (source.meta or {}).get("versionOf"):
        raise StudioError(422, "not_an_export", "Choose the project's video or an export of it.")
    require_available(source)
    most = rendering.short_side(source)
    if not most:
        raise StudioError(422, "unreadable_media", "The size of this video is not known.")
    if most < 240:
        raise StudioError(422, "video_too_small", "This video is too small for another version.")
    if not source.meta["media"].get("squarePixels", True):
        raise StudioError(422, "unusual_pixels", "This video's pixels are not square.")
    if body.side is not None and body.side > most:
        raise StudioError(422, "larger_than_video", f"The video has {most} pixels on that side.")
    wish = StudioVersionSettings(
        side=body.side or min(most, 2160), quality=body.quality, codec=body.codec
    )
    return await queue_work(
        db, ctx, project_id, "version", {"asset_id": source.id, **wish.model_dump()}, repeat=True
    )


@router.post(
    PROJECT + "/overviews",
    response_model=StudioJobOut,
    status_code=202,
    openapi_extra=HIDDEN,
    dependencies=[Heavy],
)
async def make_overview(
    project_id: ProjectId, body: StudioProxyIn, ctx: CanEdit, db: DbSession
) -> Any:
    """Make the small pictures and the loudness of a video or sound for the timeline. New files get
    theirs without being asked."""
    await projects.get_project(db, ctx.brand, project_id, active=True)
    source = (await projects.get_assets(db, ctx.brand, project_id, [body.asset_id]))[body.asset_id]
    if overview.strip_of(source) is None and overview.wave_of(source) is None:
        raise StudioError(422, "no_overview", "Only videos and sounds have an overview.")
    require_available(source)
    return await queue_work(
        db, ctx, project_id, "overview", body.model_dump(), repeat=True,
        priority=overview.PRIORITY, max_attempts=overview.ATTEMPTS, rest=overview.REST,
    )  # fmt: skip


@router.get(
    PROJECT + "/assets/{asset_id}/overview",
    response_model=StudioOverviewOut,
    openapi_extra=HIDDEN,
)
async def get_overview(
    project_id: ProjectId, asset_id: AssetIdPath, ctx: CanView, db: DbSession, files: FilesDep
) -> Any:
    """What the timeline can draw of this file, and whether it exists yet."""
    asset = (await projects.get_assets(db, ctx.brand, project_id, [asset_id]))[asset_id]
    await db.commit()
    strip, wave = overview.strip_of(asset), overview.wave_of(asset)
    drawn, heard = await anyio.to_thread.run_sync(overview.ready, files, asset)
    base = f"/api/v1/studio/brands/{ctx.brand}/projects/{project_id}/assets/{asset_id}"
    return {
        "ready": bool(strip or wave) and drawn == bool(strip) and heard == bool(wave),
        "strip": {**asdict(strip), "url": f"{base}/strip", "ready": drawn} if strip else None,
        "wave": {**asdict(wave), "url": f"{base}/wave", "ready": heard} if wave else None,
    }


async def _made(
    files: StudioFiles, brand: str, key: str | None, suffix: str, kind: str, have: str | None
) -> Response:
    if key is None or await anyio.to_thread.run_sync(files.cached, brand, key, suffix) is None:
        raise StudioError(404, "overview_missing", "This has not been made yet.")
    headers = {
        "ETag": f'"{key}"',
        "Cache-Control": "private, max-age=86400",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
    }
    if have is not None and have.strip() == headers["ETag"]:
        return Response(status_code=304, headers=headers)
    data = await anyio.to_thread.run_sync(files.piece, brand, key, suffix)
    return Response(data, media_type=kind, headers=headers)


@router.get(
    PROJECT + "/assets/{asset_id}/strip",
    response_class=Response,
    openapi_extra=HIDDEN,
)
async def get_strip(
    project_id: ProjectId, asset_id: AssetIdPath, ctx: CanView, db: DbSession, files: FilesDep,
    if_none_match: Annotated[str | None, Header()] = None,
) -> Response:  # fmt: skip
    """The small pictures of a video, as one JPEG."""
    asset = (await projects.get_assets(db, ctx.brand, project_id, [asset_id]))[asset_id]
    await db.commit()
    part = overview.strip_of(asset)
    return await _made(
        files, ctx.brand, part.key if part else None, ".jpg", "image/jpeg", if_none_match
    )  # fmt: skip


@router.get(
    PROJECT + "/assets/{asset_id}/wave",
    response_class=Response,
    openapi_extra=HIDDEN,
)
async def get_wave(
    project_id: ProjectId, asset_id: AssetIdPath, ctx: CanView, db: DbSession, files: FilesDep,
    if_none_match: Annotated[str | None, Header()] = None,
) -> Response:  # fmt: skip
    """The loudness of a video or sound, one byte for each step."""
    asset = (await projects.get_assets(db, ctx.brand, project_id, [asset_id]))[asset_id]
    await db.commit()
    part = overview.wave_of(asset)
    return await _made(
        files,
        ctx.brand,
        part.key if part else None,
        ".wave",
        "application/octet-stream",
        if_none_match,
    )


# --- files -----------------------------------------------------------------------------------


def _owner(ctx: BrandContext, project_id: str) -> dict[str, str]:
    return {"brand": ctx.brand, "project": project_id, "user": str(ctx.user_id)}


@router.post(
    PROJECT + "/uploads", response_model=StudioUploadOut, status_code=201, openapi_extra=HIDDEN
)
async def start_upload(
    project_id: ProjectId,
    body: StudioUploadIn,
    request: Request,
    ctx: CanEdit,
    db: DbSession,
    files: FilesDep,
) -> StudioUploadOut:
    """Begin to upload a new file. Send it with PUT in pieces, then complete it."""
    await projects.get_project(db, ctx.brand, project_id, active=True)
    await db.commit()
    uid = await uploads.begin(
        request.app.state.redis, files, _owner(ctx, project_id), body.model_dump()
    )
    redis = request.app.state.redis
    rec = await uploads.find(redis, uid, _owner(ctx, project_id))
    return StudioUploadOut(**await uploads.state(redis, files, uid, rec))


@router.get(PROJECT + "/uploads/{upload_id}", response_model=StudioUploadOut, openapi_extra=HIDDEN)
async def get_upload(
    project_id: ProjectId, upload_id: UploadId, request: Request, ctx: CanEdit, files: FilesDep
) -> StudioUploadOut:
    """Where to go on after an interruption."""
    redis = request.app.state.redis
    rec = await uploads.find(redis, upload_id, _owner(ctx, project_id))
    return StudioUploadOut(**await uploads.state(redis, files, upload_id, rec))


@router.put(
    PROJECT + "/uploads/{upload_id}",
    response_model=StudioUploadOut,
    openapi_extra=HIDDEN
    | {
        "requestBody": {
            "required": True,
            "content": {"application/octet-stream": {"schema": BINARY}},
        }
    },
)  # fmt: skip
async def upload_piece(
    project_id: ProjectId,
    upload_id: UploadId,
    offset: Annotated[int, Query(ge=0)],
    request: Request,
    ctx: CanEdit,
    db: DbSession,
    files: FilesDep,
) -> StudioUploadOut:
    """One piece, as the raw body. A 409 `upload_offset` names the byte to go on from. In an
    upload with `pieces` any missing one is taken, and sending one again does no harm."""
    redis, owner = request.app.state.redis, _owner(ctx, project_id)
    rec = await uploads.find(redis, upload_id, owner)
    await db.commit()  # no connection is held while the body arrives
    if rec.get("job"):
        raise StudioError(409, "upload_complete", "This upload is complete.")
    if rec.get("pieces"):
        await uploads.put_piece(redis, files, upload_id, owner, rec, offset, request.stream())
    else:
        data = bytearray()
        async for chunk in request.stream():
            data += chunk
            if len(data) > files.piece_bytes:
                raise StudioError(413, "invalid_piece", "The piece is too large.")
        await anyio.to_thread.run_sync(
            uploads.append, files, upload_id, offset, bytes(data), rec["bytes"]
        )
    return StudioUploadOut(**await uploads.state(redis, files, upload_id, rec))


@router.post(
    PROJECT + "/uploads/{upload_id}/complete",
    response_model=StudioJobOut,
    status_code=202,
    openapi_extra=HIDDEN,
)
async def complete_upload(
    project_id: ProjectId,
    upload_id: UploadId,
    request: Request,
    ctx: CanEdit,
    db: DbSession,
    files: FilesDep,
    body: StudioUploadDone | None = None,
) -> Any:
    """Check and register the uploaded file. The job's result names the new asset, or the one
    that already has this content. Asking again answers with the same job."""
    redis = request.app.state.redis
    rec = await uploads.find(redis, upload_id, _owner(ctx, project_id))
    if rec.get("job"):
        job = await jobs.get(db, ctx.brand, uuid.UUID(rec["job"]))
        if job.status in ("failed", "cancelled"):  # asking again means trying again
            if not await anyio.to_thread.run_sync(uploads.waiting, files, upload_id):
                await uploads.close(redis, upload_id, rec)
                raise StudioError(404, "upload_not_found", "This upload's file is gone.")
            job = await jobs.again(db, job)
            await db.commit()
        return job
    now = await uploads.state(redis, files, upload_id, rec)
    if now["offset"] != rec["bytes"]:
        raise StudioError(409, "upload_offset", f"Continue at byte {now['offset']}.")
    if body is not None and body.sha256 is not None:
        if rec["sha256"] not in (None, body.sha256):
            raise StudioError(422, "checksum_mismatch", "The file does not match its checksum.")
        rec["sha256"] = body.sha256
    if rec.get("pieces") and rec["sha256"] is None:
        raise StudioError(422, "checksum_required", "Completing this upload needs its checksum.")
    payload = {k: rec[k] for k in ("filename", "role", "sha256", "license", "attribution")}
    payload |= {"upload": upload_id, "asset_id": f"up-{upload_id}"}
    # One check per upload, also when two requests complete it at the same moment.
    job = await queue_work(db, ctx, project_id, "asset", payload, key=f"upload:{upload_id}")
    await uploads.completed(redis, upload_id, rec, str(job.id))
    return job


@router.delete(PROJECT + "/uploads/{upload_id}", status_code=204, openapi_extra=HIDDEN)
async def abandon_upload(
    project_id: ProjectId,
    upload_id: UploadId,
    request: Request,
    ctx: CanEdit,
    db: DbSession,
    files: FilesDep,
) -> None:
    """Throw an unfinished upload away."""
    redis = request.app.state.redis
    rec = await uploads.find(redis, upload_id, _owner(ctx, project_id))
    if rec.get("job"):
        job = await jobs.get(db, ctx.brand, uuid.UUID(rec["job"]))
        if job.status not in ("failed", "cancelled"):
            raise StudioError(409, "upload_complete", "This upload is complete; cancel its check.")
    await uploads.close(redis, upload_id, rec)
    await anyio.to_thread.run_sync(uploads.discard, files, upload_id)


@router.post(
    PROJECT + "/assets", response_model=StudioJobOut, status_code=202, openapi_extra=HIDDEN
)
async def add_asset(project_id: ProjectId, body: StudioAssetIn, ctx: CanEdit, db: DbSession) -> Any:
    """Register a file that was put into the project's folder after the import."""
    p = await projects.get_project(db, ctx.brand, project_id, active=True)
    if p.folder is None:
        raise StudioError(409, "no_folder", "This project has no folder on the disk.")
    uploads.check_file(body.path, body.role)
    if (await projects.get_assets(db, ctx.brand, project_id)).get(body.asset_id):
        raise StudioError(409, "duplicate_asset", f"Asset {body.asset_id} already exists.")
    payload = body.model_dump(exclude={"path"}) | {"filename": body.path}
    return await queue_work(db, ctx, project_id, "asset", payload)
