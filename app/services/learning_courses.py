# ruff: noqa: E501  (step texts read best unwrapped)
"""Learning courses (docs/51-learning.md): the course builder and curriculum management.

Generation runs as a background job per request (plan, lessons, revision, more examples). Each
job keeps its steps (what ran, with which model and tokens, what the checks found) so the app can
show progress truthfully. Model output is never shown or stored as content until it passed the
deterministic checks in app/learning/courses.py; JavaScript exercises are then executed by the
app in its sandboxed frame and reported back here (`submit_checks`). Nothing is studied before
the person approves it (`approve_plan`, `publish`).
"""

from __future__ import annotations

import asyncio
import copy
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.agents import BUDGET_OF
from app.ai.gateway import BudgetRefused, CallResult, ClaudeGateway, GatewayError
from app.core.logging import get_logger
from app.learning import catalog, mastery
from app.learning import courses as cz
from app.learning.settings import LearningSettings
from app.models.learning import (
    LearningAiInvocation,
    LearningCourse,
    LearningCourseJob,
    LearningCourseLesson,
    LearningEvidence,
    LearningPath,
)
from app.services.learning import LearningError, _ev

log = get_logger("learning.courses")
STALE = timedelta(minutes=10)
MAX_LESSONS_PER_JOB = 10
_RUNNING: set[asyncio.Task[None]] = set()


def _now() -> datetime:
    return datetime.now(UTC)


def _nf(what: str) -> LearningError:
    return LearningError(404, "not_found", f"No such {what}")


# --- reading --------------------------------------------------------------------------------


def availability(lessons: list[LearningCourseLesson]) -> dict[str, Any]:
    live = [lesson for lesson in lessons if lesson.status != "removed"]
    n = {
        s: sum(1 for lesson in live if lesson.status == s)
        for s in ("planned", "generating", "generated", "validated", "failed")
    }
    published = sum(1 for lesson in live if lesson.published)
    state = "none" if not published else "full" if published == len(live) else "partial"
    return {"lessons": len(live), "published": published, **n, "state": state}


def lesson_out(
    lesson: LearningCourseLesson, full: bool = False, state: dict[str, Any] | None = None
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": str(lesson.id),
        "concept_id": lesson.concept_id,
        "module_key": lesson.module_key,
        "position": lesson.position,
        "title": lesson.title,
        "summary": lesson.summary,
        "status": lesson.status,
        "published": lesson.published,
        "error": lesson.error,
        "version": lesson.version,
        "updated_at": lesson.updated_at,
        "checks": lesson.checks or {},
    }
    if state is not None:
        out["progress"] = state
    if full:
        out["content"] = lesson.content
        out["extras"] = lesson.extras or []
    return out


def course_out(
    c: LearningCourse,
    lessons: list[LearningCourseLesson] | None = None,
    states: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": str(c.id),
        "technology": c.technology,
        "technology_name": c.technology_name,
        "category": c.category,
        "level": c.level,
        "title": c.title,
        "objective": c.objective,
        "language": c.language,
        "run": c.run,
        "status": c.status,
        "version": c.version,
        "request": c.request,
        "plan": c.plan,
        "pending_plan": c.pending_plan,
        "review": c.review or {},
        "last_concept": c.last_concept,
        "published_at": c.published_at,
        "archived_at": c.archived_at,
        "created_at": c.created_at,
        "updated_at": c.updated_at,
    }
    if lessons is not None:
        out["availability"] = availability(lessons)
        out["lessons"] = [
            lesson_out(lesson, state=(states or {}).get(lesson.concept_id))
            for lesson in sorted(lessons, key=lambda x: x.position)
            if lesson.status != "removed"
        ]
    return out


async def _course(
    db: AsyncSession, uid: uuid.UUID, cid: uuid.UUID, lock: bool = False
) -> LearningCourse:
    q = select(LearningCourse).where(LearningCourse.id == cid, LearningCourse.user_id == uid)
    if lock:
        q = q.with_for_update()
    c = await db.scalar(q)
    if c is None:
        raise _nf("course")
    return c


async def _lessons(db: AsyncSession, cid: uuid.UUID) -> list[LearningCourseLesson]:
    return list(
        (
            await db.scalars(
                select(LearningCourseLesson)
                .where(LearningCourseLesson.course_id == cid)
                .order_by(LearningCourseLesson.position)
            )
        ).all()
    )


async def _states(
    db: AsyncSession, uid: uuid.UUID, concepts: list[str]
) -> dict[str, dict[str, Any]]:
    if not concepts:
        return {}
    rows = (
        await db.scalars(
            select(LearningEvidence).where(
                LearningEvidence.user_id == uid, LearningEvidence.concept.in_(concepts)
            )
        )
    ).all()
    by: dict[str, list[mastery.Ev]] = {}
    for r in rows:
        by.setdefault(r.concept, []).append(_ev(r))
    now = _now()
    return {
        c: {"level": mastery.concept_state(c, v, now).level, "evidence": len(v)}
        for c, v in by.items()
    }


