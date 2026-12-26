"""Learning courses (docs/51-learning.md). Prefix /api/v1/learning.

GET    /catalog                         categories, levels, technologies (+ the person's own)
GET    /courses                         the person's courses with availability (full/partial/none)
POST   /courses/plan                    start a syllabus job from a request (AI)
GET    /courses/jobs?course_id=         recent jobs;  GET /courses/jobs/{id}  one job with steps
GET    /courses/{id}                    a course with its lessons and progress per concept
PATCH  /courses/{id}/plan               deterministic edits: reorder, rename, remove, add, level
POST   /courses/{id}/approve            approve the syllabus; generates the first module (AI)
POST   /courses/{id}/generate           generate a module or given lessons (AI)
POST   /courses/{id}/revise             propose a revised syllabus (AI)
POST   /courses/{id}/revision           accept or reject it
POST   /courses/{id}/publish            publish validated lessons
POST   /courses/{id}/position           where the person is (resume)
POST   /courses/{id}/archive            archive or restore;  DELETE /courses/{id}
GET    /courses/{id}/lessons/{lid}      a lesson's content and checks
POST   /courses/{id}/lessons/{lid}/checks  results of running its JavaScript in the app's sandbox
POST   /courses/{id}/lessons/{lid}/more    more explanation or examples (AI)
GET|POST /paths, PUT|DELETE /paths/{id}  learning paths (ordered courses)
GET    /packs                           prebuilt, checked courses ready to study (no AI)
POST   /packs/{id}/enroll               add one to your courses (again = the same course)
POST   /courses/{id}/pack-update        move an enrolled course to the newest pack version
POST   /courses/jobs/{id}/cancel        stop a running job after the part it is writing

AI routes pass the same gates as the mentor (server switch, consent, pause, configuration,
model, rate limit) and return 202 with a job; the budget is checked per call by the gateway and
fails the job with `budget_exceeded`. Session cookie on every route, CSRF on every write; every
row is the caller's own (another account's id is 404).
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.api.ui import ui_module
from app.api.v1.learning_ai import _gate
from app.auth.deps import CsrfProtected, Current, DbSession, SettingsDep
from app.core.config import Settings
from app.learning.settings import LearningSettings, LearningSettingsDep
from app.services import learning_courses as svc
from app.services.learning import LearningError

UI_MODULE = ui_module(
    "learning-courses", label="Learning courses", group="personal", icon="school", order=37
)
router = APIRouter(prefix="/v1/learning", tags=["learning"])
Obj = dict[str, Any]
ERRORS: dict[int | str, dict[str, Any]] = {403: {}, 404: {}, 409: {}, 422: {}, 429: {}, 503: {}}
Level = Literal["beginner", "intermediate", "advanced", "expert"]
Slug = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:-]{1,160}$")]


async def _run[T](work: Awaitable[T]) -> T:
    try:
        return await work
    except LearningError as exc:
        raise HTTPException(exc.status, exc.detail()) from None


async def _ai(
    request: Request, db: DbSession, uid: uuid.UUID, settings: Settings, lset: LearningSettings
) -> Callable[[uuid.UUID], svc.Runner]:
    gw, model = await _gate(request, db, uid, settings, lset, "mentor")
    maker = request.app.state.sessionmaker
    out = settings.AI_MAX_OUTPUT_TOKENS
    return lambda jid: svc.Runner(maker, gw, model, lset, out, uid, jid)


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PlanIn(_In):
    request: str = Field(min_length=3, max_length=2000)
    level: Level | None = None
    client_id: str | None = Field(default=None, max_length=64)
    voice: bool = False


class ModuleOrder(_In):
    key: Slug
    lessons: list[Slug] | None = None


class Rename(_In):
    module: Slug | None = None
    concept_id: Slug | None = None
    title: str = Field(min_length=2, max_length=120)


class AddLesson(_In):
    module: Slug
    title: str = Field(min_length=2, max_length=120)
    summary: str = Field(default="", max_length=400)


class AddModule(_In):
    title: str = Field(min_length=2, max_length=120)
    kind: Literal["core", "practice"] = "core"
    lessons: list[Annotated[str, Field(min_length=2, max_length=120)]] = Field(
        min_length=1, max_length=10
    )


class PlanEdit(_In):
    modules: list[ModuleOrder] | None = Field(default=None, max_length=12)
    rename: list[Rename] = Field(default_factory=list, max_length=40)
    remove: list[Slug] = Field(default_factory=list, max_length=120)
    add_lesson: AddLesson | None = None
    add_module: AddModule | None = None
    title: str | None = Field(default=None, min_length=3, max_length=120)
    level: Level | None = None


class GenerateIn(_In):
    module: Slug | None = None
    concepts: list[Slug] | None = Field(default=None, max_length=10)


class ReviseIn(_In):
    request: str = Field(min_length=3, max_length=2000)


class RevisionIn(_In):
    accept: bool


class PublishIn(_In):
    concepts: list[Slug] | None = None


class PositionIn(_In):
    concept_id: Slug


class ArchiveIn(_In):
    archived: bool


class RunResult(_In):
    output: str | None = Field(default=None, max_length=20_000)
    error: str | None = Field(default=None, max_length=2000)
    solution_passed: bool | None = None
    buggy_failed: bool | None = None
    detail: str | None = Field(default=None, max_length=2000)


class ChecksIn(_In):
    results: dict[Annotated[str, Field(max_length=48)], RunResult] = Field(max_length=10)


class MoreIn(_In):
    ask: str = Field(min_length=3, max_length=600)


class PathIn(_In):
    title: str = Field(min_length=2, max_length=120)
    course_ids: list[uuid.UUID] = Field(min_length=1, max_length=30)


@router.get("/catalog")
async def get_catalog(db: DbSession, current: Current) -> Obj:
    """The taxonomy (no content): a technology is studiable only through a published course."""
    return await svc.catalog_out(db, current.user.id)


@router.get("/courses")
async def courses(db: DbSession, current: Current, archived: bool = False) -> list[Obj]:
    return await svc.list_courses(db, current.user.id, archived)


@router.post("/courses/plan", status_code=202, responses=ERRORS)
async def plan(
    body: PlanIn,
    request: Request,
    db: DbSession,
    current: CsrfProtected,
    settings: SettingsDep,
    lset: LearningSettingsDep,
) -> Obj:
    mk = await _ai(request, db, current.user.id, settings, lset)
    return await _run(
        svc.start_plan(
            db, current.user.id, mk, body.request, body.level, body.client_id, body.voice
        )
    )


@router.get("/courses/jobs")
async def jobs(
    db: DbSession, current: Current, course_id: Annotated[uuid.UUID | None, Query()] = None
) -> list[Obj]:
    return await svc.list_jobs(db, current.user.id, course_id)


@router.post("/courses/jobs/{jid}/cancel", responses=ERRORS)
async def cancel(jid: uuid.UUID, db: DbSession, current: CsrfProtected) -> Obj:
    return await _run(svc.cancel_job(db, current.user.id, jid))


@router.get("/packs")
async def packs(db: DbSession, current: Current) -> list[Obj]:
    """Prebuilt courses whose every lesson passed the checks and whose code was executed when
    they were built. Studying them needs no AI."""
    return await svc.list_packs(db, current.user.id)


@router.post("/packs/{pack_id}/enroll", responses=ERRORS)
async def enroll(
    pack_id: Annotated[str, Path(pattern=r"^[a-z0-9][a-z0-9-]{2,63}$")],
    db: DbSession,
    current: CsrfProtected,
) -> Obj:
    return await _run(svc.enroll(db, current.user.id, pack_id))


@router.post("/courses/{cid}/pack-update", responses=ERRORS)
async def pack_update(cid: uuid.UUID, db: DbSession, current: CsrfProtected) -> Obj:
    return await _run(svc.update_from_pack(db, current.user.id, cid))


@router.get("/courses/jobs/{jid}", responses=ERRORS)
async def job(jid: uuid.UUID, db: DbSession, current: Current) -> Obj:
    return await _run(svc.get_job(db, current.user.id, jid))


@router.get("/courses/{cid}", responses=ERRORS)
async def course(cid: uuid.UUID, db: DbSession, current: Current) -> Obj:
    return await _run(svc.get_course(db, current.user.id, cid))


@router.patch("/courses/{cid}/plan", responses=ERRORS)
async def edit_plan(cid: uuid.UUID, body: PlanEdit, db: DbSession, current: CsrfProtected) -> Obj:
    return await _run(svc.edit_plan(db, current.user.id, cid, body.model_dump(exclude_none=True)))


@router.post("/courses/{cid}/approve", status_code=202, responses=ERRORS)
async def approve(
    cid: uuid.UUID,
    request: Request,
    db: DbSession,
    current: CsrfProtected,
    settings: SettingsDep,
    lset: LearningSettingsDep,
) -> Obj:
    mk = await _ai(request, db, current.user.id, settings, lset)
    return await _run(svc.approve_plan(db, current.user.id, cid, mk))


@router.post("/courses/{cid}/generate", status_code=202, responses=ERRORS)
async def generate(
    cid: uuid.UUID,
    body: GenerateIn,
    request: Request,
    db: DbSession,
    current: CsrfProtected,
    settings: SettingsDep,
    lset: LearningSettingsDep,
) -> Obj:
    mk = await _ai(request, db, current.user.id, settings, lset)
    return await _run(svc.start_lessons(db, current.user.id, cid, mk, body.module, body.concepts))


@router.post("/courses/{cid}/revise", status_code=202, responses=ERRORS)
async def revise(
    cid: uuid.UUID,
    body: ReviseIn,
    request: Request,
    db: DbSession,
    current: CsrfProtected,
    settings: SettingsDep,
    lset: LearningSettingsDep,
) -> Obj:
    mk = await _ai(request, db, current.user.id, settings, lset)
    return await _run(svc.start_revise(db, current.user.id, cid, mk, body.request))


@router.post("/courses/{cid}/revision", responses=ERRORS)
async def revision(cid: uuid.UUID, body: RevisionIn, db: DbSession, current: CsrfProtected) -> Obj:
    return await _run(svc.apply_revision(db, current.user.id, cid, body.accept))


@router.post("/courses/{cid}/publish", responses=ERRORS)
async def publish(cid: uuid.UUID, body: PublishIn, db: DbSession, current: CsrfProtected) -> Obj:
    return await _run(svc.publish(db, current.user.id, cid, body.concepts))


@router.post("/courses/{cid}/position", responses=ERRORS)
async def position(cid: uuid.UUID, body: PositionIn, db: DbSession, current: CsrfProtected) -> Obj:
    return await _run(svc.set_position(db, current.user.id, cid, body.concept_id))


@router.post("/courses/{cid}/archive", responses=ERRORS)
async def archive(cid: uuid.UUID, body: ArchiveIn, db: DbSession, current: CsrfProtected) -> Obj:
    return await _run(svc.archive(db, current.user.id, cid, body.archived))


@router.delete("/courses/{cid}", status_code=204, responses=ERRORS)
async def delete(cid: uuid.UUID, db: DbSession, current: CsrfProtected) -> Response:
    await _run(svc.delete_course(db, current.user.id, cid))
    return Response(status_code=204)


@router.get("/courses/{cid}/lessons/{lid}", responses=ERRORS)
async def lesson(cid: uuid.UUID, lid: uuid.UUID, db: DbSession, current: Current) -> Obj:
    return await _run(svc.get_lesson(db, current.user.id, cid, lid))


@router.post("/courses/{cid}/lessons/{lid}/checks", responses=ERRORS)
async def checks(
    cid: uuid.UUID, lid: uuid.UUID, body: ChecksIn, db: DbSession, current: CsrfProtected
) -> Obj:
    """The app ran the lesson's JavaScript in its sandboxed frame (no network, opaque origin).
    The server trusts these results as the person's own run; they only decide whether the
    person's own lesson is offered, never anything shared."""
    res = {k: v.model_dump() for k, v in body.results.items()}
    return await _run(svc.submit_checks(db, current.user.id, cid, lid, res))


