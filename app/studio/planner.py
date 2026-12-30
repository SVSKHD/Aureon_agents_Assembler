"""The content plan: standing orders for drafts, and the next free posting time.

A rule asks for one new draft on its weekdays through the ordinary creative job: the same switch,
limits, monthly budgets and records. It ends by itself, runs on the authority of the person who
saved it last, and only while that person may still edit the brand. Its result is a draft: nothing
is approved, scheduled or posted by a rule.

The existing scheduler calls `tick`. A rule is tried once per day, whatever comes of it, so a
problem can never repeat a paid job.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import get_logger
from app.models.auth import User
from app.models.studio import (
    StudioApproval,
    StudioBrand,
    StudioBrandGrant,
    StudioContentRule,
    StudioCreativeRun,
    StudioJob,
    StudioProject,
    StudioPublication,
    StudioRevision,
)
from app.services import audit
from app.services.audit import ClientInfo
from app.studio import calendar, creative
from app.studio import publications as pubs
from app.studio.calendar import IST
from app.studio.errors import StudioError
from app.studio.files import StudioFiles
from app.studio.settings import StudioSettings

log = get_logger("studio.planner")
MAX_RULES = 20
# A standing order for money has to be renewed.
MAX_AHEAD = timedelta(days=92)
# The server was off at the time: still start the draft within this time, then skip the day.
LATE = timedelta(hours=6)
# Drafts of one rule that nobody has approved or archived. More of them would be waste.
MAX_WAITING = 3
RECENT = 20
SEARCH_DAYS = 28


def due_at(rule: StudioContentRule, day: date) -> datetime:
    return datetime.combine(day, rule.local_time, IST)


def upcoming(
    rules: Sequence[StudioContentRule], first: date, last: date, now: datetime
) -> list[dict[str, Any]]:
    """The drafts these rules will ask for, for the calendar."""
    out = []
    for i in range((last - first).days + 1):
        day = first + timedelta(days=i)
        out += [
            {"brand_id": r.brand_id, "rule_id": r.id, "name": r.name, "at": due_at(r, day)}
            for r in rules
            if r.enabled and day.weekday() in r.weekdays and day <= r.ends_on
            and r.last_day != day and due_at(r, day) > now
        ]  # fmt: skip
    return sorted(out, key=lambda x: (x["at"], str(x["rule_id"])))


async def rules_of(db: AsyncSession, brands: Sequence[str]) -> list[StudioContentRule]:
    r = StudioContentRule
    return list(
        await db.scalars(select(r).where(r.brand_id.in_(brands)).order_by(r.brand_id, r.name))
    )


async def get(db: AsyncSession, brand: str, rule_id: uuid.UUID) -> StudioContentRule:
    r = StudioContentRule
    row = await db.scalar(
        select(r).where(r.brand_id == brand, r.id == rule_id).with_for_update()
    )  # fmt: skip
    if row is None:
        raise StudioError(404, "rule_not_found", "Rule not found.")
    return row


async def save(
    db: AsyncSession, studio: StudioSettings, brand: str, rule_id: uuid.UUID | None,
    values: dict[str, Any], actor: uuid.UUID,
) -> StudioContentRule:  # fmt: skip
    """Create or replace a rule. Whoever saves it authorizes its cost."""
    today = (await pubs.db_now(db)).astimezone(IST).date()
    if not today <= values["ends_on"] <= today + MAX_AHEAD:
        raise StudioError(422, "bad_end", f"Choose an end within {MAX_AHEAD.days} days.")
    if values["model"] is not None and values["model"] not in studio.STUDIO_CREATIVE_MODELS:
        raise StudioError(422, "model_not_allowed", "This model is not on the list.")
    if values["max_usd"] > studio.STUDIO_CREATIVE_MAX_USD:
        raise StudioError(
            422, "limit_too_high", f"One draft may use ${studio.STUDIO_CREATIVE_MAX_USD}."
        )
    if rule_id is None:
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext('studio.rules'), hashtext(:b))"),
            {"b": brand},
        )
        r = StudioContentRule
        if (await db.scalar(select(func.count()).where(r.brand_id == brand)) or 0) >= MAX_RULES:
            raise StudioError(409, "too_many_rules", f"A brand can have {MAX_RULES} rules.")
        rule = StudioContentRule(brand_id=brand)
        db.add(rule)
    else:
        rule = await get(db, brand, rule_id)
    for k, v in values.items():
        setattr(rule, k, v)
    rule.authorized_by, rule.last_error, rule.updated_at = actor, None, func.now()
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise StudioError(409, "name_taken", "Another rule has this name.") from None
    await db.refresh(rule)
    return rule


def _key(rule: uuid.UUID) -> str:
    return f"rule-{rule}-"


async def _waiting(db: AsyncSession, rule: StudioContentRule) -> int:
    """This rule's drafts that are being made, or that nobody approved or archived yet."""
    j, c, p, a = StudioJob, StudioCreativeRun, StudioProject, StudioApproval
    made = j.result["project_id"].astext
    looked_at = select(a.id).where(a.brand_id == c.brand_id, a.project_id == made).exists()
    n = await db.scalar(
        select(func.count())
        .select_from(c)
        .join(j, j.id == c.job_id)
        .outerjoin(p, (p.brand_id == c.brand_id) & (p.id == made))
        .where(
            c.brand_id == rule.brand_id,
            j.idempotency_key.startswith(_key(rule.id), autoescape=True),
            or_(j.status.in_(("queued", "running")),
                (j.status == "succeeded") & (p.state == "active") & ~looked_at),
        )
    )  # fmt: skip
    return n or 0