async def list_courses(
    db: AsyncSession, uid: uuid.UUID, archived: bool = False
) -> list[dict[str, Any]]:
    q = select(LearningCourse).where(LearningCourse.user_id == uid)
    if not archived:
        q = q.where(LearningCourse.archived_at.is_(None))
    cs = (await db.scalars(q.order_by(LearningCourse.updated_at.desc()))).all()
    out = []
    for c in cs:
        out.append(course_out(c, await _lessons(db, c.id)))
        out[-1].pop("lessons", None)
        out[-1].pop("plan", None)
        out[-1].pop("pending_plan", None)
    return out


async def get_course(db: AsyncSession, uid: uuid.UUID, cid: uuid.UUID) -> dict[str, Any]:
    c = await _course(db, uid, cid)
    ls = await _lessons(db, cid)
    return course_out(c, ls, await _states(db, uid, [lesson.concept_id for lesson in ls]))


async def get_lesson(
    db: AsyncSession, uid: uuid.UUID, cid: uuid.UUID, lid: uuid.UUID
) -> dict[str, Any]:
    await _course(db, uid, cid)
    lesson = await db.scalar(
        select(LearningCourseLesson).where(
            LearningCourseLesson.id == lid,
            LearningCourseLesson.course_id == cid,
            LearningCourseLesson.user_id == uid,
        )
    )
    if lesson is None:
        raise _nf("lesson")
    st = (await _states(db, uid, [lesson.concept_id])).get(lesson.concept_id)
    return lesson_out(lesson, full=True, state=st)


async def catalog_out(db: AsyncSession, uid: uuid.UUID) -> dict[str, Any]:
    cs = (
        await db.scalars(
            select(LearningCourse).where(
                LearningCourse.user_id == uid, LearningCourse.archived_at.is_(None)
            )
        )
    ).all()
    by: dict[str, list[dict[str, str]]] = {}
    for c in cs:
        by.setdefault(c.technology, []).append(
            {"id": str(c.id), "title": c.title, "level": c.level, "status": c.status}
        )
    techs = catalog.as_list()
    known = {t["id"] for t in techs}
    custom = [
        {
            "id": c.technology,
            "name": c.technology_name,
            "category": c.category,
            "run": c.run,
            "docs": None,
            "custom": True,
        }
        for c in cs
        if c.technology not in known
    ]
    custom = list({str(t["id"]): t for t in custom}.values())
    return {
        "categories": catalog.CATEGORIES,
        "levels": list(catalog.LEVELS),
        "technologies": techs + custom,
        "courses": by,
    }


async def existing_index(
    db: AsyncSession, uid: uuid.UUID, exclude: uuid.UUID | None = None
) -> list[dict[str, Any]]:
    cs = (
        await db.scalars(
            select(LearningCourse).where(
                LearningCourse.user_id == uid, LearningCourse.archived_at.is_(None)
            )
        )
    ).all()
    out = []
    for c in cs:
        if c.id == exclude:
            continue
        concepts = {
            lesson["concept_id"]: lesson["title"]
            for m in (c.plan or {}).get("modules", [])
            for lesson in m.get("lessons", [])
        }
        out.append(
            {
                "id": str(c.id),
                "title": c.title,
                "technology": c.technology,
                "level": c.level,
                "concepts": concepts,
            }
        )
    return out


# --- jobs -----------------------------------------------------------------------------------


def job_out(j: LearningCourseJob) -> dict[str, Any]:
    return {
        "id": str(j.id),
        "course_id": str(j.course_id) if j.course_id else None,
        "kind": j.kind,
        "status": j.status,
        "request": j.request,
        "steps": j.steps or [],
        "error": j.error,
        "created_at": j.created_at,
        "updated_at": j.updated_at,
    }


async def get_job(db: AsyncSession, uid: uuid.UUID, jid: uuid.UUID) -> dict[str, Any]:
    j = await db.scalar(
        select(LearningCourseJob).where(
            LearningCourseJob.id == jid, LearningCourseJob.user_id == uid
        )
    )
    if j is None:
        raise _nf("job")
    if j.status == "running" and _now() - j.updated_at > STALE:
        j.status, j.error = (
            "failed",
            "interrupted: the server restarted while this ran; start it again",
        )
        j.steps = [
            *(j.steps or []),
            {
                "key": "interrupted",
                "label": "Interrupted",
                "status": "failed",
                "detail": j.error,
                "at": _now().isoformat(),
            },
        ]
        await db.commit()
    return job_out(j)


async def list_jobs(
    db: AsyncSession, uid: uuid.UUID, course_id: uuid.UUID | None
) -> list[dict[str, Any]]:
    q = select(LearningCourseJob).where(LearningCourseJob.user_id == uid)
    if course_id:
        q = q.where(LearningCourseJob.course_id == course_id)
    return [
        job_out(j)
        for j in (await db.scalars(q.order_by(LearningCourseJob.created_at.desc()).limit(20))).all()
    ]


