"""Studio creative work (docs/54-studio.md).

GET  /brands/{brand}/creative            limits, budget and what is left this month
POST /brands/{brand}/creative            start a Claude job: a new project, missing parts, files
GET  /brands/{brand}/creative/runs       every run with its reason, tokens and cost
POST .../projects/{id}/texts             suggest titles and captions (nothing is saved)

A job is watched and cancelled like every other: GET|POST /brands/{brand}/jobs/{id}[/cancel].
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Any

import anyio
from fastapi import APIRouter, Query, Request

from app.api.v1.studio import HIDDEN, FilesDep, ProjectId, StudioRoute
from app.auth.deps import DbSession
from app.schemas.studio import (
    StudioCreativeIn,
    StudioCreativeRunner,
    StudioCreativeRunOut,
    StudioCreativeStartedOut,
    StudioCreativeStatusOut,
    StudioJobOut,
    StudioTextOut,
    StudioTextsIn,
    StudioTextsOut,
)
from app.studio import creative, projects, texts
from app.studio.access import CanEdit, CanView
from app.studio.errors import StudioError
from app.studio.settings import StudioSettingsDep

router = APIRouter(prefix="/v1/studio", tags=["studio"], route_class=StudioRoute)


@router.get(
    "/brands/{brand}/creative", response_model=StudioCreativeStatusOut, openapi_extra=HIDDEN
)
async def creative_status(
    ctx: CanView, db: DbSession, files: FilesDep, studio: StudioSettingsDep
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
    )


@router.post(
    "/brands/{brand}/creative",
    response_model=StudioCreativeStartedOut,
    status_code=202,
    openapi_extra=HIDDEN,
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
    "/brands/{brand}/projects/{project_id}/texts",
    response_model=StudioTextsOut,
    openapi_extra=HIDDEN,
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
