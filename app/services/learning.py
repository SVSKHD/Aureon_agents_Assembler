"""Learning Studio service (docs/51-learning.md). Every query is scoped to one user.

Evidence is append-only; scores are recomputed from it on every read (app/learning/mastery.py),
so a dashboard can never show a number its evidence doesn't support.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.learning import mastery, srs
from app.models.learning import (
    LearningAiInvocation,
    LearningCard,
    LearningCourse,
    LearningCourseJob,
    LearningCourseLesson,
    LearningEvidence,
    LearningPath,
    LearningPreferences,
)
from app.schemas import learning as s
from app.schemas.common import Page

DAY_SLACK = timedelta(days=1)  # a client "today" may be a day either side of UTC
MAX_EVIDENCE_READ = 20000  # rows read for one computation (the 90-day window is far smaller)


@dataclass(slots=True)
class LearningError(Exception):
    status: int
    code: str
    message: str
    extra: dict[str, Any] = field(default_factory=dict)

    def detail(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.extra}


def _now() -> datetime:
    return datetime.now(UTC)


def _check_day(on: date, now: datetime) -> None:
    if abs((on - now.date()).days) > DAY_SLACK.days:
        raise LearningError(422, "bad_day", "on must be the device's current date")


def _ev(r: LearningEvidence) -> mastery.Ev:
    return mastery.Ev(
        id=str(r.id),
        concept=r.concept,
        pack=r.pack,
        item_id=r.item_id,
        activity=r.activity,
        mode=r.mode,
        outcome=r.outcome,
        score=float(r.score),
        attempt=r.attempt,
        hints_used=r.hints_used,
        solution_shown=r.solution_shown,
        verified_by=r.verified_by,
        created_at=r.created_at,
    )


def evidence_out(r: LearningEvidence) -> s.EvidenceOut:
    e = _ev(r)
    return s.EvidenceOut(
        id=r.id,
        concept=r.concept,
        pack=r.pack,
        pack_version=r.pack_version,
        item_id=r.item_id,
        activity=r.activity,
        skill=mastery.ACTIVITY_SKILL.get(r.activity),
        mode=r.mode,
        outcome=r.outcome,
        score=float(r.score),
        attempt=r.attempt,
        hints_used=r.hints_used,
        solution_shown=r.solution_shown,
        verified_by=r.verified_by,
        duration_ms=r.duration_ms,
        detail=r.detail or {},
        credit=mastery.credit(e),
        why=mastery.why(e),
        created_at=r.created_at,
    )


def state_out(st: mastery.ConceptState) -> s.ConceptStateOut:
    return s.ConceptStateOut.model_validate(st.as_dict())


async def _rows(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    concept: str | None = None,
    since: datetime | None = None,
) -> list[LearningEvidence]:
    q = select(LearningEvidence).where(LearningEvidence.user_id == user_id)
    if concept is not None:
        q = q.where(LearningEvidence.concept == concept)
    if since is not None:
        q = q.where(LearningEvidence.created_at >= since)
    q = q.order_by(LearningEvidence.created_at.desc()).limit(MAX_EVIDENCE_READ)
    return list((await db.scalars(q)).all())


# --- evidence -----------------------------------------------------------------------------------


async def add_evidence(
    db: AsyncSession, user_id: uuid.UUID, body: s.EvidenceIn
) -> s.EvidenceResult:
    now = _now()
    old = await db.scalar(
        select(LearningEvidence).where(
            LearningEvidence.user_id == user_id, LearningEvidence.client_id == body.client_id
        )
    )
    rows = await _rows(db, user_id, concept=body.concept)
    if old is not None:
        before = [_ev(r) for r in rows if r.created_at < old.created_at]
        after = [_ev(r) for r in rows]
        return s.EvidenceResult(
            evidence=evidence_out(old),
            before=state_out(mastery.concept_state(body.concept, before, now)),
            after=state_out(mastery.concept_state(body.concept, after, now)),
            replayed=True,
        )
    before_st = mastery.concept_state(body.concept, [_ev(r) for r in rows], now)
    r = LearningEvidence(user_id=user_id, pack=body.concept.split(".", 1)[0], **body.model_dump())
    r.score = Decimal(str(round(body.score, 3)))
    r.created_at = now
    db.add(r)
    await db.commit()
    await db.refresh(r)
    after_st = mastery.concept_state(body.concept, [_ev(x) for x in rows] + [_ev(r)], now)
    return s.EvidenceResult(
        evidence=evidence_out(r),
        before=state_out(before_st),
        after=state_out(after_st),
        replayed=False,
    )


async def list_evidence(
    db: AsyncSession, user_id: uuid.UUID, concept: str | None, limit: int, offset: int
) -> Page[s.EvidenceOut]:
    where = [LearningEvidence.user_id == user_id]
    if concept:
        where.append(LearningEvidence.concept == concept)
    total = await db.scalar(select(func.count()).select_from(LearningEvidence).where(*where))
    q = (
        select(LearningEvidence)
        .where(*where)
        .order_by(LearningEvidence.created_at.desc(), LearningEvidence.id)
        .limit(limit)
        .offset(offset)
    )
    items = [evidence_out(r) for r in (await db.scalars(q)).all()]
    return Page(items=items, total=int(total or 0), limit=limit, offset=offset)


async def concept_detail(db: AsyncSession, user_id: uuid.UUID, concept: str) -> s.ConceptDetailOut:
    rows = await _rows(db, user_id, concept=concept)
    st = mastery.concept_state(concept, [_ev(r) for r in rows], _now())
    return s.ConceptDetailOut(
        **state_out(st).model_dump(), history=[evidence_out(r) for r in rows[:200]]
    )


async def concept_states(
    db: AsyncSession, user_id: uuid.UUID, pack: str | None
) -> list[s.ConceptStateOut]:
    rows = await _rows(db, user_id)
    if pack:
        rows = [r for r in rows if r.pack == pack]
    now = _now()
    by: dict[str, list[mastery.Ev]] = {}
    for r in rows:
        by.setdefault(r.concept, []).append(_ev(r))
    return [state_out(mastery.concept_state(c, v, now)) for c, v in sorted(by.items())]


async def progress(db: AsyncSession, user_id: uuid.UUID) -> s.ProgressOut:
    now = _now()
    rows = await _rows(db, user_id, since=now - mastery.WINDOW)
    evs = [_ev(r) for r in rows]
    due = await db.scalar(
        select(func.count())
        .select_from(LearningCard)
        .where(
            LearningCard.user_id == user_id,
            LearningCard.deleted_at.is_(None),
            LearningCard.due_on <= now.date(),
        )
    )
    total = await db.scalar(
        select(func.count())
        .select_from(LearningCard)
        .where(LearningCard.user_id == user_id, LearningCard.deleted_at.is_(None))
    )
    return s.ProgressOut(
        computed_at=now,
        indicators=[s.IndicatorOut(**i.as_dict()) for i in mastery.indicators(evs, now)],
        packs=mastery.pack_summary(evs, now),
        recent=[evidence_out(r) for r in rows[:12]],
        cards_due=int(due or 0),
        cards_total=int(total or 0),
    )


# --- preferences --------------------------------------------------------------------------------


def prefs_out(p: LearningPreferences | None) -> s.PreferencesOut:
    if p is None:
        return s.PreferencesOut(
            intervals=list(srs.DEFAULT_INTERVALS),
            ai_enabled=False,
            ai_enabled_at=None,
            mentor_language="en",
            voice={},
            revision_suggestions="ask",
            updated_at=None,
        )
    return s.PreferencesOut(
        intervals=list(p.intervals),
        ai_enabled=p.ai_enabled,
        ai_enabled_at=p.ai_enabled_at,
        mentor_language=p.mentor_language,
        voice=dict(p.voice or {}),
        revision_suggestions=p.revision_suggestions,
        updated_at=p.updated_at,
    )


async def get_prefs(db: AsyncSession, user_id: uuid.UUID) -> s.PreferencesOut:
    return prefs_out(await db.get(LearningPreferences, user_id))


async def put_prefs(
    db: AsyncSession, user_id: uuid.UUID, body: s.PreferencesIn
) -> s.PreferencesOut:
    now = _now()
    await db.execute(insert(LearningPreferences).values(user_id=user_id).on_conflict_do_nothing())
    p = await db.get(LearningPreferences, user_id, with_for_update=True)
    assert p is not None
    for k, v in body.model_dump(exclude_none=True).items():
        setattr(p, k, v)
    if body.ai_enabled is not None:
        p.ai_enabled_at = now if body.ai_enabled else None
    p.updated_at = now
    await db.commit()
    await db.refresh(p)
    return prefs_out(p)


async def intervals(db: AsyncSession, user_id: uuid.UUID) -> list[int]:
    p = await db.get(LearningPreferences, user_id)
    return list(p.intervals) if p else list(srs.DEFAULT_INTERVALS)


# --- cards --------------------------------------------------------------------------------------


def card_out(c: LearningCard) -> s.CardOut:
    return s.CardOut(
        id=c.id,
        concept=c.concept,
        kind=c.kind,
        front=c.front,
        back=c.back,
        source=c.source,
        source_ref=c.source_ref,
        stage=c.stage,
        ease=float(c.ease),
        interval_days=c.interval_days,
        due_on=c.due_on,
        reps=c.reps,
        lapses=c.lapses,
        last_review_at=c.last_review_at,
        created_at=c.created_at,
        updated_at=c.updated_at,
    )


async def list_cards(
    db: AsyncSession,
    user_id: uuid.UUID,
    due_on: date | None,
    concept: str | None,
    limit: int,
    offset: int,
) -> Page[s.CardOut]:
    where = [LearningCard.user_id == user_id, LearningCard.deleted_at.is_(None)]
    if due_on is not None:
        where.append(LearningCard.due_on <= due_on)
    if concept:
        where.append(LearningCard.concept == concept)
    total = await db.scalar(select(func.count()).select_from(LearningCard).where(*where))
    q = (
        select(LearningCard)
        .where(*where)
        .order_by(LearningCard.due_on, LearningCard.created_at, LearningCard.id)
        .limit(limit)
        .offset(offset)
    )
    return Page(
        items=[card_out(c) for c in (await db.scalars(q)).all()],
        total=int(total or 0),
        limit=limit,
        offset=offset,
    )


async def create_card(db: AsyncSession, user_id: uuid.UUID, body: s.CardIn) -> s.CardOut:
    if body.client_id:
        old = await db.scalar(
            select(LearningCard).where(
                LearningCard.user_id == user_id, LearningCard.client_id == body.client_id
            )
        )
        if old is not None:
            return card_out(old)
    _check_day(body.on, _now())
    data = body.model_dump(exclude={"on"})
    c = LearningCard(user_id=user_id, due_on=body.on, **data)
    db.add(c)
    await db.commit()
    await db.refresh(c)
    return card_out(c)


async def _card(
    db: AsyncSession, user_id: uuid.UUID, cid: uuid.UUID, *, lock: bool = False
) -> LearningCard:
    q = select(LearningCard).where(
        LearningCard.id == cid, LearningCard.user_id == user_id, LearningCard.deleted_at.is_(None)
    )
    if lock:
        q = q.with_for_update()
    c = await db.scalar(q)
    if c is None:
        raise LearningError(404, "not_found", "No such card")
    return c


async def patch_card(
    db: AsyncSession, user_id: uuid.UUID, cid: uuid.UUID, body: s.CardPatch
) -> s.CardOut:
    c = await _card(db, user_id, cid, lock=True)
    for k, v in body.model_dump(exclude_none=True).items():
        setattr(c, k, v)
    c.updated_at = _now()
    await db.commit()
    await db.refresh(c)
    return card_out(c)


async def delete_card(db: AsyncSession, user_id: uuid.UUID, cid: uuid.UUID) -> None:
    c = await _card(db, user_id, cid, lock=True)
    c.deleted_at = c.updated_at = _now()
    await db.commit()


async def review_card(
    db: AsyncSession, user_id: uuid.UUID, cid: uuid.UUID, body: s.ReviewIn
) -> s.ReviewOut:
    old = await db.scalar(
        select(LearningEvidence).where(
            LearningEvidence.user_id == user_id, LearningEvidence.client_id == body.client_id
        )
    )
    if old is not None:
        c = await _card(db, user_id, cid)
        return s.ReviewOut(card=card_out(c), evidence=evidence_out(old), replayed=True)
    now = _now()
    _check_day(body.on, now)
    steps = await intervals(db, user_id)
    c = await _card(db, user_id, cid, lock=True)
    nxt = srs.review(
        srs.CardState(c.stage, float(c.ease), c.interval_days, c.due_on, c.reps, c.lapses),
        body.grade,
        body.on,
        steps,
    )
    c.stage, c.ease, c.interval_days, c.due_on = (
        nxt.stage,
        Decimal(str(nxt.ease)),
        nxt.interval_days,
        nxt.due_on,
    )
    c.reps, c.lapses, c.last_review_at, c.updated_at = nxt.reps, nxt.lapses, now, now
    ok = srs.recalled(body.grade)
    e = LearningEvidence(
        user_id=user_id,
        client_id=body.client_id,
        pack=c.concept.split(".", 1)[0],
        pack_version=body.pack_version,
        concept=c.concept,
        item_id=f"card:{c.id}",
        activity="reverse_card" if c.kind == "reverse" else "flashcard",
        mode="practice",
        outcome="pass" if ok else "fail",
        score=Decimal(str(srs.grade_score(body.grade))),
        attempt=1,
        hints_used=0,
        solution_shown=False,
        verified_by="self",
        duration_ms=body.duration_ms,
        detail={"grade": body.grade},
        created_at=now,
    )
    db.add(e)
    await db.commit()
    await db.refresh(c)
    await db.refresh(e)
    return s.ReviewOut(card=card_out(c), evidence=evidence_out(e), replayed=False)


# --- export / delete all ------------------------------------------------------------------------


async def export(db: AsyncSession, user_id: uuid.UUID) -> dict[str, Any]:
    ev = (
        await db.scalars(
            select(LearningEvidence)
            .where(LearningEvidence.user_id == user_id)
            .order_by(LearningEvidence.created_at)
        )
    ).all()
    cards = (
        await db.scalars(
            select(LearningCard)
            .where(LearningCard.user_id == user_id, LearningCard.deleted_at.is_(None))
            .order_by(LearningCard.created_at)
        )
    ).all()
    ai = (
        await db.scalars(
            select(LearningAiInvocation)
            .where(LearningAiInvocation.user_id == user_id)
            .order_by(LearningAiInvocation.created_at)
        )
    ).all()
    courses = (
        await db.scalars(
            select(LearningCourse)
            .where(LearningCourse.user_id == user_id)
            .order_by(LearningCourse.created_at)
        )
    ).all()
    lessons = (
        await db.scalars(
            select(LearningCourseLesson)
            .where(LearningCourseLesson.user_id == user_id)
            .order_by(LearningCourseLesson.position)
        )
    ).all()
    by: dict[uuid.UUID, list[dict[str, Any]]] = {}
    for x in lessons:
        by.setdefault(x.course_id, []).append(
            {"concept_id": x.concept_id, "title": x.title, "status": x.status,
             "published": x.published, "content": x.content, "checks": x.checks}
        )  # fmt: skip
    return {
        "exported_at": _now().isoformat(),
        "courses": [
            {
                "title": c.title,
                "technology": c.technology,
                "level": c.level,
                "status": c.status,
                "version": c.version,
                "plan": c.plan,
                "lessons": by.get(c.id, []),
            }
            for c in courses
        ],
        "preferences": (await get_prefs(db, user_id)).model_dump(mode="json"),
        "evidence": [evidence_out(r).model_dump(mode="json") for r in ev],
        "cards": [card_out(c).model_dump(mode="json") for c in cards],
        "ai_invocations": [
            {
                "purpose": a.purpose,
                "reason": a.reason,
                "concept": a.concept,
                "provider": a.provider,
                "model": a.model,
                "input_tokens": a.input_tokens,
                "output_tokens": a.output_tokens,
                "cost_usd": float(a.cost_usd) if a.cost_usd is not None else None,
                "duration_ms": a.duration_ms,
                "outcome": a.outcome,
                "created_at": a.created_at.isoformat(),
            }
            for a in ai
        ],
    }


async def delete_all(db: AsyncSession, user_id: uuid.UUID) -> dict[str, int]:
    out: dict[str, int] = {}
    for name, model in (
        ("evidence", LearningEvidence),
        ("cards", LearningCard),
        ("ai_invocations", LearningAiInvocation),
        ("preferences", LearningPreferences),
        ("paths", LearningPath),
        ("course_jobs", LearningCourseJob),
        ("courses", LearningCourse),  # lessons go with their course
    ):
        res = await db.execute(delete(model).where(model.user_id == user_id))
        out[name] = int(res.rowcount or 0)  # type: ignore[attr-defined]
    await db.commit()
    return out
