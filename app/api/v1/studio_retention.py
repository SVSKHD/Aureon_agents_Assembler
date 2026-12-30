"""Studio disk space: archiving videos after publishing, and restoring them (docs/54-studio.md).

No route deletes a file. Deleting happens at night, only for archived files, after
STUDIO_QUARANTINE_DAYS and only with STUDIO_RETENTION_ENABLED.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter

from app.api.v1.studio import HIDDEN, Heavy, ProjectId, StudioRoute
from app.auth.deps import AdminRequired, DbSession
from app.models.studio import StudioBrand
from app.schemas.studio import (
    StudioBackupIn,
    StudioBackupOut,
    StudioJobOut,
    StudioKeepIn,
    StudioMediaJobIn,
    StudioMediaState,
    StudioRetentionIn,
    StudioRetentionOut,
)
from app.studio import copies, jobs, projects, retention
from app.studio.access import BrandContext, CanEdit, CanPublish, CanView
from app.studio.errors import StudioError
from app.studio.settings import StudioSettings, StudioSettingsDep

router = APIRouter(prefix="/v1/studio", tags=["studio"], route_class=StudioRoute)


def _policy(b: StudioBrand | None, studio: StudioSettings) -> StudioRetentionOut:
    assert b is not None
    return StudioRetentionOut(
        days=b.retention_days,
        quarantine_days=studio.STUDIO_QUARANTINE_DAYS,
        enabled=studio.STUDIO_RETENTION_ENABLED,
    )


@router.get("/brands/{brand}/retention", response_model=StudioRetentionOut, openapi_extra=HIDDEN)
async def get_retention(
    ctx: CanView, db: DbSession, studio: StudioSettingsDep
) -> StudioRetentionOut:
    """When this brand's published videos are archived."""
    return _policy(await db.get(StudioBrand, ctx.brand), studio)


@router.put("/brands/{brand}/retention", response_model=StudioRetentionOut, openapi_extra=HIDDEN)
async def put_retention(
    body: StudioRetentionIn,
    _: AdminRequired,
    ctx: CanView,
    db: DbSession,
    studio: StudioSettingsDep,
) -> StudioRetentionOut:
    """Set the brand's retention time (administrators with access to the brand)."""
    b = await db.get(StudioBrand, ctx.brand, with_for_update=True)
    assert b is not None
    if b.retention_days != body.days:
        ctx.record(db, "retention_changed", before=b.retention_days, after=body.days)
        b.retention_days = body.days
    await db.commit()
    return _policy(b, studio)


async def _state(
    db: DbSession, brand: str, project_id: str, studio: StudioSettings
) -> StudioMediaState:
    s = await retention.inspect(db, brand, project_id)
    reasons = [r for r in s.reasons if r != "too_recent"]
    if s.archived:
        reasons.append("archived")
    return StudioMediaState(
        keep=s.keep,
        can_archive=not reasons,
        reasons=reasons,
        files=len(s.files),
        bytes=sum(a.bytes for a in s.files),
        archived_files=len(s.archived),
        archived_bytes=sum(a.bytes for a in s.archived),
        deleted_files=s.purged,
        archive_at=s.archive_at if studio.STUDIO_RETENTION_ENABLED else None,
        delete_at=retention.purge_at(s, studio),
        delete_blocked=await copies.missing_for(db, studio, brand, s.archived)
        if s.archived
        else None,
    )


@router.get(
    "/brands/{brand}/projects/{project_id}/media",
    response_model=StudioMediaState,
    openapi_extra=HIDDEN,
)
async def media_state(
    project_id: ProjectId, ctx: CanView, db: DbSession, studio: StudioSettingsDep
) -> StudioMediaState:
    """The disk space of a project's videos, and what retention will do with them."""
    return await _state(db, ctx.brand, project_id, studio)