class Runner:
    """Writes a job's steps as it goes (each in its own short transaction) and makes the AI calls."""

    def __init__(
        self,
        maker: async_sessionmaker[AsyncSession],
        gw: ClaudeGateway,
        model: str,
        lset: LearningSettings,
        max_out: int,
        uid: uuid.UUID,
        job_id: uuid.UUID,
    ) -> None:
        self.maker, self.gw, self.model, self.lset, self.max_out, self.uid, self.job_id = (
            maker,
            gw,
            model,
            lset,
            max_out,
            uid,
            job_id,
        )

    async def _job(self, s: AsyncSession) -> LearningCourseJob:
        j = await s.get(LearningCourseJob, self.job_id, with_for_update=True)
        assert j is not None
        return j

    async def step(
        self,
        key: str,
        label: str,
        status: str = "running",
        detail: str = "",
        ai: dict[str, Any] | None = None,
    ) -> None:
        async with self.maker() as s:
            j = await self._job(s)
            steps = [x for x in (j.steps or []) if x["key"] != key]
            prev = next((x for x in (j.steps or []) if x["key"] == key), None)
            entry: dict[str, Any] = {
                "key": key,
                "label": label,
                "status": status,
                "detail": detail,
                "at": _now().isoformat(),
            }
            kept = ai or (prev or {}).get("ai")
            if kept:
                entry["ai"] = kept
            # keep the original order of a step that is updated
            if prev is not None:
                idx = (j.steps or []).index(prev)
                steps.insert(idx, entry)
            else:
                steps.append(entry)
            j.steps, j.updated_at = steps, _now()
            await s.commit()

    async def finish(
        self, status: str, error: str | None = None, course_id: uuid.UUID | None = None
    ) -> None:
        async with self.maker() as s:
            j = await self._job(s)
            j.status, j.error, j.updated_at = status, error, _now()
            if course_id is not None:
                j.course_id = course_id
            await s.commit()

    async def ai(
        self, purpose: str, reason: str, concept: str | None, prompt: str, max_tokens: int
    ) -> tuple[str, dict[str, Any]]:
        """One model call; always recorded as an invocation (never its content)."""
        t0 = time.monotonic()
        call: CallResult | None = None
        try:
            call = await self.gw.call(
                agent="learning:course",
                budget=BUDGET_OF["learning"],
                system=cz.SYSTEM,
                messages=[{"role": "user", "content": prompt}],
                model=self.model,
                max_tokens=min(max_tokens, self.max_out),
                cache_conversation=False,
            )
            info = await self._record(
                purpose, reason, concept, "ok", int((time.monotonic() - t0) * 1000), call, None
            )
            return call.text, info
        except GatewayError as exc:
            await self._record(
                purpose,
                reason,
                concept,
                "budget" if isinstance(exc, BudgetRefused) else "error",
                int((time.monotonic() - t0) * 1000),
                getattr(exc, "call", None),
                exc.code,
            )
            raise

    async def _record(
        self,
        purpose: str,
        reason: str,
        concept: str | None,
        outcome: str,
        ms: int,
        call: CallResult | None,
        error: str | None,
    ) -> dict[str, Any]:
        async with self.maker() as s:
            row = LearningAiInvocation(
                user_id=self.uid,
                purpose=purpose,
                reason=reason,
                concept=concept,
                provider="anthropic",
                model=self.model,
                duration_ms=ms,
                outcome=outcome,
                error=error,
            )
            if call is not None:
                u = call.message.usage
                row.input_tokens, row.output_tokens, row.cost_usd, row.usage_id = (
                    u.input_tokens or 0,
                    u.output_tokens or 0,
                    call.cost_usd,
                    call.usage_id,
                )
            s.add(row)
            await s.commit()
            return {
                "provider": "anthropic",
                "model": self.model,
                "input_tokens": row.input_tokens,
                "output_tokens": row.output_tokens,
                "cost_usd": float(row.cost_usd) if row.cost_usd is not None else None,
                "duration_ms": ms,
            }


def _spawn(coro: Awaitable[None], name: str) -> None:
    task = asyncio.ensure_future(coro)
    task.set_name(name)
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)


async def _new_job(
    db: AsyncSession, uid: uuid.UUID, kind: str, request: str, course_id: uuid.UUID | None
) -> LearningCourseJob:
    j = LearningCourseJob(
        user_id=uid, kind=kind, request=request[:2000], course_id=course_id, steps=[]
    )
    db.add(j)
    await db.commit()
    await db.refresh(j)
    return j


async def _guarded(r: Runner, work: Callable[[], Awaitable[None]]) -> None:
    try:
        await work()
    except GatewayError as exc:
        await r.step(
            "ai",
            "AI provider",
            "failed",
            "The Learning AI budget is used up (or not set)."
            if isinstance(exc, BudgetRefused)
            else str(exc),
        )
        await r.finish("failed", "budget_exceeded" if isinstance(exc, BudgetRefused) else exc.code)
    except Exception as exc:  # never leave a job running
        log.error("learning_course_job_failed", error=type(exc).__name__)
        await r.finish("failed", "the job failed unexpectedly")


# --- plan -----------------------------------------------------------------------------------