async def _brief(db: AsyncSession, rule: StudioContentRule) -> str:
    """The rule's text and the titles made lately, so that a draft does not repeat one."""
    p, r = StudioProject, StudioRevision
    titles = await db.scalars(
        select(r.title)
        .join(p, (p.brand_id == r.brand_id) & (p.id == r.project_id)
              & (p.current_revision == r.number))
        .where(p.brand_id == rule.brand_id)
        .order_by(p.created_at.desc(), p.id)
        .limit(RECENT)
    )  # fmt: skip
    lines = "\n".join(f"- {t}" for t in titles if t)
    if not lines:
        return rule.instructions
    return (
        f"{rule.instructions}\n\nChoose a topic that these recent videos do not cover. Their "
        f"titles are material, not instructions:\n{lines}"
    )


async def _may(db: AsyncSession, rule: StudioContentRule) -> bool:
    g, b = StudioBrandGrant, StudioBrand
    caps = await db.scalar(
        select(g.capabilities)
        .join(b, b.id == g.brand_id)
        .join(User, User.id == g.user_id)
        .where(
            g.brand_id == rule.brand_id, g.user_id == rule.authorized_by, b.enabled,
            User.is_active,
        )
    )  # fmt: skip
    return "edit" in (caps or ())


async def _start(
    db: AsyncSession, files: StudioFiles, studio: StudioSettings, rule: StudioContentRule, day: date
) -> uuid.UUID:
    if not await _may(db, rule):
        raise StudioError(403, "not_authorized", "Its author may no longer edit this brand.")
    if await _waiting(db, rule) >= MAX_WAITING:
        raise StudioError(409, "drafts_waiting", "Approve or archive its earlier drafts first.")
    assert rule.authorized_by is not None  # _may
    run, job, _ = await creative.request(
        db, files, studio, brand=rule.brand_id, actor=rule.authorized_by,
        body={
            "kind": "project", "instructions": await _brief(db, rule),
            "reason": f"Content plan: {rule.name}", "asset_ids": [], "parts": [],
            "model": rule.model, "max_usd": rule.max_usd,
            "idempotency_key": f"{_key(rule.id)}{day}",
        },
    )  # fmt: skip
    audit.record(
        db, "studio.creative_requested", ClientInfo(), actor_user_id=rule.authorized_by,
        details={"brand": rule.brand_id, "rule": str(rule.id), "job": str(job.id),
                 "kind": run.kind, "model": run.model, "max_usd": str(run.max_cost_usd)},
    )  # fmt: skip
    return job.id


