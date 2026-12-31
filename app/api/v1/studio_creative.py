"""Studio creative work (docs/54-studio.md).

GET  /brands/{brand}/creative            limits, budget and what is left this month
POST /brands/{brand}/creative            start a Claude job: a new project, missing parts, files
GET  /brands/{brand}/creative/runs       every run with its reason, tokens and cost
POST .../projects/{id}/images            pictures by OpenAI, or the ones made before
GET|PUT /brands/{brand}/voice            the brand's narrator
POST .../projects/{id}/narration         which segments of a script are spoken already
PUT  .../projects/{id}/narration         a file of the project speaks this segment
POST .../projects/{id}/edit-proposals    edits for one scene from a wish (nothing is saved)
POST .../projects/{id}/texts             suggest titles and captions (nothing is saved)

A job is watched and cancelled like every other: GET|POST /brands/{brand}/jobs/{id}[/cancel].
"""

from __future__ import annotations

from dataclasses import asdict
from decimal import Decimal
from typing import Annotated, Any

import anyio
from fastapi import APIRouter, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.studio import HIDDEN, FilesDep, Heavy, Paid, ProjectId, StudioRoute
from app.auth.deps import DbSession, SettingsDep
from app.models.studio import StudioAsset, StudioBrand
from app.schemas.studio import (
    StudioCreativeIn,
    StudioCreativeRunner,
    StudioCreativeRunOut,
    StudioCreativeStartedOut,
    StudioCreativeStatusOut,
    StudioImagesIn,
    StudioImagesStatus,
    StudioJobOut,
    StudioNarrationIn,
    StudioNarrationOut,
    StudioProposalEstimateOut,
    StudioProposalIn,
    StudioProposalOut,
    StudioSegmentOut,
    StudioSpokenIn,
    StudioTextOut,
    StudioTextsIn,
    StudioTextsOut,
    StudioVoiceIn,
    StudioVoiceOut,
)
from app.studio import creative, images, narration, projects, proposals, texts
from app.studio.access import CanEdit, CanView
from app.studio.errors import StudioError
from app.studio.settings import StudioSettings, StudioSettingsDep

router = APIRouter(prefix="/v1/studio", tags=["studio"], route_class=StudioRoute)


@router.get(
    "/brands/{brand}/creative", response_model=StudioCreativeStatusOut, openapi_extra=HIDDEN
)
async def creative_status(
    ctx: CanView, db: DbSession, files: FilesDep, settings: SettingsDep, studio: StudioSettingsDep
) -> Any:
    now = await creative.used(db, ctx.brand)
    runner = await anyio.to_thread.run_sync(creative.runner_status, files)
    left = min(
        studio.STUDIO_CREATIVE_MAX_USD,
        studio.STUDIO_CREATIVE_BRAND_BUDGET_USD - now.brand,
        studio.STUDIO_CREATIVE_TOTAL_BUDGET_USD - now.total,
    )
    return StudioCreativeStatusOut(
        enabled=studio.STUDIO_CREATIVE_ENABLED,
        runner=StudioCreativeRunner(**runner),
        texts_enabled=studio.STUDIO_TEXT_BUDGET_USD > 0,
        models=studio.STUDIO_CREATIVE_MODELS,
        max_turns=studio.STUDIO_CREATIVE_MAX_TURNS,
        max_minutes=studio.STUDIO_CREATIVE_MAX_MINUTES,
        max_usd=studio.STUDIO_CREATIVE_MAX_USD,
        brand_budget_usd=studio.STUDIO_CREATIVE_BRAND_BUDGET_USD,
        brand_used_usd=now.brand,
        available_usd=max(left, Decimal(0)),
        images=StudioImagesStatus(
            enabled=images.available(settings, studio) is None,
            models=images.models(settings, studio),
            max_usd_each=studio.STUDIO_IMAGE_MAX_USD_EACH,
            budget_usd=studio.STUDIO_IMAGE_BUDGET_USD,
            used_usd=await images.used(db),
        ),
        narration_enabled=studio.STUDIO_CREATIVE_ENABLED
        and await anyio.to_thread.run_sync(creative.voice_ready, files, studio),
    )