async def start_plan(
    db: AsyncSession,
    uid: uuid.UUID,
    mk: Callable[[uuid.UUID], Runner],
    request: str,
    level: str | None,
    client_id: str | None,
    voice: bool = False,
) -> dict[str, Any]:
    if client_id:
        old = await db.scalar(
            select(LearningCourse).where(
                LearningCourse.user_id == uid, LearningCourse.client_id == client_id
            )
        )
        if old is not None:
            raise LearningError(409, "duplicate_request", "this request already made a course")
    existing = await existing_index(db, uid)
    job = await _new_job(db, uid, "plan", request, None)
    r = mk(job.id)

    async def work() -> None:
        await r.step(
            "understand",
            "Understanding what you want to learn",
            "running",
            "One AI call designs the syllabus",
        )
        prompt = cz.plan_prompt(request, level, list(catalog.CATEGORIES), existing)
        plan: cz.Plan | None = None
        info: dict[str, Any] = {}
        for attempt in (1, 2):
            text, info = await r.ai(
                "course_plan",
                "You asked for a new course" + (" by voice" if voice else ""),
                None,
                prompt,
                4000,
            )
            try:
                plan = cz.check_plan(cz.read_json(text))
                break
            except cz.Bad as exc:
                await r.step(
                    "check",
                    "Checking the syllabus",
                    "running" if attempt == 1 else "failed",
                    f"{exc}; {'asking again once' if attempt == 1 else 'not usable'}",
                    info,
                )
                prompt += (
                    f"\n\nYour previous answer was rejected: {exc}. Return the corrected JSON only."
                )
        if plan is None:
            await r.finish("failed", "the syllabus did not pass the checks twice")
            return
        n = sum(len(m.lessons) for m in plan.modules)
        await r.step(
            "understand",
            "Understanding what you want to learn",
            "done",
            f"{plan.title} · {plan.level}",
            info,
        )
        await r.step(
            "check",
            "Checking the syllabus",
            "done",
            f"{len(plan.modules)} modules, {n} lessons, every concept id unique and in place",
        )
        dup = cz.duplicates(plan, existing)
        await r.step(
            "duplicates",
            "Looking for courses and concepts you already have",
            "done",
            (
                f"{len(dup['courses'])} similar course(s), "
                if dup["courses"]
                else "No similar course, "
            )
            + (
                f"{len(dup['concepts'])} concept(s) already taught"
                if dup["concepts"]
                else "no repeated concepts"
            ),
        )
        pre = cz.prerequisites(plan, existing)
        covered = sum(1 for p in pre if p["course_id"])
        await r.step(
            "prerequisites",
            "Identifying prerequisites",
            "done",
            f"{len(pre)} prerequisite(s), {covered} covered by your courses"
            if pre
            else "None stated",
        )
        tech = catalog.get(plan.technology)
        sources = [s.model_dump() for s in plan.sources]
        if tech and tech.docs and not any(s["url"].startswith(tech.docs) for s in sources):
            sources.insert(0, {"title": f"{tech.name} documentation", "url": tech.docs})
        await r.step(
            "docs",
            "Official documentation",
            "done",
            f"{len(sources)} reference(s); links are listed, not fetched from here",
        )
        run = (
            "javascript"
            if cz.runnable(plan.language) and (tech is None or tech.run == "javascript")
            else "none"
        )
        async with r.maker() as s:
            c = LearningCourse(
                user_id=uid, client_id=client_id, technology=plan.technology, technology_name=tech.name if tech else plan.technology_name,
                category=tech.category if tech else (plan.category if plan.category in catalog.CATEGORIES else "programming"), level=plan.level, title=plan.title,
                objective=plan.objective, language=plan.language.lower(), run=run, status="draft", request=request[:2000],
                plan=plan.model_dump(), review={"duplicates": dup, "prerequisites": pre, "sources": sources},
            )  # fmt: skip
            s.add(c)
            await s.commit()
            await s.refresh(c)
            cid = c.id
        await r.step(
            "review",
            "Waiting for your approval",
            "done",
            "Review the syllabus, change it, then approve",
        )
        await r.finish("needs_approval", None, cid)

    _spawn(_guarded(r, work), "learning-plan")
    return job_out(job)


# --- syllabus edits (deterministic) ---------------------------------------------------------


def _slug(s: str, n: int = 48) -> str:
    v = re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:n].strip("-")
    return v or "item"


def _sync_lessons(
    c: LearningCourse, lessons: list[LearningCourseLesson]
) -> list[LearningCourseLesson]:
    """Make lesson rows follow the plan: order, module, titles; new concepts become planned rows."""
    by = {lesson.concept_id: lesson for lesson in lessons}
    pos = 0
    new: list[LearningCourseLesson] = []
    for m in c.plan["modules"]:
        for item in m["lessons"]:
            pos += 1
            row = by.get(item["concept_id"])
            if row is None:
                row = LearningCourseLesson(
                    user_id=c.user_id,
                    course_id=c.id,
                    concept_id=item["concept_id"],
                    module_key=m["key"],
                    position=pos,
                    title=item["title"],
                    summary=item.get("summary", ""),
                    status="planned",
                    version=c.version,
                )
                new.append(row)
            else:
                row.module_key, row.position, row.title, row.summary = (
                    m["key"],
                    pos,
                    item["title"],
                    item.get("summary", ""),
                )
                if row.status == "removed":
                    row.status = "planned"
    keep = {i["concept_id"] for m in c.plan["modules"] for i in m["lessons"]}
    for row in lessons:
        if row.concept_id not in keep:
            row.status, row.published = "removed", False
    return new


