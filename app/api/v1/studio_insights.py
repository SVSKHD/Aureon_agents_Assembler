"""Studio calendar, posting times, insights and weekly reports (docs/54-studio.md).

Numbers come only from the platforms, through the scheduler: no request can write one.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from sqlalchemy import select

from app.api.v1.studio import HIDDEN, StudioRoute
from app.auth.deps import Current, DbSession
from app.models.studio import (
    StudioAccountInsight,
    StudioBrand,
    StudioBrandGrant,
    StudioPostingSlot,
    StudioPostInsight,
    StudioWeeklyReport,
)
from app.schemas.studio import (
    StudioAccountInsightsOut,
    StudioCalendarOut,
    StudioFollowerPoint,
    StudioPerformanceOut,
    StudioPostInsightsOut,
    StudioReportOut,
    StudioReportSummary,
    StudioSlot,
    StudioSlotsIn,
    StudioSlotsOut,
)
from app.studio import calendar, performance, planner
from app.studio import publications as pubs
from app.studio.access import CanPublish, CanView
from app.studio.errors import StudioError
from app.studio.settings import StudioSettings, StudioSettingsDep

router = APIRouter(prefix="/v1/studio", tags=["studio"], route_class=StudioRoute)
First = Annotated[date, Query(alias="from", description="First day, IST")]
Last = Annotated[date, Query(alias="to", description="Last day, IST")]


def _slots(rows: list[StudioPostingSlot]) -> StudioSlotsOut:
    return StudioSlotsOut(
        timezone=calendar.TIMEZONE,
        slots=[
            StudioSlot(platform=s.platform, weekday=s.weekday, time=f"{s.local_time:%H:%M}")
            for s in rows
        ],
    )


@router.get("/brands/{brand}/slots", response_model=StudioSlotsOut, openapi_extra=HIDDEN)
async def get_slots(ctx: CanView, db: DbSession) -> StudioSlotsOut:
    """The brand's weekly posting times."""
    return _slots(await calendar.slots(db, [ctx.brand]))


@router.put("/brands/{brand}/slots", response_model=StudioSlotsOut, openapi_extra=HIDDEN)
async def put_slots(body: StudioSlotsIn, ctx: CanPublish, db: DbSession) -> StudioSlotsOut:
    """Replace the weekly posting times. They plan; they never post anything."""
    wanted = [(s.platform, s.weekday, time.fromisoformat(s.time)) for s in body.slots]
    added, removed = await calendar.set_slots(db, ctx.brand, wanted, ctx.user_id)
    if added or removed:
        ctx.record(
            db, "slots_changed",
            added=[f"{p} {d} {t:%H:%M}" for p, d, t in added],
            removed=[f"{p} {d} {t:%H:%M}" for p, d, t in removed],
        )  # fmt: skip
    await db.commit()
    return _slots(await calendar.slots(db, [ctx.brand]))


async def _calendar(
    db: DbSession, studio: StudioSettings, brands: list[str], first: date, last: date
) -> dict[str, Any]:
    out = await calendar.entries(db, brands, first, last, studio.STUDIO_CONTENT_ROOTS)
    on = studio.STUDIO_AUTOMATION_ENABLED and studio.STUDIO_CREATIVE_ENABLED
    rules = await planner.rules_of(db, brands) if on else []
    return {**out, "planned_drafts": planner.upcoming(rules, first, last, datetime.now(UTC))}


@router.get("/brands/{brand}/calendar", response_model=StudioCalendarOut, openapi_extra=HIDDEN)
async def brand_calendar(
    first: First, last: Last, ctx: CanView, db: DbSession, studio: StudioSettingsDep
) -> Any:
    """The brand's posts, free posting times and planned drafts."""
    return await _calendar(db, studio, [ctx.brand], first, last)


