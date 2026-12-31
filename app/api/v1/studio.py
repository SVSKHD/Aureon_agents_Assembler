"""Spasta Studio API: /api/v1/studio (docs/54-studio.md).

Access is per person and brand (app/studio/access.py) on top of the Spasta session and CSRF
checks. Services raise StudioError; `StudioRoute` answers {"detail": {"code", "message"}}.
Whole files are read in worker threads after the request's transaction has ended.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

import anyio
from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request, Response
from fastapi.responses import StreamingResponse
from fastapi.routing import APIRoute
from sqlalchemy import select

from app.api.ui import ui_meta, ui_module
from app.api.v1.ai import rate_limit
from app.auth.deps import AdminRequired, Current, DbSession, SettingsDep
from app.models.auth import User
from app.models.studio import (
    StudioApproval,
    StudioAsset,
    StudioBrand,
    StudioBrandGrant,
    StudioContentItem,
    StudioProject,
    StudioRevision,
    StudioSocialAccount,
)
from app.schemas.studio import (
    StudioAccountOut,
    StudioApprovalIn,
    StudioApprovalOut,
    StudioAssetOut,
    StudioBrandOut,
    StudioCampaignVersionIn,
    StudioChangesIn,
    StudioGrantIn,
    StudioGrantOut,
    StudioHealthOut,
    StudioImportIn,
    StudioJobOut,
    StudioProjectCampaign,
    StudioProjectOut,
    StudioProjectPage,
    StudioProjectSummary,
    StudioRevisionIn,
    StudioRevisionOut,
    StudioRevisionSummary,
)
from app.services import audit
from app.services.audit import ClientInfo
from app.studio import (
    creative_delivery,
    events,
    health,
    jobs,
    lifecycle,
    projects,
    protection,
    qa,
    sync,
)
from app.studio.access import BrandContext, BrandPath, CanApprove, CanEdit, CanView
from app.studio.documents import IDENT
from app.studio.errors import StudioError
from app.studio.files import StudioFiles
from app.studio.settings import StudioSettingsDep

MAX_OPEN_IMPORTS = 10


class StudioRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def call(request: Request) -> Response:
            try:
                return await handler(request)
            except StudioError as exc:
                raise HTTPException(exc.status, {"code": exc.code, "message": exc.message}) from exc

        return call


UI_MODULE = ui_module("studio", label="Spasta Studio", group="dev", icon="film", order=57)
router = APIRouter(prefix="/v1/studio", tags=["studio"], route_class=StudioRoute)
ProjectId = Annotated[str, Path(pattern=IDENT)]
AssetIdPath = Annotated[str, Path(pattern=IDENT)]
# Built for the ASTRA studio screens; the generic control centre never makes buttons of these.
HIDDEN: dict[str, Any] = ui_meta(danger="hidden")


def studio_files(settings: SettingsDep, studio: StudioSettingsDep) -> StudioFiles:
    return StudioFiles(settings, studio)


FilesDep = Annotated[StudioFiles, Depends(studio_files)]


def limited(bucket: str, per_minute: int) -> Any:
    """At most so many of these requests per person and minute, over all brands together. The
    budgets and queue limits are separate; this stops a script or a stuck button."""

    async def studio_limit(request: Request, current: Current) -> None:
        try:
            await rate_limit(request, current.user.id, per_minute, f"studio-{bucket}")
        except HTTPException:
            raise StudioError(429, "rate_limited", "Too many requests; wait a minute.") from None

    return Depends(studio_limit)


# Requests that cost money, that start work on the disk or CPU, and that talk to a platform.
Paid = limited("paid", 20)
Heavy = limited("heavy", 60)
Outside = limited("outside", 30)


@router.get("/health", response_model=StudioHealthOut, openapi_extra=HIDDEN)
async def studio_health(
    _: AdminRequired, db: DbSession, files: FilesDep, studio: StudioSettingsDep
) -> Any:
    """Whether Studio works: disk, worker, runner and waiting jobs. No secrets."""
    return await health.report(db, files, studio)


# --- brands and permissions -------------------------------------------------------------------


@router.get("/brands", response_model=list[StudioBrandOut], openapi_extra=HIDDEN)
async def list_brands(current: Current, db: DbSession) -> list[StudioBrandOut]:
    """The brands you have access to, and what you may do for each."""
    rows = await db.execute(
        select(StudioBrand, StudioBrandGrant.capabilities)
        .join(StudioBrandGrant, StudioBrandGrant.brand_id == StudioBrand.id)
        .where(StudioBrandGrant.user_id == current.user.id, StudioBrand.enabled)
        .order_by(StudioBrand.name)
    )
    return [StudioBrandOut(id=b.id, name=b.name, capabilities=caps) for b, caps in rows]


@router.get("/grants", response_model=list[StudioGrantOut], openapi_extra=HIDDEN)
async def list_grants(_: AdminRequired, db: DbSession) -> list[StudioGrantOut]:
    """Every person's permissions for every Studio brand."""
    rows = await db.execute(
        select(StudioBrandGrant, User.email)
        .join(User, User.id == StudioBrandGrant.user_id)
        .order_by(StudioBrandGrant.brand_id, User.email)
    )
    return [_grant(g, email) for g, email in rows]