async def edit_plan(
    db: AsyncSession, uid: uuid.UUID, cid: uuid.UUID, body: dict[str, Any]
) -> dict[str, Any]:
    """Reorder modules or lessons, rename, remove lessons, add a lesson or a module, change the
    title or level. Checked like a generated plan; lesson rows follow (progress is by concept id,
    so nothing recorded is lost)."""
    c = await _course(db, uid, cid, lock=True)
    plan = copy.deepcopy(c.plan)
    mods = {m["key"]: m for m in plan["modules"]}
    if "modules" in body:  # full order: [{key, lessons: [concept ids]}]
        order = body["modules"]
        if sorted(m["key"] for m in order) != sorted(mods):
            raise LearningError(
                422, "bad_order", "the new order must contain every module exactly once"
            )
        all_items = {i["concept_id"]: i for m in plan["modules"] for i in m["lessons"]}
        out = []
        for m in order:
            src = mods[m["key"]]
            items = [
                all_items[x]
                for x in m.get("lessons", [i["concept_id"] for i in src["lessons"]])
                if x in all_items
            ]
            out.append({**src, "lessons": items})
        plan["modules"] = [m for m in out if m["lessons"]]
    for ren in body.get("rename", []):
        for m in plan["modules"]:
            if m["key"] == ren.get("module"):
                m["title"] = ren["title"]
            for i in m["lessons"]:
                if i["concept_id"] == ren.get("concept_id"):
                    i["title"] = ren["title"]
    if body.get("remove"):
        rm = set(body["remove"])
        for m in plan["modules"]:
            m["lessons"] = [i for i in m["lessons"] if i["concept_id"] not in rm]
        plan["modules"] = [m for m in plan["modules"] if m["lessons"]]
    if add := body.get("add_lesson"):
        m = next((x for x in plan["modules"] if x["key"] == add["module"]), None)
        if m is None:
            raise LearningError(422, "no_module", "no such module")
        cid_new = f"{c.technology}.{m['key']}.{_slug(add['title'])}"
        if any(i["concept_id"] == cid_new for x in plan["modules"] for i in x["lessons"]):
            raise LearningError(
                409, "duplicate_concept", "a lesson on that concept is already in the course"
            )
        m["lessons"].append(
            {"concept_id": cid_new, "title": add["title"], "summary": add.get("summary", "")}
        )
    if addm := body.get("add_module"):
        key = _slug(addm["title"], 40)
        if key in mods:
            raise LearningError(409, "duplicate_module", "a module with that name exists")
        plan["modules"].append(
            {
                "key": key,
                "title": addm["title"],
                "kind": addm.get("kind", "core"),
                "lessons": [
                    {"concept_id": f"{c.technology}.{key}.{_slug(t)}", "title": t, "summary": ""}
                    for t in addm["lessons"]
                ],
            }
        )
    try:
        checked = cz.check_plan(plan)
    except cz.Bad as exc:
        raise LearningError(422, "bad_plan", str(exc)) from None
    c.plan = checked.model_dump()
    for k in ("title", "level"):
        if body.get(k):
            setattr(c, k, body[k])
            c.plan[k] = body[k]
    c.updated_at = _now()
    if c.status != "draft":
        db.add_all(_sync_lessons(c, await _lessons(db, cid)))
    await db.commit()
    return await get_course(db, uid, cid)


# --- approval and lessons -------------------------------------------------------------------


async def approve_plan(
    db: AsyncSession, uid: uuid.UUID, cid: uuid.UUID, mk: Callable[[uuid.UUID], Runner]
) -> dict[str, Any]:
    c = await _course(db, uid, cid, lock=True)
    if c.status != "draft":
        raise LearningError(409, "not_draft", "this syllabus was already approved")
    c.status, c.updated_at = "building", _now()
    db.add_all(_sync_lessons(c, await _lessons(db, cid)))
    await db.commit()
    first = c.plan["modules"][0]["key"]
    return await start_lessons(db, uid, cid, mk, module=first)