@router.post("/courses/{cid}/lessons/{lid}/more", status_code=202, responses=ERRORS)
async def more(
    cid: uuid.UUID,
    lid: uuid.UUID,
    body: MoreIn,
    request: Request,
    db: DbSession,
    current: CsrfProtected,
    settings: SettingsDep,
    lset: LearningSettingsDep,
) -> Obj:
    mk = await _ai(request, db, current.user.id, settings, lset)
    return await _run(svc.start_more(db, current.user.id, cid, lid, mk, body.ask))


@router.get("/paths")
async def paths(db: DbSession, current: Current) -> list[Obj]:
    return await svc.list_paths(db, current.user.id)


@router.post("/paths", status_code=201, responses=ERRORS)
async def new_path(body: PathIn, db: DbSession, current: CsrfProtected) -> Obj:
    ids = [str(x) for x in body.course_ids]
    return await _run(svc.save_path(db, current.user.id, None, body.title, ids))


@router.put("/paths/{pid}", responses=ERRORS)
async def put_path(pid: uuid.UUID, body: PathIn, db: DbSession, current: CsrfProtected) -> Obj:
    ids = [str(x) for x in body.course_ids]
    return await _run(svc.save_path(db, current.user.id, pid, body.title, ids))


@router.delete("/paths/{pid}", status_code=204, responses=ERRORS)
async def del_path(pid: uuid.UUID, db: DbSession, current: CsrfProtected) -> Response:
    await _run(svc.delete_path(db, current.user.id, pid))
    return Response(status_code=204)