@router.put(
    "/brands/{brand}/projects/{project_id}/media",
    response_model=StudioMediaState,
    openapi_extra=HIDDEN,
)
async def keep_media(
    project_id: ProjectId,
    body: StudioKeepIn,
    ctx: CanPublish,
    db: DbSession,
    studio: StudioSettingsDep,
) -> StudioMediaState:
    """Keep this project's videos whatever the brand's retention time is, or stop keeping them."""
    p = await projects.get_project(db, ctx.brand, project_id, lock=True)
    if p.keep_media != body.keep:
        p.keep_media = body.keep
        ctx.record(db, "media_keep_changed", project=project_id, keep=body.keep)
    await db.commit()
    return await _state(db, ctx.brand, project_id, studio)


async def _submit(
    ctx: BrandContext,
    db: DbSession,
    project_id: str,
    action: Literal["archive", "restore"],
    key: str,
) -> Any:
    await projects.get_project(db, ctx.brand, project_id)
    job, created = await jobs.submit(
        db, brand=ctx.brand, kind=retention.KIND, project_id=project_id,
        payload={"action": action}, idempotency_key=key, created_by=ctx.user_id, max_open=20,
    )  # fmt: skip
    if created:
        ctx.record(db, f"media_{action}_requested", project=project_id, job=str(job.id))
    await db.commit()
    return job


@router.post(
    "/brands/{brand}/projects/{project_id}/media/archive",
    response_model=StudioJobOut,
    status_code=202,
    openapi_extra=HIDDEN,
)
async def archive_media(
    project_id: ProjectId, body: StudioMediaJobIn, ctx: CanPublish, db: DbSession
) -> Any:
    """Archive the videos now. Refused by the job unless every post is published."""
    return await _submit(ctx, db, project_id, "archive", body.idempotency_key)


@router.post(
    "/brands/{brand}/projects/{project_id}/media/restore",
    response_model=StudioJobOut,
    status_code=202,
    openapi_extra=HIDDEN,
)
async def restore_media(
    project_id: ProjectId, body: StudioMediaJobIn, ctx: CanPublish, db: DbSession
) -> Any:
    """Bring archived videos back, and keep them from now on."""
    return await _submit(ctx, db, project_id, "restore", body.idempotency_key)


@router.post(
    "/brands/{brand}/media/recheck",
    response_model=StudioJobOut,
    status_code=202,
    openapi_extra=HIDDEN,
    dependencies=[Heavy],
)
async def recheck_media(body: StudioMediaJobIn, ctx: CanEdit, db: DbSession) -> Any:
    """After a restore from backup: accept files that still have their registered content."""
    job, created = await jobs.submit(
        db, brand=ctx.brand, kind=retention.RECHECK, payload={},
        idempotency_key=body.idempotency_key, created_by=ctx.user_id, max_open=1,
    )  # fmt: skip
    if created:
        ctx.record(db, "media_recheck_requested", job=str(job.id))
    await db.commit()
    return job


@router.get("/brands/{brand}/backup", response_model=StudioBackupOut, openapi_extra=HIDDEN)
async def backup_status(ctx: CanView, db: DbSession, studio: StudioSettingsDep) -> Any:
    """How much of the brand's media has a checked copy on another disk."""
    return await copies.status(db, studio, ctx.brand)


@router.post(
    "/brands/{brand}/backup",
    response_model=StudioJobOut,
    status_code=202,
    openapi_extra=HIDDEN,
    dependencies=[Heavy],
)
async def start_backup(
    body: StudioBackupIn, ctx: CanPublish, db: DbSession, studio: StudioSettingsDep
) -> Any:
    """Copy now, test a restore, or bring back missing and damaged files. Deletes nothing."""
    if not studio.STUDIO_BACKUP_DIR:
        raise StudioError(409, "backup_not_configured", "No backup folder is set.")
    if body.project_id is not None:
        await projects.get_project(db, ctx.brand, body.project_id)
    job, created = await jobs.submit(
        db, brand=ctx.brand, kind=copies.KIND, project_id=body.project_id,
        payload={"action": body.action}, idempotency_key=body.idempotency_key,
        created_by=ctx.user_id, max_open=3,
    )  # fmt: skip
    if created:
        ctx.record(db, f"backup_{body.action}_requested", project=body.project_id, job=str(job.id))
    await db.commit()
    return job
