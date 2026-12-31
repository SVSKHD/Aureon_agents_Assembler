"""Studio context: what a project and a brand know about themselves, and agents' tasks (docs/59).

GET  .../projects/{id}/context                       only the parts that are asked for
PUT  .../projects/{id}/context/{section}             a merge patch, as a new version
GET  .../projects/{id}/context/{section}/versions
GET|PUT /brands/{brand}/context[/{section}]          the same for the brand
GET|POST .../projects/{id}/corrections, POST .../corrections/{cid}
GET|POST .../projects/{id}/tasks                     an AI agent begins
POST .../tasks/{tid}/continue | report | end         the agent goes on, reports, ends
POST .../tasks/{tid}/pause | resume | cancel         a person decides
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Header, Query, Response

from app.api.v1.studio import HIDDEN, ProjectId, StudioRoute
from app.auth.deps import DbSession
from app.schemas.studio_context import (
    BrandSection,
    ProjectSection,
    StudioContextIn,
    StudioContextOut,
    StudioContextSaved,
    StudioContextSection,
    StudioCorrectionChangeIn,
    StudioCorrectionIn,
    StudioCorrectionOut,
    StudioTaskEndIn,
    StudioTaskIn,
    StudioTaskNews,
    StudioTaskOut,
    StudioTaskReportIn,
)
from app.studio import context, projects
from app.studio.access import CanEdit, CanView

router = APIRouter(prefix="/v1/studio", tags=["studio"], route_class=StudioRoute)
PROJECT = "/brands/{brand}/projects/{project_id}"
TASK = PROJECT + "/tasks/{task_id}"
# The agent task a change is made for. The MCP server sends it; the editor in the browser does not.
TaskHeader = Annotated[
    uuid.UUID | None, Header(alias="X-Studio-Task", description="The agent task this is done for")
]


@router.get(PROJECT + "/context", response_model=StudioContextOut, openapi_extra=HIDDEN)
async def get_context(
    project_id: ProjectId, ctx: CanView, db: DbSession,
    sections: Annotated[list[ProjectSection], Query(max_length=6)] = [],  # noqa: B006
    brand_sections: Annotated[list[BrandSection], Query(max_length=6)] = [],  # noqa: B006
    scene_id: Annotated[str | None, Query(max_length=120)] = None,
    corrections: Annotated[int, Query(ge=0, le=100)] = 10,
) -> Any:  # fmt: skip
    """Where a project stands. Without `sections` only what there is and how large it is; with
    `scene_id` the clips of that scene in short."""
    return await context.read(
        db, ctx.brand, project_id, sections=list(dict.fromkeys(sections)),
        brand_sections=list(dict.fromkeys(brand_sections)), scene_id=scene_id,
        corrections=corrections,
    )  # fmt: skip


@router.put(PROJECT + "/context/{section}", response_model=StudioContextSaved, openapi_extra=HIDDEN)
async def put_context(
    project_id: ProjectId, section: ProjectSection, body: StudioContextIn, ctx: CanEdit,
    db: DbSession, x_studio_task: TaskHeader = None,
) -> Any:  # fmt: skip
    """Change one section. The version before stays; an approval stays too: this is no part of
    what is published."""
    task = await context.working(db, ctx.brand, project_id, x_studio_task)
    row, created = await context.save(
        db, ctx.brand, project_id, section, base_version=body.base_version, changes=body.changes,
        actor=ctx.user_id, task=task,
    )  # fmt: skip
    if created:
        ctx.record(
            db, "context_saved", project=project_id, section=section, version=row.version,
            **({"task": str(task.id)} if task else {}),
        )  # fmt: skip
    out = _saved(row, created)
    await db.commit()
    return out


def _saved(row: Any, created: bool) -> StudioContextSaved:
    return StudioContextSaved(
        **StudioContextSection.model_validate(row).model_dump(), created=created
    )


@router.get(
    PROJECT + "/context/{section}/versions",
    response_model=list[StudioContextSection],
    openapi_extra=HIDDEN,
)
async def context_versions(
    project_id: ProjectId, section: ProjectSection, ctx: CanView, db: DbSession,
    limit: Annotated[int, Query(ge=1, le=50)] = 10,
) -> Any:  # fmt: skip
    """Earlier versions of a section, newest first."""
    await projects.get_project(db, ctx.brand, project_id)
    return await context.versions(db, ctx.brand, project_id, section, limit)


@router.get(
    "/brands/{brand}/context", response_model=list[StudioContextSection], openapi_extra=HIDDEN
)
async def get_brand_context(ctx: CanView, db: DbSession) -> Any:
    """What every video of the brand has to keep to."""
    return list((await context.newest(db, ctx.brand, None)).values())


@router.put(
    "/brands/{brand}/context/{section}", response_model=StudioContextSaved, openapi_extra=HIDDEN
)
async def put_brand_context(
    section: BrandSection, body: StudioContextIn, ctx: CanEdit, db: DbSession
) -> Any:
    """Change one section of the brand. Projects that exist are not changed by it."""
    row, created = await context.save(
        db, ctx.brand, None, section, base_version=body.base_version, changes=body.changes,
        actor=ctx.user_id,
    )  # fmt: skip
    if created:
        ctx.record(db, "brand_context_saved", section=section, version=row.version)
    out = _saved(row, created)
    await db.commit()
    return out


# --- corrections -------------------------------------------------------------------------------


@router.get(
    PROJECT + "/corrections", response_model=list[StudioCorrectionOut], openapi_extra=HIDDEN
)
async def list_corrections(
    project_id: ProjectId, ctx: CanView, db: DbSession,
    scene_id: Annotated[str | None, Query(max_length=120)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> Any:  # fmt: skip
    """What was asked to be corrected, newest first."""
    await projects.get_project(db, ctx.brand, project_id)
    return await context.list_corrections(db, ctx.brand, project_id, scene_id, limit)


@router.post(
    PROJECT + "/corrections",
    response_model=StudioCorrectionOut,
    status_code=201,
    openapi_extra=HIDDEN,
)
async def add_correction(
    project_id: ProjectId, body: StudioCorrectionIn, ctx: CanEdit, db: DbSession,
    x_studio_task: TaskHeader = None,
) -> Any:  # fmt: skip
    """Keep a correction with the project, so that nobody has to be told twice."""
    task = await context.working(db, ctx.brand, project_id, x_studio_task)
    c = await context.correct(
        db, ctx.brand, project_id, actor=ctx.user_id, task=task, **body.model_dump()
    )
    out = StudioCorrectionOut.model_validate(c)
    await db.commit()
    return out


@router.post(
    PROJECT + "/corrections/{correction_id}",
    response_model=StudioCorrectionOut,
    openapi_extra=HIDDEN,
)
async def change_correction(
    project_id: ProjectId, correction_id: uuid.UUID, body: StudioCorrectionChangeIn, ctx: CanEdit,
    db: DbSession,
) -> Any:  # fmt: skip
    """What became of it: done, taken back, or open again."""
    c = await context.change_correction(
        db, ctx.brand, project_id, correction_id, **body.model_dump()
    )
    out = StudioCorrectionOut.model_validate(c)
    await db.commit()
    return out


# --- tasks -------------------------------------------------------------------------------------


@router.get(PROJECT + "/tasks", response_model=list[StudioTaskOut], openapi_extra=HIDDEN)
async def list_tasks(
    project_id: ProjectId, ctx: CanView, db: DbSession,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> Any:  # fmt: skip
    """The tasks of AI agents on this project, newest first."""
    await projects.get_project(db, ctx.brand, project_id)
    rows = await context.list_tasks(db, ctx.brand, project_id, limit=limit)
    return [context.told(t) for t in rows]


@router.post(
    PROJECT + "/tasks",
    response_model=StudioTaskOut,
    status_code=201,
    responses={200: {"model": StudioTaskOut, "description": "Begun before"}},
    openapi_extra=HIDDEN,
)
async def begin_task(
    project_id: ProjectId, body: StudioTaskIn, response: Response, ctx: CanEdit, db: DbSession
) -> Any:
    """An AI agent says what it is going to do. Uses no AI by itself."""
    t, created = await context.begin(db, ctx.brand, project_id, body, ctx.user_id)
    if created:
        ctx.record(db, "task_begun", project=project_id, task=str(t.id), agent=t.agent)
    out = context.told(t)
    await db.commit()
    if not created:
        response.status_code = 200
    return out


@router.post(TASK + "/continue", response_model=StudioTaskNews, openapi_extra=HIDDEN)
async def continue_task(
    project_id: ProjectId, task_id: uuid.UUID, ctx: CanEdit, db: DbSession
) -> Any:
    """A new session of an agent takes a task up where the last one stopped."""
    out = StudioTaskNews.model_validate(await context.go_on(db, ctx.brand, project_id, task_id))
    ctx.record(db, "task_continued", project=project_id, task=str(task_id))
    await db.commit()
    return out


@router.post(TASK + "/report", response_model=StudioTaskNews, openapi_extra=HIDDEN)
async def report_task(
    project_id: ProjectId, task_id: uuid.UUID, body: StudioTaskReportIn, ctx: CanEdit, db: DbSession
) -> Any:
    """Steps, checkpoint and tokens so far. The answer says whether to go on, and what others
    changed meanwhile."""
    out = StudioTaskNews.model_validate(
        await context.report(db, ctx.brand, project_id, task_id, body)
    )
    await db.commit()
    return out


@router.post(TASK + "/end", response_model=StudioTaskOut, openapi_extra=HIDDEN)
async def end_task(
    project_id: ProjectId, task_id: uuid.UUID, body: StudioTaskEndIn, ctx: CanEdit, db: DbSession
) -> Any:
    """The agent is done, or could not do it."""
    t = await context.end(
        db, ctx.brand, project_id, task_id, status=body.status, result=body.result, body=body
    )
    ctx.record(db, "task_ended", project=project_id, task=str(task_id), status=t.status)
    out = context.told(t)
    await db.commit()
    return out


async def _hold(ctx: CanEdit, db: DbSession, pid: str, tid: uuid.UUID, paused: bool) -> Any:
    t = await context.hold(db, ctx.brand, pid, tid, paused=paused, actor=ctx.user_id)
    ctx.record(db, "task_paused" if paused else "task_resumed", project=pid, task=str(tid))
    out = context.told(t)
    await db.commit()
    return out


@router.post(TASK + "/pause", response_model=StudioTaskOut, openapi_extra=HIDDEN)
async def pause_task(project_id: ProjectId, task_id: uuid.UUID, ctx: CanEdit, db: DbSession) -> Any:
    """From now on the task's edits are refused. What it did stays."""
    return await _hold(ctx, db, project_id, task_id, True)


@router.post(TASK + "/resume", response_model=StudioTaskOut, openapi_extra=HIDDEN)
async def resume_task(
    project_id: ProjectId, task_id: uuid.UUID, ctx: CanEdit, db: DbSession
) -> Any:
    """Let a paused task go on."""
    return await _hold(ctx, db, project_id, task_id, False)


@router.post(TASK + "/cancel", response_model=StudioTaskOut, openapi_extra=HIDDEN)
async def cancel_task(
    project_id: ProjectId, task_id: uuid.UUID, ctx: CanEdit, db: DbSession
) -> Any:
    """End a task for good. What it did stays and can be undone like any other edit."""
    t = await context.end(db, ctx.brand, project_id, task_id, status="cancelled", actor=ctx.user_id)
    ctx.record(db, "task_cancelled", project=project_id, task=str(task_id))
    out = context.told(t)
    await db.commit()
    return out