@router.post(
    "/brands/{brand}/creative",
    response_model=StudioCreativeStartedOut,
    status_code=202,
    openapi_extra=HIDDEN,
    dependencies=[Paid],
)
async def start_creative(
    body: StudioCreativeIn, ctx: CanEdit, db: DbSession, files: FilesDep, studio: StudioSettingsDep
) -> Any:
    """Reserve the money and queue the job. Its result names the new project, or the new files."""
    run, job, created = await creative.request(
        db, files, studio, brand=ctx.brand, actor=ctx.user_id, body=body.model_dump()
    )
    if created:
        ctx.record(
            db,
            "creative_requested",
            project=run.project_id,
            job=str(job.id),
            kind=run.kind,
            reason=run.reason,
            model=run.model,
            max_usd=str(run.max_cost_usd),
        )
    out = StudioCreativeStartedOut(
        run=StudioCreativeRunOut.model_validate(run), job=StudioJobOut.model_validate(job)
    )
    await db.commit()
    return out


@router.get(
    "/brands/{brand}/creative/runs",
    response_model=list[StudioCreativeRunOut],
    openapi_extra=HIDDEN,
)
async def list_creative_runs(
    ctx: CanView, db: DbSession, limit: Annotated[int, Query(ge=1, le=100)] = 50
) -> Any:
    """Newest first."""
    return await creative.list_runs(db, ctx.brand, limit)


@router.post(
    "/brands/{brand}/projects/{project_id}/images",
    response_model=StudioCreativeStartedOut,
    status_code=202,
    openapi_extra=HIDDEN,
    dependencies=[Paid],
)
async def make_images(
    project_id: ProjectId,
    body: StudioImagesIn,
    ctx: CanEdit,
    db: DbSession,
    settings: SettingsDep,
    studio: StudioSettingsDep,
) -> Any:
    """The job's result names the new pictures. An unchanged request returns the earlier job."""
    run, job, created = await images.request(
        db, settings, studio, brand=ctx.brand, pid=project_id, actor=ctx.user_id,
        body=body.model_dump(),
    )  # fmt: skip
    if created:
        ctx.record(
            db, "images_requested", project=project_id, job=str(job.id), count=body.count,
            reason=run.reason, model=run.model, max_usd=str(run.max_cost_usd),
        )  # fmt: skip
    out = StudioCreativeStartedOut(
        run=StudioCreativeRunOut.model_validate(run), job=StudioJobOut.model_validate(job)
    )
    await db.commit()
    return out


@router.get("/brands/{brand}/voice", response_model=StudioVoiceOut, openapi_extra=HIDDEN)
async def get_voice(ctx: CanView, db: DbSession) -> Any:
    return {"voice": (await _brand(db, ctx.brand)).voice}


@router.put("/brands/{brand}/voice", response_model=StudioVoiceOut, openapi_extra=HIDDEN)
async def put_voice(body: StudioVoiceIn, ctx: CanEdit, db: DbSession) -> Any:
    """Choose the brand's narrator. Segments spoken with another voice then count as missing."""
    b = await _brand(db, ctx.brand)
    voice = body.voice.model_dump() if body.voice else None
    if b.voice != voice:
        ctx.record(db, "voice_changed", before=b.voice, after=voice)
        b.voice = voice
    await db.commit()
    return {"voice": voice}


async def _brand(db: DbSession, brand: str) -> StudioBrand:
    b = await db.get(StudioBrand, brand)
    assert b is not None  # the caller's access was checked
    return b


@router.post(
    "/brands/{brand}/projects/{project_id}/narration",
    response_model=StudioNarrationOut,
    openapi_extra=HIDDEN,
)
async def check_narration(
    project_id: ProjectId, body: StudioNarrationIn, ctx: CanView, db: DbSession
) -> Any:
    """Compares a script with the project's narration files. Changes nothing, costs nothing."""
    await projects.get_project(db, ctx.brand, project_id)
    assets = await projects.get_assets(db, ctx.brand, project_id)
    voice = (await _brand(db, ctx.brand)).voice
    rows = narration.plan(body.model_dump()["segments"], voice, assets.values())
    missing = sum(r["characters"] for r in rows if r["asset_id"] is None)
    return {"segments": rows, "missing_characters": missing}


@router.put(
    "/brands/{brand}/projects/{project_id}/narration",
    response_model=StudioSegmentOut,
    openapi_extra=HIDDEN,
)
async def set_narration(
    project_id: ProjectId, body: StudioSpokenIn, ctx: CanEdit, db: DbSession
) -> Any:
    """For uploaded narration, also from a voice service's own page."""
    await projects.get_project(db, ctx.brand, project_id, lock=True, active=True)
    a = await db.get(StudioAsset, (ctx.brand, project_id, body.asset_id), populate_existing=True)
    if a is None or a.role != "narration" or not a.available:
        raise StudioError(404, "asset_not_found", "There is no such narration file.")
    voice = (await _brand(db, ctx.brand)).voice
    (row,) = narration.plan([body.segment.model_dump()], voice, [])
    a.meta = {**(a.meta or {}), "narration": narration.note_of(row)}
    ctx.record(db, "narration_set", project=project_id, asset=a.id, segment=row["id"])
    seconds = (a.meta.get("media") or {}).get("seconds")
    await db.commit()
    return {**row, "asset_id": body.asset_id, "seconds": seconds}