async def start_lessons(
    db: AsyncSession,
    uid: uuid.UUID,
    cid: uuid.UUID,
    mk: Callable[[uuid.UUID], Runner],
    module: str | None = None,
    concepts: list[str] | None = None,
) -> dict[str, Any]:
    """Generate planned (or failed) lessons: one module, or the given concepts; at most
    MAX_LESSONS_PER_JOB per job so no request is larger than needed."""
    c = await _course(db, uid, cid)
    if c.status == "draft":
        raise LearningError(409, "not_approved", "approve the syllabus first")
    ls = await _lessons(db, cid)
    todo = [
        lesson
        for lesson in ls
        if lesson.status in ("planned", "failed")
        and (
            (concepts and lesson.concept_id in concepts)
            or (not concepts and (module is None or lesson.module_key == module))
        )
    ][:MAX_LESSONS_PER_JOB]
    if not todo:
        raise LearningError(
            409, "nothing_to_generate", "every selected lesson is already generated"
        )
    for lesson in todo:
        lesson.status, lesson.error = "generating", None
    await db.commit()
    job = await _new_job(db, uid, "lessons", ", ".join(lesson.title for lesson in todo), cid)
    r = mk(job.id)
    course = {"title": c.title, "level": c.level, "language": c.language, "objective": c.objective}
    work_items = [
        (
            lesson.id,
            lesson.concept_id,
            lesson.title,
            lesson.summary,
            [x.title for x in ls if x.module_key == lesson.module_key and x.id != lesson.id],
        )
        for lesson in todo
    ]

    async def work() -> None:
        ok = 0
        for lid, concept, title, summary, neighbours in work_items:
            key = f"lesson:{concept}"
            await r.step(key, f"Writing “{title}”", "running", "One AI call for this lesson")
            prompt = cz.lesson_prompt(
                course, {"concept_id": concept, "title": title, "summary": summary}, neighbours
            )
            result: tuple[cz.Lesson, dict[str, list[str]]] | None = None
            info: dict[str, Any] = {}
            err = ""
            for attempt in (1, 2):
                text, info = await r.ai(
                    "course_lesson", f"Writing the lesson “{title}”", concept, prompt, 6000
                )
                try:
                    result = cz.check_lesson(cz.read_json(text), concept)
                    break
                except cz.Bad as exc:
                    err = str(exc)
                    if attempt == 1:
                        await r.step(
                            key, f"Writing “{title}”", "running", f"{exc}; asking again once", info
                        )
                        prompt += f"\n\nYour previous answer was rejected: {exc}. Return the corrected JSON only."
            async with r.maker() as s:
                row = await s.get(LearningCourseLesson, lid, with_for_update=True)
                assert row is not None
                if result is None:
                    row.status, row.error = "failed", err[:400]
                    await s.commit()
                    await r.step(key, f"Writing “{title}”", "failed", err, info)
                    continue
                lesson, problems = result
                checks: dict[str, Any] = {}
                needs_run = 0
                for e in lesson.exercises:
                    if problems.get(e.id):
                        checks[e.id] = {"status": "failed", "detail": "; ".join(problems[e.id])}
                    elif e.kind in ("concept_check", "concept_compare"):
                        checks[e.id] = {"status": "passed", "detail": "structure checked"}
                    elif cz.runnable(e.language) and c.run == "javascript":
                        checks[e.id] = {
                            "status": "needs_run",
                            "detail": "to be run in the app's sandbox",
                        }
                        needs_run += 1
                    else:
                        checks[e.id] = {
                            "status": "not_runnable",
                            "detail": f"{e.language or 'this language'} can't be run here yet: shown as a worked example",
                        }
                row.content, row.checks, row.updated_at, row.version = (
                    lesson.model_dump(),
                    checks,
                    _now(),
                    c.version,
                )
                usable = sum(1 for v in checks.values() if v["status"] == "passed")
                row.status = (
                    "generated" if needs_run else ("validated" if usable >= 2 else "failed")
                )
                row.error = (
                    None if row.status != "failed" else "fewer than two exercises passed the checks"
                )
                await s.commit()
                ok += row.status != "failed"
            failed = sum(1 for v in checks.values() if v["status"] == "failed")
            await r.step(
                key,
                f"Writing “{title}”",
                "done" if row.status != "failed" else "failed",
                f"{len(lesson.exercises)} exercises: {sum(1 for v in checks.values() if v['status'] == 'passed')} checked, {needs_run} to run in the app, {failed} rejected"
                + (", visual: " + lesson.visual.kind if lesson.visual.kind != "none" else ""),
                info,
            )
        await r.finish("done" if ok else "failed", None if ok else "no lesson passed the checks")

    _spawn(_guarded(r, work), "learning-lessons")
    return job_out(job)


