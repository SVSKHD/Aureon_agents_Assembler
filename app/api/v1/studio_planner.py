"""Studio content plan: standing orders for drafts, and the next free posting time
(docs/54-studio.md, "Content plan").

    GET    /brands/{b}/content-rules                  view
    POST   /brands/{b}/content-rules                  edit     -> authorizes its cost until its end
    PUT    /brands/{b}/content-rules/{id}             edit
    DELETE /brands/{b}/content-rules/{id}             edit
    POST   /brands/{b}/projects/{p}/publications/queue  publish  -> the next free posting times
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Response

from app.api.v1.studio import HIDDEN, Outside, ProjectId, StudioRoute
from app.auth.deps import DbSession
from app.models.studio import StudioContentRule
from app.schemas.studio import (
    StudioPublicationOut,
    StudioQueueIn,
    StudioRuleIn,
    StudioRuleOut,
    StudioRulesOut,
)
from app.studio import planner
from app.studio.access import BrandContext, CanEdit, CanPublish, CanView
from app.studio.settings import StudioSettings, StudioSettingsDep

router = APIRouter(prefix="/v1/studio", tags=["studio"], route_class=StudioRoute)


def _out(r: StudioContentRule) -> StudioRuleOut:
    return StudioRuleOut(
        id=r.id, name=r.name, instructions=r.instructions, weekdays=sorted(r.weekdays),
        time=f"{r.local_time:%H:%M}", ends_on=r.ends_on, model=r.model, max_usd=r.max_usd,
        enabled=r.enabled, authorized_by=r.authorized_by, last_day=r.last_day,
        last_job_id=r.last_job_id, last_error=r.last_error, updated_at=r.updated_at,
    )  # fmt: skip


@router.get("/brands/{brand}/content-rules", response_model=StudioRulesOut, openapi_extra=HIDDEN)
async def list_rules(ctx: CanView, db: DbSession, studio: StudioSettingsDep) -> StudioRulesOut:
    """The brand's standing orders for drafts."""
    return StudioRulesOut(
        enabled=studio.STUDIO_AUTOMATION_ENABLED and studio.STUDIO_CREATIVE_ENABLED,
        rules=[_out(r) for r in await planner.rules_of(db, [ctx.brand])],
    )


async def _save(
    ctx: BrandContext, db: DbSession, studio: StudioSettings, rule_id: uuid.UUID | None,
    body: StudioRuleIn,
) -> StudioRuleOut:  # fmt: skip
    rule = await planner.save(db, studio, ctx.brand, rule_id, body.values_for_rule(), ctx.user_id)
    ctx.record(
        db, "content_rule_saved", rule=str(rule.id), name=rule.name, enabled=rule.enabled,
        weekdays=sorted(rule.weekdays), ends_on=str(rule.ends_on), max_usd=str(rule.max_usd),
    )  # fmt: skip
    out = _out(rule)
    await db.commit()
    return out


@router.post(
    "/brands/{brand}/content-rules", response_model=StudioRuleOut, status_code=201,
    openapi_extra=HIDDEN,
)  # fmt: skip
async def create_rule(
    body: StudioRuleIn, ctx: CanEdit, db: DbSession, studio: StudioSettingsDep
) -> StudioRuleOut:
    """Ask for one new draft on these weekdays until `ends_on`. You authorize its cost."""
    return await _save(ctx, db, studio, None, body)


@router.put(
    "/brands/{brand}/content-rules/{rule_id}", response_model=StudioRuleOut, openapi_extra=HIDDEN
)
async def replace_rule(
    rule_id: uuid.UUID, body: StudioRuleIn, ctx: CanEdit, db: DbSession, studio: StudioSettingsDep
) -> StudioRuleOut:
    """Replace a rule. From now on it runs on your authority."""
    return await _save(ctx, db, studio, rule_id, body)


@router.delete("/brands/{brand}/content-rules/{rule_id}", status_code=204, openapi_extra=HIDDEN)
async def delete_rule(rule_id: uuid.UUID, ctx: CanEdit, db: DbSession) -> Response:
    """Its drafts stay."""
    rule = await planner.get(db, ctx.brand, rule_id)
    ctx.record(db, "content_rule_deleted", rule=str(rule.id), name=rule.name)
    await db.delete(rule)
    await db.commit()
    return Response(status_code=204)


@router.post(
    "/brands/{brand}/projects/{project_id}/publications/queue",
    response_model=list[StudioPublicationOut],
    status_code=201,
    openapi_extra=HIDDEN,
    dependencies=[Outside],
)
async def queue_publication(
    project_id: ProjectId,
    body: StudioQueueIn,
    ctx: CanPublish,
    db: DbSession,
    studio: StudioSettingsDep,
) -> Any:
    """Schedule approved destinations at the brand's next free posting times, all or none."""
    rows, created = await planner.queue(
        db, studio, ctx.brand, project_id, body.approval_id, body.account_ids,
        idempotency_key=body.idempotency_key, actor=ctx.user_id,
    )  # fmt: skip
    if created:
        ctx.record(
            db, "publication_scheduled", project=project_id, approval=str(body.approval_id),
            publications={str(p.id): p.publish_at.isoformat() for p in rows}, queued=True,
        )  # fmt: skip
    out = [StudioPublicationOut.model_validate(p) for p in rows]
    await db.commit()
    return out