async def _to_edit(
    db: AsyncSession, studio: StudioSettings, ctx: Any, project_id: str, revision: int
) -> tuple[Any, Any]:
    """The version a wish is about, and its files."""
    if studio.STUDIO_TEXT_BUDGET_USD <= 0:
        raise StudioError(409, "texts_disabled", "Edits by Claude are switched off.")
    p = await projects.get_project(db, ctx.brand, project_id, active=True)
    if p.current_revision != revision:
        raise StudioError(
            409, "revision_conflict", f"The project is at revision {p.current_revision}; reload it."
        )
    rev = await projects.get_revision(db, ctx.brand, project_id, revision)
    assets = await projects.get_assets(db, ctx.brand, project_id)
    return rev, assets


@router.post(
    "/brands/{brand}/projects/{project_id}/edit-proposals/estimate",
    response_model=StudioProposalEstimateOut,
    openapi_extra=HIDDEN,
    dependencies=[Heavy],
)
async def estimate_edits(
    project_id: ProjectId,
    body: StudioProposalIn,
    request: Request,
    ctx: CanEdit,
    db: DbSession,
    studio: StudioSettingsDep,
) -> Any:
    """The most `propose_edits` can cost for this wish. Asks nobody and spends nothing."""
    rev, assets = await _to_edit(db, studio, ctx, project_id, body.revision)
    return asdict(
        proposals.estimate(
            getattr(request.app.state, "ai", None), rev, assets, brand_name=ctx.name,
            scene_id=body.scene_id, clip_ids=body.clip_ids, instructions=body.instructions,
            frames=(body.frames[0], body.frames[1]) if body.frames else None,
        )
    )  # fmt: skip


@router.post(
    "/brands/{brand}/projects/{project_id}/edit-proposals",
    response_model=StudioProposalOut,
    openapi_extra=HIDDEN,
    dependencies=[Paid],
)
async def propose_edits(
    project_id: ProjectId,
    body: StudioProposalIn,
    request: Request,
    ctx: CanEdit,
    db: DbSession,
    studio: StudioSettingsDep,
) -> Any:
    """Edits for one scene from a wish in words. Costs one answer of Claude and saves nothing."""
    rev, assets = await _to_edit(db, studio, ctx, project_id, body.revision)
    await db.commit()  # no transaction is held while Claude answers
    got = await proposals.propose(
        getattr(request.app.state, "ai", None), rev, assets,
        brand=ctx.brand, brand_name=ctx.name, scene_id=body.scene_id, clip_ids=body.clip_ids,
        instructions=body.instructions,
        frames=(body.frames[0], body.frames[1]) if body.frames else None,
    )  # fmt: skip
    return StudioProposalOut(
        base_revision=rev.number, summary=got.answer.summary, edits=got.answer.edits,
        new_media=got.answer.new_media, changed_parts=got.changed, kept_parts=got.kept,
        frames_before=got.frames_before, frames_after=got.frames_after,
        model=got.model, cost_usd=got.cost_usd,
        input_tokens=got.tokens.prompt_tokens, output_tokens=got.tokens.output_tokens,
    )  # fmt: skip


@router.post(
    "/brands/{brand}/projects/{project_id}/texts",
    response_model=StudioTextsOut,
    openapi_extra=HIDDEN,
    dependencies=[Paid],
)
async def suggest_texts(
    project_id: ProjectId,
    body: StudioTextsIn,
    request: Request,
    ctx: CanEdit,
    db: DbSession,
    studio: StudioSettingsDep,
) -> Any:
    """Titles and captions to choose from. Save the chosen one with a new revision."""
    if studio.STUDIO_TEXT_BUDGET_USD <= 0:
        raise StudioError(409, "texts_disabled", "Text suggestions are switched off.")
    rev = await projects.get_revision(db, ctx.brand, project_id, body.revision)
    await db.commit()  # no transaction is held while Claude answers
    rows, model = await texts.suggest(
        getattr(request.app.state, "ai", None), ctx.name, rev,
        instructions=body.instructions, platform=body.platform, count=body.count,
    )  # fmt: skip
    return StudioTextsOut(
        items=[StudioTextOut(title=r.title, caption=r.caption) for r in rows], model=model
    )