async def submit_checks(
    db: AsyncSession,
    uid: uuid.UUID,
    cid: uuid.UUID,
    lid: uuid.UUID,
    results: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """The app ran the JavaScript exercises in its sandbox: record each result. A predict-the-
    output answer is set to the real output (the code is the ground truth); a fix-the-bug
    exercise passes only if its tests failed on the buggy code and passed on the solution."""
    c = await _course(db, uid, cid)
    row = await db.scalar(
        select(LearningCourseLesson)
        .where(LearningCourseLesson.id == lid, LearningCourseLesson.course_id == c.id)
        .with_for_update()
    )
    if row is None or row.content is None:
        raise _nf("lesson")
    checks = dict(row.checks or {})
    content = copy.deepcopy(row.content)  # nested edits must not mutate the loaded value
    exs = {e["id"]: e for e in content["exercises"]}
    for ex_id, res in results.items():
        if ex_id not in exs or checks.get(ex_id, {}).get("status") != "needs_run":
            continue
        e = exs[ex_id]
        if res.get("error"):
            checks[ex_id] = {
                "status": "failed",
                "detail": f"did not run: {str(res['error'])[:200]}",
            }
        elif e["kind"] == "predict_output":
            actual = str(res.get("output", "")).rstrip("\n")
            if actual.strip() != e["answer"].strip():
                checks[ex_id] = {
                    "status": "passed",
                    "detail": "answer set to the real output",
                    "corrected_from": e["answer"],
                }
                e["answer"] = actual
            else:
                checks[ex_id] = {
                    "status": "passed",
                    "detail": "the expected output matches a real run",
                }
        elif e["kind"] == "fix_bug":
            good = bool(res.get("solution_passed")) and res.get("buggy_failed") is True
            checks[ex_id] = {
                "status": "passed" if good else "failed",
                "detail": "tests fail on the bug and pass on the fix"
                if good
                else "the tests do not tell the bug from the fix",
            }
        else:
            good = bool(res.get("solution_passed"))
            checks[ex_id] = {
                "status": "passed" if good else "failed",
                "detail": "the solution passes its tests"
                if good
                else str(res.get("detail", "the solution failed its tests"))[:200],
            }
    content["exercises"] = list(exs.values())
    row.content, row.checks = content, checks
    if not any(v["status"] == "needs_run" for v in checks.values()):
        usable = sum(1 for v in checks.values() if v["status"] == "passed")
        row.status = "validated" if usable >= 2 else "failed"
        row.error = None if usable >= 2 else "fewer than two exercises passed the checks"
    row.updated_at = _now()
    await db.commit()
    return lesson_out(row, full=True)


async def publish(
    db: AsyncSession, uid: uuid.UUID, cid: uuid.UUID, concepts: list[str] | None
) -> dict[str, Any]:
    c = await _course(db, uid, cid, lock=True)
    ls = await _lessons(db, cid)
    picked = [
        lesson
        for lesson in ls
        if lesson.status == "validated"
        and not lesson.published
        and (not concepts or lesson.concept_id in concepts)
    ]
    if not picked and not any(lesson.published for lesson in ls):
        raise LearningError(409, "nothing_validated", "no validated lesson to publish yet")
    for lesson in picked:
        lesson.published = True
    c.status, c.updated_at = "published", _now()
    c.published_at = c.published_at or _now()
    await db.commit()
    return await get_course(db, uid, cid)


# --- revision and more ----------------------------------------------------------------------


async def start_revise(
    db: AsyncSession,
    uid: uuid.UUID,
    cid: uuid.UUID,
    mk: Callable[[uuid.UUID], Runner],
    request: str,
) -> dict[str, Any]:
    c = await _course(db, uid, cid)
    existing = await existing_index(db, uid, exclude=cid)
    job = await _new_job(db, uid, "revise", request, cid)
    r = mk(job.id)
    current = copy.deepcopy(c.plan)
    tech = c.technology

    async def work() -> None:
        await r.step(
            "understand",
            "Revising the syllabus",
            "running",
            "One AI call; concept ids you keep stay the same",
        )
        prompt = cz.plan_prompt(
            request, current.get("level"), list(catalog.CATEGORIES), existing, revise=current
        )
        text, info = await r.ai("course_revise", "You asked to update a course", None, prompt, 4000)
        try:
            plan = cz.check_plan(cz.read_json(text))
            if plan.technology != tech:
                raise cz.Bad(f"a revision must stay on {tech}")
        except cz.Bad as exc:
            await r.step("understand", "Revising the syllabus", "failed", str(exc), info)
            await r.finish("failed", str(exc)[:400])
            return
        old = cz.check_plan(current)
        dropped = cz.keep_ids(old, plan)
        before = {i.concept_id for m in old.modules for i in m.lessons}
        added = [
            i.concept_id for m in plan.modules for i in m.lessons if i.concept_id not in before
        ]
        kept = len(before) - len(dropped)
        await r.step(
            "understand",
            "Revising the syllabus",
            "done",
            f"{kept} lesson(s) kept, {len(added)} added, {len(dropped)} removed",
            info,
        )
        async with r.maker() as s:
            row = await s.get(LearningCourse, cid, with_for_update=True)
            assert row is not None
            row.pending_plan = {
                **plan.model_dump(),
                "_diff": {"added": added, "dropped": dropped, "kept": kept},
            }
            await s.commit()
        await r.step(
            "review",
            "Waiting for your approval",
            "done",
            "Progress on kept concepts is unchanged; removed ones keep their history",
        )
        await r.finish("needs_approval", None, cid)

    _spawn(_guarded(r, work), "learning-revise")
    return job_out(job)


async def apply_revision(
    db: AsyncSession, uid: uuid.UUID, cid: uuid.UUID, accept: bool
) -> dict[str, Any]:
    c = await _course(db, uid, cid, lock=True)
    if not c.pending_plan:
        raise LearningError(409, "no_revision", "no revision is waiting")
    if accept:
        plan = {k: v for k, v in c.pending_plan.items() if k != "_diff"}
        c.plan, c.version, c.level, c.title, c.objective = (
            plan,
            c.version + 1,
            plan["level"],
            plan["title"],
            plan["objective"],
        )
        if c.status != "draft":
            db.add_all(_sync_lessons(c, await _lessons(db, cid)))
    c.pending_plan, c.updated_at = None, _now()
    await db.commit()
    return await get_course(db, uid, cid)


async def start_more(
    db: AsyncSession,
    uid: uuid.UUID,
    cid: uuid.UUID,
    lid: uuid.UUID,
    mk: Callable[[uuid.UUID], Runner],
    ask: str,
) -> dict[str, Any]:
    await _course(db, uid, cid)
    row = await db.scalar(
        select(LearningCourseLesson).where(
            LearningCourseLesson.id == lid, LearningCourseLesson.course_id == cid
        )
    )
    if row is None or row.content is None:
        raise _nf("lesson")
    job = await _new_job(db, uid, "more", ask, cid)
    r = mk(job.id)
    lesson = {"concept_id": row.concept_id, "title": row.title}

    async def work() -> None:
        await r.step("more", "Writing more explanation and examples", "running", ask[:120])
        text, info = await r.ai(
            "course_more",
            "You asked for more on a lesson",
            lesson["concept_id"],
            cz.more_prompt(lesson, ask),
            2000,
        )
        try:
            extras = cz.check_extras(cz.read_json(text))
        except cz.Bad as exc:
            await r.step("more", "Writing more explanation and examples", "failed", str(exc), info)
            await r.finish("failed", str(exc)[:400])
            return
        async with r.maker() as s:
            x = await s.get(LearningCourseLesson, lid, with_for_update=True)
            assert x is not None
            x.extras = [
                *(x.extras or []),
                *[{**e.model_dump(), "ask": ask[:200], "checked": False} for e in extras.extras],
            ][-12:]
            x.updated_at = _now()
            await s.commit()
        await r.step(
            "more",
            "Writing more explanation and examples",
            "done",
            f"{len(extras.extras)} added (extra examples are not executed)",
            info,
        )
        await r.finish("done")

    _spawn(_guarded(r, work), "learning-more")
    return job_out(job)


# --- small updates --------------------------------------------------------------------------


async def set_position(
    db: AsyncSession, uid: uuid.UUID, cid: uuid.UUID, concept: str
) -> dict[str, Any]:
    c = await _course(db, uid, cid, lock=True)
    c.last_concept, c.updated_at = concept, _now()
    await db.commit()
    return {"last_concept": concept}


async def archive(db: AsyncSession, uid: uuid.UUID, cid: uuid.UUID, on: bool) -> dict[str, Any]:
    c = await _course(db, uid, cid, lock=True)
    c.archived_at = _now() if on else None
    c.updated_at = _now()
    await db.commit()
    return await get_course(db, uid, cid)


async def delete_course(db: AsyncSession, uid: uuid.UUID, cid: uuid.UUID) -> None:
    c = await _course(db, uid, cid, lock=True)
    await db.delete(c)
    await db.commit()


def path_out(p: LearningPath) -> dict[str, Any]:
    return {
        "id": str(p.id),
        "title": p.title,
        "course_ids": p.course_ids,
        "archived_at": p.archived_at,
        "updated_at": p.updated_at,
    }


async def list_paths(db: AsyncSession, uid: uuid.UUID) -> list[dict[str, Any]]:
    return [
        path_out(p)
        for p in (
            await db.scalars(
                select(LearningPath)
                .where(LearningPath.user_id == uid, LearningPath.archived_at.is_(None))
                .order_by(LearningPath.updated_at.desc())
            )
        ).all()
    ]


async def save_path(
    db: AsyncSession, uid: uuid.UUID, pid: uuid.UUID | None, title: str, course_ids: list[str]
) -> dict[str, Any]:
    owned = {
        str(x)
        for x in (
            await db.scalars(select(LearningCourse.id).where(LearningCourse.user_id == uid))
        ).all()
    }
    if any(x not in owned for x in course_ids):
        raise LearningError(422, "unknown_course", "a learning path can only hold your own courses")
    if len(set(course_ids)) != len(course_ids):
        raise LearningError(422, "repeated_course", "a course appears twice")
    if pid is None:
        p = LearningPath(user_id=uid, title=title, course_ids=course_ids)
        db.add(p)
    else:
        p2 = await db.scalar(
            select(LearningPath).where(LearningPath.id == pid, LearningPath.user_id == uid)
        )
        if p2 is None:
            raise _nf("learning path")
        p = p2
        p.title, p.course_ids, p.updated_at = title, course_ids, _now()
    await db.commit()
    await db.refresh(p)
    return path_out(p)


async def delete_path(db: AsyncSession, uid: uuid.UUID, pid: uuid.UUID) -> None:
    p = await db.scalar(
        select(LearningPath).where(LearningPath.id == pid, LearningPath.user_id == uid)
    )
    if p is None:
        raise _nf("learning path")
    await db.delete(p)
    await db.commit()


async def counts(db: AsyncSession, uid: uuid.UUID) -> dict[str, int]:
    n = await db.scalar(
        select(func.count()).select_from(LearningCourse).where(LearningCourse.user_id == uid)
    )
    return {"courses": int(n or 0)}