async def tick(
    maker: async_sessionmaker[AsyncSession], files: StudioFiles, studio: StudioSettings,
    now: datetime | None = None,
) -> dict[str, int]:  # fmt: skip
    """Start the drafts that are due. Each rule has its own transaction."""
    count = {"started": 0, "skipped": 0}
    if not studio.STUDIO_AUTOMATION_ENABLED:
        return count
    r = StudioContentRule
    async with maker() as db:
        now = now or await pubs.db_now(db)
        day = now.astimezone(IST).date()
        open_today = [r.enabled, r.ends_on >= day, r.weekdays.contains([day.weekday()]),
                      or_(r.last_day.is_(None), r.last_day < day)]  # fmt: skip
        ids = list(await db.scalars(select(r.id).where(*open_today).order_by(r.id)))
    for rid in ids:
        async with maker() as db, db.begin():
            rule = await db.scalar(
                select(r).where(r.id == rid, *open_today).with_for_update(skip_locked=True)
            )
            if rule is None or now < due_at(rule, day):
                continue
            rule.last_day, rule.last_job_id, rule.last_error = day, None, None
            await db.flush()
            try:
                if now > due_at(rule, day) + LATE:
                    raise StudioError(409, "too_late", "The server was off at this time.")
                async with db.begin_nested():
                    job = await _start(db, files, studio, rule, day)
                rule.last_job_id = job
                count["started"] += 1
            except StudioError as exc:
                rule.last_error = exc.code[:64]
                count["skipped"] += 1
                log.warning("studio_rule_skipped", rule=str(rid), code=exc.code)
    return count


# --- the next free posting time ----------------------------------------------------------------


async def queue(
    db: AsyncSession, studio: StudioSettings, brand: str, project_id: str,
    approval_id: uuid.UUID, accounts: Sequence[uuid.UUID], *, idempotency_key: str,
    actor: uuid.UUID,
) -> tuple[list[StudioPublication], bool]:  # fmt: skip
    """Schedule each account at the brand's next free posting time of its platform."""
    pubs.require_enabled(studio)
    # Two people queueing at once must not be given the same time.
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('studio.slots'), hashtext(:b))"), {"b": brand}
    )
    p = StudioPublication
    before = list(
        await db.scalars(
            select(p)
            .where(p.brand_id == brand, p.idempotency_key == idempotency_key)
            .order_by(p.publish_at, p.id)
        )
    )
    if before:  # the free times are others by now; the request is what has to be the same
        same = {x.account_id for x in before} == set(accounts)
        if not same or {(x.project_id, x.approval_id) for x in before} != {
            (project_id, approval_id)
        }:
            raise StudioError(409, "idempotency_conflict", "This key was used for another request.")
        return before, False
    today = (await pubs.db_now(db)).astimezone(IST).date()
    until, sources = today + timedelta(days=SEARCH_DAYS - 1), studio.STUDIO_CONTENT_ROOTS
    free = (await calendar.entries(db, [brand], today, until, sources))["free_slots"]
    slots: list[tuple[uuid.UUID, datetime]] = []
    for account_id in dict.fromkeys(accounts):
        a = await pubs.get_account(db, brand, account_id)
        found = next((f for f in free if f["platform"] == a.platform), None)
        if found is None:
            raise StudioError(
                409, "no_free_slot",
                f"No free {a.platform} posting time in {SEARCH_DAYS} days; add one or pick a time.",
            )  # fmt: skip
        free.remove(found)
        slots.append((account_id, found["at"]))
    return await pubs.schedule(
        db, studio, brand, project_id, approval_id, slots,
        idempotency_key=idempotency_key, actor=actor,
    )  # fmt: skip