def _grant(g: StudioBrandGrant, email: str) -> StudioGrantOut:
    return StudioGrantOut(
        brand_id=g.brand_id,
        user_id=g.user_id,
        email=email,
        capabilities=g.capabilities,
        granted_by=g.granted_by,
        created_at=g.created_at,
    )


@router.put("/brands/{brand}/grants/{user_id}", response_model=StudioGrantOut, openapi_extra=HIDDEN)
async def put_grant(
    brand: BrandPath,
    user_id: uuid.UUID,
    body: StudioGrantIn,
    request: Request,
    admin: AdminRequired,
    db: DbSession,
) -> StudioGrantOut:
    """Set one person's permissions for one brand ("view" is always included)."""
    user = await db.get(User, user_id)
    if user is None or await db.get(StudioBrand, brand) is None:
        raise StudioError(404, "not_found", "Unknown brand or person.")
    caps: list[str] = sorted({"view", *body.capabilities})
    g = await db.get(StudioBrandGrant, (brand, user_id), with_for_update=True)
    before = list(g.capabilities) if g else []
    if g is None:
        g = StudioBrandGrant(brand_id=brand, user_id=user_id, capabilities=caps)
        db.add(g)
    g.capabilities, g.granted_by = caps, admin.user.id
    audit.record(
        db,
        "studio.grant_set",
        ClientInfo.from_request(request),
        actor_user_id=admin.user.id,
        target_user_id=user_id,
        details={"brand": brand, "before": before, "after": caps},
    )
    await db.flush()
    await db.refresh(g)
    out = _grant(g, user.email)
    await db.commit()
    return out


@router.delete("/brands/{brand}/grants/{user_id}", status_code=204, openapi_extra=HIDDEN)
async def delete_grant(
    brand: BrandPath, user_id: uuid.UUID, request: Request, admin: AdminRequired, db: DbSession
) -> None:
    """Remove one person's access to one brand."""
    g = await db.get(StudioBrandGrant, (brand, user_id))
    if g is None:
        raise StudioError(404, "not_found", "This person has no access to this brand.")
    audit.record(
        db,
        "studio.grant_removed",
        ClientInfo.from_request(request),
        actor_user_id=admin.user.id,
        target_user_id=user_id,
        details={"brand": brand, "before": list(g.capabilities)},
    )
    await db.delete(g)
    await db.commit()


# --- imports and jobs --------------------------------------------------------------------------