@router.get("/calendar", response_model=StudioCalendarOut, openapi_extra=HIDDEN)
async def all_calendars(
    first: First, last: Last, current: Current, db: DbSession, studio: StudioSettingsDep
) -> Any:
    """The same for every brand you may view."""
    brands = await db.scalars(
        select(StudioBrand.id)
        .join(StudioBrandGrant, StudioBrandGrant.brand_id == StudioBrand.id)
        .where(StudioBrandGrant.user_id == current.user.id, StudioBrand.enabled)
    )
    return await _calendar(db, studio, list(brands), first, last)


@router.get(
    "/brands/{brand}/publications/{publication_id}/insights",
    response_model=StudioPostInsightsOut,
    openapi_extra=HIDDEN,
)
async def post_insights(publication_id: uuid.UUID, ctx: CanView, db: DbSession) -> Any:
    """Every reading of one post, oldest first."""
    p = await pubs.get(db, ctx.brand, publication_id)
    rows = await db.scalars(
        select(StudioPostInsight)
        .where(StudioPostInsight.publication_id == p.id)
        .order_by(StudioPostInsight.observed_at)
    )
    return {
        "publication_id": p.id,
        "readings": list(rows),
        "next_read_at": p.insights_next_at,
        "failures": p.insights_failures,
        "error": p.insights_error,
    }


@router.get(
    "/brands/{brand}/accounts/{account_id}/insights",
    response_model=StudioAccountInsightsOut,
    openapi_extra=HIDDEN,
)
async def account_insights(
    account_id: uuid.UUID,
    ctx: CanView,
    db: DbSession,
    days: Annotated[int, Query(ge=1, le=730)] = 90,
) -> StudioAccountInsightsOut:
    """The account's daily follower counts, oldest first."""
    a = await pubs.get_account(db, ctx.brand, account_id)
    i = StudioAccountInsight
    rows = await db.scalars(
        select(i)
        .where(i.account_id == a.id, i.starts_on == i.ends_on)
        .order_by(i.starts_on.desc())
        .limit(days)
    )
    return StudioAccountInsightsOut(
        account_id=a.id,
        followers=[
            StudioFollowerPoint(day=r.starts_on, followers=r.metrics["followers_count"])
            for r in reversed(list(rows))
        ],
        error=a.insights_error,
    )


@router.get(
    "/brands/{brand}/performance", response_model=StudioPerformanceOut, openapi_extra=HIDDEN
)
async def content_performance(
    ctx: CanView,
    db: DbSession,
    days: Annotated[int, Query(ge=14, le=365)] = 90,
    platform: Literal["instagram", "threads", "youtube"] | None = None,
    discovered: bool = False,
) -> Any:
    """Which posts did well against their own peers, and what those have in common. Fixed rules on
    stored numbers; no AI. `discovered`: also posts published outside Studio that a content scan
    found; they have a `content_id` instead of a publication and an account."""
    return await performance.build(db, ctx.brand, datetime.now(UTC), days, platform, discovered)


@router.get(
    "/brands/{brand}/reports", response_model=list[StudioReportSummary], openapi_extra=HIDDEN
)
async def list_reports(
    ctx: CanView, db: DbSession, limit: Annotated[int, Query(ge=1, le=200)] = 52
) -> Any:
    """Weekly reports, newest first."""
    r = StudioWeeklyReport
    rows = await db.execute(
        select(r.week_start, r.final, r.updated_at)
        .where(r.brand_id == ctx.brand)
        .order_by(r.week_start.desc())
        .limit(limit)
    )
    return rows.all()


@router.get(
    "/brands/{brand}/reports/{week_start}", response_model=StudioReportOut, openapi_extra=HIDDEN
)
async def get_report(week_start: date, ctx: CanView, db: DbSession) -> Any:
    """One week's report; `week_start` is its Monday."""
    r = await db.get(StudioWeeklyReport, (ctx.brand, week_start))
    if r is None:
        raise StudioError(404, "report_not_found", "There is no report for this week.")
    return {**r.report, "final": r.final, "updated_at": r.updated_at}