@router.post(
    "/brands/{brand}/imports",
    response_model=StudioJobOut,
    status_code=202,
    openapi_extra=HIDDEN,
    dependencies=[Heavy],
)
async def start_import(body: StudioImportIn, ctx: CanEdit, db: DbSession) -> Any:
    """Register the finished folder projects/{brand}/{folder}; the Studio worker reads and
    hashes it. The job's result names the project."""
    job, created = await jobs.submit(
        db,
        brand=ctx.brand,
        kind="import",
        payload={"folder": body.folder},
        idempotency_key=body.idempotency_key,
        created_by=ctx.user_id,
        max_open=MAX_OPEN_IMPORTS,
    )
    if created:
        ctx.record(db, "import_requested", folder=body.folder, job=str(job.id))
    await db.commit()
    return job


@router.get("/brands/{brand}/jobs", response_model=list[StudioJobOut], openapi_extra=HIDDEN)
async def list_jobs(
    ctx: CanView,
    db: DbSession,
    kind: Annotated[str | None, Query(max_length=32)] = None,
    open_only: bool = False,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> Any:
    """This brand's background jobs, newest first."""
    return await jobs.list_jobs(db, ctx.brand, kind=kind, open_only=open_only, limit=limit)


@router.get(
    "/brands/{brand}/events",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}}}},
    openapi_extra=HIDDEN,
)
async def brand_events(
    request: Request,
    ctx: CanView,
    db: DbSession,
    last_event_id: Annotated[str | None, Header(max_length=64)] = None,
) -> StreamingResponse:
    """Server-Sent Events: `job` with the state of every open or changed job, live progress
    included, and `project` when a project got a new revision. Polling keeps working without it."""
    session, user = ctx.current.session.id, ctx.user_id
    await db.commit()  # the connection goes back; the stream opens its own for each look
    state = request.app.state
    return StreamingResponse(
        events.events(
            state.sessionmaker, state.redis, ctx.brand, session, user, last_event_id=last_event_id
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/brands/{brand}/jobs/{job_id}", response_model=StudioJobOut, openapi_extra=HIDDEN)
async def get_job(job_id: uuid.UUID, ctx: CanView, db: DbSession) -> Any:
    """One background job."""
    return await jobs.get(db, ctx.brand, job_id)


@router.post(
    "/brands/{brand}/jobs/{job_id}/cancel", response_model=StudioJobOut, openapi_extra=HIDDEN
)
async def cancel_job(job_id: uuid.UUID, ctx: CanEdit, db: DbSession) -> Any:
    """Cancel a waiting job, or ask a running one to stop."""
    job = await jobs.cancel(db, ctx.brand, job_id)
    ctx.record(db, "job_cancelled", job=str(job.id), kind=job.kind)
    await db.commit()
    return job


# --- projects ----------------------------------------------------------------------------------


def _summary(p: StudioProject, r: StudioRevision) -> dict[str, Any]:
    return {
        "id": p.id,
        "brand_id": p.brand_id,
        "title": r.title,
        "state": p.state,
        "current_revision": p.current_revision,
        "render_required": r.render_required,
        "native": r.timeline_validation != "flattened",
        "video_asset_id": r.video_asset_id,
        "cover_asset_id": r.cover_asset_id,
        "created_at": p.created_at,
        "updated_at": p.updated_at,
    }


def asset_out(a: StudioAsset) -> StudioAssetOut:
    gone = a.purged_at is not None or a.quarantined_at is not None
    return StudioAssetOut(
        id=a.id,
        role=a.role,
        origin=a.origin,
        media_type=a.media_type,
        sha256=a.sha256,
        bytes=a.bytes,
        license=a.license,
        attribution=a.attribution,
        available=not gone,
        archived=a.quarantined_at is not None and a.purged_at is None,
        media=a.meta.get("media"),
        visual_hash=a.visual_hash,
        proxy_of=a.meta.get("proxyOf"),
        version_of=a.meta.get("versionOf"),
        version=a.meta.get("settings") if a.meta.get("versionOf") else None,
        url=None
        if gone
        else f"/api/v1/studio/brands/{a.brand_id}/projects/{a.project_id}/assets/{a.id}/content",
    )


def _campaign(i: StudioContentItem) -> StudioProjectCampaign:
    source, _, path = i.source_key.partition(":")
    waiting = i.synced.get("waiting")
    return StudioProjectCampaign(
        content_id=i.id, source=source, path=path, stage=i.stage, scheduled_at=i.scheduled_at,
        waiting_asset_id=waiting,
        current=waiting is None and i.synced.get("from", {}).get("video") == i.video_sha256,
    )  # fmt: skip


@router.get("/brands/{brand}/projects", response_model=StudioProjectPage, openapi_extra=HIDDEN)
async def list_projects(
    ctx: CanView,
    db: DbSession,
    state: Literal["active", "archived"] = "active",
    cursor: Annotated[str | None, Query(max_length=300)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
) -> StudioProjectPage:
    """Project summaries, last changed first. Timelines are only in a single revision."""
    rows, nxt = await projects.list_projects(db, ctx.brand, state=state, cursor=cursor, limit=limit)
    return StudioProjectPage(
        items=[StudioProjectSummary(**_summary(p, r)) for p, r in rows], next_cursor=nxt
    )


@router.get(
    "/brands/{brand}/projects/{project_id}", response_model=StudioProjectOut, openapi_extra=HIDDEN
)
async def get_project(project_id: ProjectId, ctx: CanView, db: DbSession) -> StudioProjectOut:
    """One project with its assets and active approval (the timeline is in its revision)."""
    p = await projects.get_project(db, ctx.brand, project_id)
    r = await projects.get_revision(db, ctx.brand, project_id, p.current_revision)
    assets = await projects.get_assets(db, ctx.brand, project_id)
    approval = await db.scalar(
        select(StudioApproval).where(
            StudioApproval.brand_id == ctx.brand,
            StudioApproval.project_id == project_id,
            StudioApproval.status == "active",
        )
    )
    item = await db.scalar(
        select(StudioContentItem).where(
            StudioContentItem.brand_id == ctx.brand, StudioContentItem.project_id == project_id
        )
    )
    return StudioProjectOut(
        **_summary(p, r),
        labels=p.labels,
        campaign=_campaign(item) if item else None,
        in_use=[] if p.state == "archived" else await protection.reasons(db, ctx.brand, project_id),
        caption=r.caption,
        content_hash=r.content_hash,
        assets=[asset_out(a) for a in assets.values()],
        approval=StudioApprovalOut.model_validate(approval) if approval else None,
    )


@router.post(
    "/brands/{brand}/projects/{project_id}/archive", response_model=StudioProjectSummary,
    openapi_extra=HIDDEN,
)  # fmt: skip
async def archive_project(project_id: ProjectId, ctx: CanEdit, db: DbSession) -> Any:
    """Put a project away: it becomes read-only and leaves the list. Nothing is deleted. Refused
    (409 `project_in_use`) while an approval, a waiting post, a running campaign or a job needs
    it."""
    p, changed = await protection.archive(db, ctx.brand, project_id)
    return await _put(ctx, db, p, "project_archived" if changed else None)


@router.post(
    "/brands/{brand}/projects/{project_id}/restore", response_model=StudioProjectSummary,
    openapi_extra=HIDDEN,
)  # fmt: skip
async def restore_project(project_id: ProjectId, ctx: CanEdit, db: DbSession) -> Any:
    """Bring an archived project back, as it was."""
    p, changed = await protection.restore(db, ctx.brand, project_id)
    return await _put(ctx, db, p, "project_restored" if changed else None)


async def _put(
    ctx: BrandContext, db: DbSession, p: StudioProject, event: str | None
) -> StudioProjectSummary:
    if event:
        ctx.record(db, event, project=p.id)
    r = await projects.get_revision(db, ctx.brand, p.id, p.current_revision)
    out = StudioProjectSummary(**_summary(p, r))
    await db.commit()
    return out


@router.post(
    "/brands/{brand}/projects/{project_id}/campaign-version", response_model=StudioRevisionOut,
    openapi_extra=HIDDEN,
)  # fmt: skip
async def take_campaign_version(
    project_id: ProjectId, body: StudioCampaignVersionIn, ctx: CanEdit, db: DbSession
) -> Any:
    """Continue with the campaign's newer video. Cuts of the older one end; your own title,
    caption and cover stay, and so does every older revision. Ends the active approval."""
    rev, created, ended = await sync.take(
        db, ctx.brand, project_id, base_revision=body.base_revision, actor=ctx.user_id,
        expect_approval=projects.said(body),
    )  # fmt: skip
    if created:
        ctx.record(
            db, "campaign_version_taken", project=project_id, revision=rev.number,
            approvals_ended=[str(a) for a in ended],
        )  # fmt: skip
    await db.commit()
    return rev


@router.get(
    "/brands/{brand}/projects/{project_id}/revisions",
    response_model=list[StudioRevisionSummary],
    openapi_extra=HIDDEN,
)
async def list_revisions(
    project_id: ProjectId,
    ctx: CanView,
    db: DbSession,
    before: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> Any:
    """The revision history, newest first."""
    await projects.get_project(db, ctx.brand, project_id)
    return await projects.list_revisions(db, ctx.brand, project_id, before=before, limit=limit)


@router.get(
    "/brands/{brand}/projects/{project_id}/revisions/{number}",
    response_model=StudioRevisionOut,
    openapi_extra=HIDDEN,
)
async def get_revision(
    project_id: ProjectId, number: Annotated[int, Path(ge=1)], ctx: CanView, db: DbSession
) -> Any:
    """One revision with its full timeline."""
    return await projects.get_revision(db, ctx.brand, project_id, number)


@router.post(
    "/brands/{brand}/projects/{project_id}/revisions",
    response_model=StudioRevisionOut,
    openapi_extra=HIDDEN,
)
async def create_revision(
    project_id: ProjectId, body: StudioRevisionIn, ctx: CanEdit, db: DbSession
) -> Any:
    """Save an edit as a new revision. Ends the project's active approval."""
    sent = body.model_fields_set
    changes: dict[str, Any] = {
        k: getattr(body, k)
        for k in ("title", "caption", "timeline")
        if k in sent and getattr(body, k) is not None
    }
    if "cover_asset_id" in sent:
        changes["cover_asset_id"] = body.cover_asset_id
    if "timeline" in changes:
        base = await projects.get_revision(db, ctx.brand, project_id, body.base_revision)
        await anyio.to_thread.run_sync(
            creative_delivery.keep_editable, base.timeline, changes["timeline"]
        )
    rev, created, ended = await projects.revise(
        db,
        ctx.brand,
        project_id,
        base_revision=body.base_revision,
        actor=ctx.user_id,
        note=body.note,
        expect_approval=projects.said(body),
        **changes,
    )
    if created:
        ctx.record(
            db,
            "revision_created",
            project=project_id,
            revision=rev.number,
            content_hash=rev.content_hash,
            changed=sorted(changes),
            approvals_ended=[str(a) for a in ended],
        )
    await db.commit()
    return rev


@router.get(
    "/brands/{brand}/projects/{project_id}/assets/{asset_id}/content",
    response_class=Response,
    responses={206: {"description": "Part of the file"}, 416: {"description": "Bad range"}},
    openapi_extra=HIDDEN,
)
async def asset_content(
    project_id: ProjectId,
    asset_id: AssetIdPath,
    ctx: CanView,
    db: DbSession,
    files: FilesDep,
    range_header: Annotated[str | None, Header(alias="Range")] = None,
    if_range: Annotated[str | None, Header()] = None,
) -> Response:
    """The file itself, with byte ranges for seeking."""
    asset = (await projects.get_assets(db, ctx.brand, project_id, [asset_id]))[asset_id]
    await db.commit()  # the connection goes back before the download starts
    return await anyio.to_thread.run_sync(files.serve, asset, range_header, if_range)


# --- approvals --------------------------------------------------------------------------------


@router.get(
    "/brands/{brand}/projects/{project_id}/approvals",
    response_model=list[StudioApprovalOut],
    openapi_extra=HIDDEN,
)
async def list_approvals(project_id: ProjectId, ctx: CanView, db: DbSession) -> Any:
    """Who approved what, newest first, ended approvals included."""
    await projects.get_project(db, ctx.brand, project_id)
    return list(
        await db.scalars(
            select(StudioApproval)
            .where(StudioApproval.brand_id == ctx.brand, StudioApproval.project_id == project_id)
            .order_by(StudioApproval.approved_at.desc())
            .limit(100)
        )
    )


async def _failed_checks(
    db: DbSession, brand: str, project_id: str, body: StudioApprovalIn
) -> list[str]:
    """Checks the video failed. They stop the approval unless the person accepts them."""
    rev = await projects.get_revision(db, brand, project_id, body.revision)
    assets = await projects.get_assets(db, brand, project_id)
    video = assets.get(body.video_asset_id or rev.video_asset_id or "")
    if video is None or (video.meta or {}).get("qa") is None:
        return []
    failed = [c["id"] for c in qa.report(rev, assets, video)[1] if c["status"] == "fail"]
    if failed and not body.accept_failed_checks:
        raise StudioError(409, "checks_failed", f"The video failed: {', '.join(failed)}.")
    return failed


@router.post(
    "/brands/{brand}/projects/{project_id}/approvals",
    response_model=StudioApprovalOut,
    status_code=201,
    openapi_extra=HIDDEN,
)
async def create_approval(
    project_id: ProjectId, body: StudioApprovalIn, ctx: CanApprove, db: DbSession, files: FilesDep
) -> Any:
    """Approve exactly this revision: its media bytes, title, caption and destinations."""
    artifact, media = await projects.build_artifact(
        db,
        ctx.brand,
        project_id,
        body.revision,
        video_asset_id=body.video_asset_id,
        destinations=[d.model_dump() for d in body.destinations],
    )
    failed = await _failed_checks(db, ctx.brand, project_id, body)
    await db.commit()  # no transaction is open while the files are read
    for a in media:
        await anyio.to_thread.run_sync(files.verify, a)
    approval, ended = await projects.approve(db, artifact, ctx.user_id, projects.said(body))
    ctx.record(
        db,
        "approved",
        project=project_id,
        revision=body.revision,
        approval=str(approval.id),
        artifact_hash=approval.artifact_hash,
        **({"despite_checks": failed} if failed else {}),
        approvals_ended=[str(a) for a in ended],
    )
    await db.commit()
    return approval


@router.delete(
    "/brands/{brand}/projects/{project_id}/approvals/{approval_id}",
    response_model=StudioApprovalOut,
    openapi_extra=HIDDEN,
)
async def withdraw_approval(
    project_id: ProjectId, approval_id: uuid.UUID, ctx: CanApprove, db: DbSession
) -> Any:
    """Take an approval back. Nothing more can be published under it."""
    a = await projects.withdraw(db, ctx.brand, project_id, approval_id, ctx.user_id)
    ctx.record(db, "approval_withdrawn", project=project_id, approval=str(a.id))
    await db.commit()
    return a


@router.post(
    "/brands/{brand}/projects/{project_id}/changes", status_code=204, response_class=Response,
    openapi_extra=HIDDEN,
)  # fmt: skip
async def request_changes(
    project_id: ProjectId, body: StudioChangesIn, ctx: CanApprove, db: DbSession
) -> Response:
    """Send a version back with what should change. Saving another version answers it."""
    await lifecycle.request_changes(
        db, ctx.brand, project_id, body.revision, body.note, ctx.user_id, datetime.now(UTC)
    )
    ctx.record(db, "changes_requested", project=project_id, revision=body.revision)
    await db.commit()
    return Response(status_code=204)


@router.get("/brands/{brand}/accounts", response_model=list[StudioAccountOut], openapi_extra=HIDDEN)
async def list_accounts(ctx: CanView, db: DbSession) -> Any:
    """This brand's publishing accounts. Tokens are never returned."""
    return list(
        await db.scalars(
            select(StudioSocialAccount)
            .where(StudioSocialAccount.brand_id == ctx.brand)
            .order_by(StudioSocialAccount.platform, StudioSocialAccount.username)
        )
    )
