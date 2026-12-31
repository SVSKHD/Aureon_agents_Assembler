"""What a project and a brand know about themselves, and the tasks of AI agents (docs/59).

So that an AI session needs no old conversation: it reads the sections it needs, works, and leaves
steps and a checkpoint for the next one. The script and the storyboard are the timeline's scenes,
the narration, captions and sound its clips, checks and approvals have tables of their own; none of
that is kept here a second time.

A task is no lock. Its edits pass the same revision check as everybody's; on top of it they are
refused when a person paused or cancelled the task, and when they touch scenes it was not given.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.studio import (
    StudioAgentTask,
    StudioApproval,
    StudioBrandContext,
    StudioCorrection,
    StudioProjectContext,
    StudioRevision,
)
from app.schemas.studio_context import (
    BRAND_SECTIONS,
    PROJECT_SECTIONS,
    StudioStep,
    StudioTaskIn,
    StudioTaskReportIn,
    StudioUsed,
)
from app.studio import edits, projects
from app.studio.documents import stable
from app.studio.errors import StudioError

MAX_SECTION = 100_000
MAX_CHECKPOINT = 20_000
MAX_DEPTH = 12
MAX_OPEN_TASKS = 5
OPEN = ("working", "paused")

# --- sections ----------------------------------------------------------------------------------


def _depth(node: Any, at: int = 0) -> None:
    if at > MAX_DEPTH:
        raise StudioError(422, "context_too_deep", "The content is nested too deeply.")
    for v in node.values() if isinstance(node, dict) else node if isinstance(node, list) else ():
        _depth(v, at + 1)


def _small(doc: Any, most: int, what: str) -> None:
    _depth(doc)
    try:
        text = stable(doc)
        size = len(text.encode())
    except ValueError:  # half a character, or a number that JSON does not have
        raise StudioError(422, "invalid_context", "This is no proper text or number.") from None
    if "\\u0000" in text:
        raise StudioError(422, "invalid_context", "Text must not contain NUL characters.")
    if size > most:
        raise StudioError(413, "context_too_large", f"{what} may have at most {most} bytes.")


def changed(kinds: dict[str, Any], section: str, old: dict[str, Any], changes: Any) -> Any:
    """The section after a merge patch, checked and without what is empty."""
    _small(changes, MAX_SECTION, "A change")
    new = edits.merged(old, changes)
    try:
        body = kinds[section].model_validate(new).model_dump(mode="json", exclude_defaults=True)
    except ValidationError as exc:
        e = exc.errors(include_url=False, include_input=False)[0]
        where = ".".join(str(x) for x in e["loc"])
        raise StudioError(422, "invalid_context", f"{section}.{where}: {e['msg']}"[:500]) from None
    _small(body, MAX_SECTION, "A section")
    return body


async def _latest(
    db: AsyncSession, brand: str, project_id: str | None, section: str
) -> StudioProjectContext | StudioBrandContext | None:
    m: Any = StudioBrandContext if project_id is None else StudioProjectContext
    q = select(m).where(m.brand_id == brand, m.section == section)
    if project_id is not None:
        q = q.where(m.project_id == project_id)
    found: Any = await db.scalar(q.order_by(m.version.desc()).limit(1))
    return found  # type: ignore[no-any-return]


async def save(
    db: AsyncSession, brand: str, project_id: str | None, section: str, *, base_version: int,
    changes: dict[str, Any], actor: uuid.UUID, task: StudioAgentTask | None = None,
) -> tuple[StudioProjectContext | StudioBrandContext, bool]:  # fmt: skip
    """A new version of a section of a project, or of the brand when `project_id` is None."""
    if project_id is not None:
        await projects.get_project(db, brand, project_id, lock=True, active=True)
    else:
        # Two first versions at once: one waits here for the other.
        await db.execute(
            select(func.pg_advisory_xact_lock(func.hashtext(f"studio.brand_context.{brand}")))
        )
    last = await _latest(db, brand, project_id, section)
    version = last.version if last else 0
    if version != base_version:
        raise StudioError(
            409, "context_conflict", f"'{section}' is at version {version}; read it again."
        )
    kinds = BRAND_SECTIONS if project_id is None else PROJECT_SECTIONS
    body = changed(kinds, section, last.body if last else {}, changes)
    if last is not None and body == last.body:
        return last, False
    row: StudioProjectContext | StudioBrandContext
    if project_id is None:
        row = StudioBrandContext(
            brand_id=brand, section=section, version=version + 1, body=body, created_by=actor
        )
    else:
        row = StudioProjectContext(
            brand_id=brand, project_id=project_id, section=section, version=version + 1,
            body=body, created_by=actor, task_id=task.id if task else None,
        )  # fmt: skip
    db.add(row)
    await db.flush()
    await db.refresh(row)
    return row, True


async def newest(
    db: AsyncSession, brand: str, project_id: str | None
) -> dict[str, StudioProjectContext | StudioBrandContext]:
    m: Any = StudioBrandContext if project_id is None else StudioProjectContext
    q = select(m).distinct(m.section).where(m.brand_id == brand)
    if project_id is not None:
        q = q.where(m.project_id == project_id)
    return {r.section: r for r in await db.scalars(q.order_by(m.section, m.version.desc()))}


async def versions(
    db: AsyncSession, brand: str, project_id: str, section: str, limit: int
) -> list[StudioProjectContext]:
    m = StudioProjectContext
    q = select(m).where(m.brand_id == brand, m.project_id == project_id, m.section == section)
    return list(await db.scalars(q.order_by(m.version.desc()).limit(limit)))


# --- the whole picture -------------------------------------------------------------------------


async def read(
    db: AsyncSession, brand: str, project_id: str, *, sections: Sequence[str],
    brand_sections: Sequence[str], scene_id: str | None, corrections: int,
) -> dict[str, Any]:  # fmt: skip
    p = await projects.get_project(db, brand, project_id)
    rev = await projects.get_revision(db, brand, project_id, p.current_revision)
    own, of_brand = await newest(db, brand, project_id), await newest(db, brand, None)
    approved = await db.scalar(
        select(StudioApproval.revision).where(
            StudioApproval.brand_id == brand, StudioApproval.project_id == project_id,
            StudioApproval.status == "active",
        )
    )  # fmt: skip
    scenes: list[dict[str, Any]] = []
    clips: list[dict[str, Any]] = []
    frames = fps = None
    if rev.timeline is not None:
        line = edits.outline(rev.timeline)
        frames, fps = line["frames"], line["fps"]
        for s in line["scenes"]:
            meta = s["meta"] or {}
            scenes.append(
                {k: s[k] for k in ("id", "name", "start", "duration", "clips")}
                | {"role": meta.get("role"), "script": meta.get("script")}
            )
        if scene_id is not None:
            if scene_id not in {s["id"] for s in scenes}:
                raise StudioError(404, "scene_not_found", "This scene is not in the project.")
            clips = [
                {"id": c["id"], "name": str(c.get("name", ""))[:200], "track": c["track"],
                 "start": c["start"], "duration": c["duration"], "text": c.get("text"),
                 "asset_id": c.get("assetId")}
                for c in rev.timeline["clips"] if c.get("sceneId") == scene_id
            ]  # fmt: skip
    return {
        "project_id": p.id, "title": rev.title, "state": p.state, "revision": rev.number,
        "frames": frames, "fps": fps, "changes_asked": p.review, "approved_revision": approved,
        "available": _sizes(own), "brand_available": _sizes(of_brand),
        "sections": [own[s] for s in sections if s in own],
        "brand_sections": [of_brand[s] for s in brand_sections if s in of_brand],
        "scenes": scenes, "clips": clips,
        "corrections": await list_corrections(db, brand, project_id, scene_id, corrections),
        "tasks": [told(t) for t in await list_tasks(db, brand, project_id, open_only=True)],
    }  # fmt: skip


def _sizes(rows: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"section": k, "version": r.version, "bytes": len(stable(r.body).encode())}
        for k, r in rows.items()
    ]


# --- corrections -------------------------------------------------------------------------------


async def list_corrections(
    db: AsyncSession, brand: str, project_id: str, scene_id: str | None, limit: int
) -> list[StudioCorrection]:
    """The newest first; of one scene: also those that name no scene."""
    c = StudioCorrection
    if limit < 1:
        return []
    q = select(c).where(c.brand_id == brand, c.project_id == project_id)
    if scene_id is not None:
        q = q.where((c.scene_id == scene_id) | c.scene_id.is_(None))
    return list(await db.scalars(q.order_by(c.created_at.desc(), c.id).limit(limit)))


async def _revision_exists(db: AsyncSession, brand: str, pid: str, number: int | None) -> None:
    if number is not None:
        await projects.get_revision(db, brand, pid, number)


async def correct(
    db: AsyncSession, brand: str, project_id: str, *, actor: uuid.UUID,
    task: StudioAgentTask | None = None, **fields: Any,
) -> StudioCorrection:  # fmt: skip
    await projects.get_project(db, brand, project_id, active=True)
    await _revision_exists(db, brand, project_id, fields.get("revision"))
    c = StudioCorrection(
        brand_id=brand, project_id=project_id, created_by=actor,
        task_id=task.id if task else None, **fields,
    )  # fmt: skip
    db.add(c)
    await db.flush()
    await db.refresh(c)
    return c


async def change_correction(
    db: AsyncSession, brand: str, project_id: str, cid: uuid.UUID, *, state: str,
    result: str | None, revision: int | None,
) -> StudioCorrection:  # fmt: skip
    await projects.get_project(db, brand, project_id, active=True)
    c = await db.scalar(
        select(StudioCorrection)
        .where(
            StudioCorrection.brand_id == brand, StudioCorrection.project_id == project_id,
            StudioCorrection.id == cid,
        )
        .with_for_update()
    )  # fmt: skip
    if c is None:
        raise StudioError(404, "correction_not_found", "Correction not found.")
    await _revision_exists(db, brand, project_id, revision)
    c.state = state
    c.result = c.result if result is None else result
    c.revision = c.revision if revision is None else revision
    c.updated_at = func.now()
    await db.flush()
    await db.refresh(c)
    return c


# --- tasks -------------------------------------------------------------------------------------


def told(t: StudioAgentTask) -> dict[str, Any]:
    """A task as the API shows it: the usage of its sessions added up. Unknown stays unknown."""
    names = [c.key for c in StudioAgentTask.__table__.columns if c.key != "brand_id"]
    out = {k: getattr(t, k) for k in names}
    total: dict[str, Any] = {}
    for one in t.usage.values():
        for k, v in one.items():
            total[k] = total.get(k, 0) + v
    return out | {"usage": StudioUsed(**total)}


async def list_tasks(
    db: AsyncSession, brand: str, project_id: str, *, open_only: bool = False, limit: int = 20
) -> list[StudioAgentTask]:
    t = StudioAgentTask
    q = select(t).where(t.brand_id == brand, t.project_id == project_id)
    if open_only:
        q = q.where(t.status.in_(OPEN))
    return list(await db.scalars(q.order_by(t.created_at.desc(), t.id).limit(limit)))


async def get_task(
    db: AsyncSession, brand: str, project_id: str, task_id: uuid.UUID
) -> StudioAgentTask:
    """Locked until the caller's transaction ends, so that a pause and an edit do not cross."""
    t = await db.scalar(
        select(StudioAgentTask)
        .where(
            StudioAgentTask.brand_id == brand, StudioAgentTask.project_id == project_id,
            StudioAgentTask.id == task_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )  # fmt: skip
    if t is None:
        raise StudioError(404, "task_not_found", "This task is not in this project.")
    return t


def _ended(t: StudioAgentTask) -> StudioError:
    if t.status == "cancelled":
        return StudioError(
            409, "task_ended", "A person ended this task. Ask them before you begin another."
        )
    return StudioError(409, "task_ended", f"The task is already {t.status}; begin a new one.")


def _paused() -> StudioError:
    return StudioError(
        409, "task_paused", "A person paused this task. Stop and wait until they let it go on."
    )


async def may_write(db: AsyncSession, brand: str, project_id: str, task: str | None) -> None:
    """For every change that an agent makes, whatever it is: a task it names has to be at work, and
    without one no task here may be paused, or leaving the task out would be a way round it."""
    q = select(StudioAgentTask).where(
        StudioAgentTask.brand_id == brand, StudioAgentTask.project_id == project_id
    )
    if task is None:
        if await db.scalar(q.where(StudioAgentTask.status == "paused").limit(1)):
            raise _paused()
        return
    try:
        t = await db.scalar(q.where(StudioAgentTask.id == uuid.UUID(task)))
    except ValueError:
        t = None
    if t is None:
        raise StudioError(404, "task_not_found", "This task is not in this project.")
    if t.status != "working":
        raise _paused() if t.status == "paused" else _ended(t)


async def working(
    db: AsyncSession, brand: str, project_id: str, task_id: uuid.UUID | None
) -> StudioAgentTask | None:
    """The task an edit is made for, if one is named. It must be allowed to go on."""
    if task_id is None:
        return None
    t = await get_task(db, brand, project_id, task_id)
    if t.status == "paused":
        raise _paused()
    if t.status != "working":
        raise _ended(t)
    return t


def check_scope(t: StudioAgentTask, old: dict[str, Any] | None, new: dict[str, Any]) -> None:
    """An edit for some scenes leaves everything else exactly as it was."""
    if t.scene_ids is None or old is None:
        return
    mine = set(t.scene_ids)
    rest = {k: v for k, v in old.items() if k not in ("scenes", "clips", "revision", "updatedAt")}
    if rest != {k: v for k, v in new.items() if k in rest or k not in old}:
        raise _beyond("the project itself")
    if [s["id"] for s in old["scenes"]] != [s["id"] for s in new["scenes"]]:
        raise _beyond("the order of the scenes")
    was = {s["id"]: s for s in old["scenes"]}
    for s in new["scenes"]:
        if s["id"] not in mine and s != was[s["id"]]:
            raise _beyond(f"scene {s['id']}")
    before, after = ({c["id"]: c for c in d["clips"]} for d in (old, new))
    for cid in before.keys() | after.keys():
        a, b = before.get(cid), after.get(cid)
        if a != b and any(c is not None and c.get("sceneId") not in mine for c in (a, b)):
            raise _beyond(f"clip {cid}")


def _beyond(what: str) -> StudioError:
    return StudioError(422, "task_out_of_scope", f"This task may not change {what}.")


def edited(t: StudioAgentTask, rev: StudioRevision) -> None:
    """The task made this revision."""
    rev.task_id = t.id
    t.last_revision = rev.number
    t.edits += 1
    t.updated_at = t.seen_at = func.now()


def _steps(rows: list[StudioStep]) -> list[dict[str, Any]]:
    if len({s.id for s in rows}) != len(rows):
        raise StudioError(422, "duplicate_step", "Every step needs an id of its own.")
    return [s.model_dump(mode="json", exclude_defaults=True) | {"state": s.state} for s in rows]


async def begin(
    db: AsyncSession, brand: str, project_id: str, body: StudioTaskIn, actor: uuid.UUID
) -> tuple[StudioAgentTask, bool]:
    """(task, created). The same request again while nothing was done yet gives the same task."""
    p = await projects.get_project(db, brand, project_id, lock=True, active=True)
    open_tasks = await list_tasks(db, brand, project_id, open_only=True)
    for t in open_tasks:
        same = (t.agent, t.goal, t.scene_ids) == (body.agent, body.goal, body.scene_ids)
        if same and t.created_by == actor and t.status == "working" and not t.edits:
            return t, False
    if any(t.status == "paused" for t in open_tasks):
        raise _paused()  # another goal is no way round it
    if len(open_tasks) >= MAX_OPEN_TASKS:
        raise StudioError(409, "too_many_tasks", "Too many open tasks; end or continue one.")
    if body.scene_ids is not None:
        rev = await projects.get_revision(db, brand, project_id, p.current_revision)
        known = {s["id"] for s in (rev.timeline or {"scenes": []})["scenes"]}
        if missing := [s for s in body.scene_ids if s not in known]:
            raise StudioError(404, "scene_not_found", f"Scene {missing[0]} is not in the project.")
    t = StudioAgentTask(
        brand_id=brand, project_id=project_id, agent=body.agent, goal=body.goal,
        scene_ids=body.scene_ids, steps=_steps(body.steps), first_revision=p.current_revision,
        last_revision=p.current_revision, created_by=actor,
    )  # fmt: skip
    db.add(t)
    await db.flush()
    await db.refresh(t)
    return t, True


def _note(t: StudioAgentTask, body: StudioTaskReportIn) -> None:
    if body.steps is not None:
        t.steps = _steps(body.steps)
    if body.checkpoint is not None:
        _small(body.checkpoint, MAX_CHECKPOINT, "A checkpoint")
        t.checkpoint = body.checkpoint
    if body.usage is not None:
        said = body.usage.model_dump(exclude_none=True)
        key = str(t.sessions)
        t.usage = {**t.usage, key: {**t.usage.get(key, {}), **said}}


async def _news(db: AsyncSession, t: StudioAgentTask) -> dict[str, Any]:
    """What others did since; from now on the task knows it."""
    p = await projects.get_project(db, t.brand_id, t.project_id)
    r = StudioRevision
    others = list(
        await db.scalars(
            select(r)
            .options(*projects.no_documents())
            .where(
                r.brand_id == t.brand_id, r.project_id == t.project_id,
                r.number > t.last_revision, r.task_id.is_distinct_from(t.id),
            )
            .order_by(r.number.desc())
            .limit(50)
        )
    )  # fmt: skip
    t.last_revision = p.current_revision
    t.seen_at = t.updated_at = func.now()
    await db.flush()
    await db.refresh(t)
    return {
        "task": told(t), "go_on": t.status == "working",
        "current_revision": p.current_revision, "by_others": others,
    }  # fmt: skip


async def report(
    db: AsyncSession, brand: str, project_id: str, task_id: uuid.UUID, body: StudioTaskReportIn
) -> dict[str, Any]:
    """Progress. A paused task may still say where it stopped; an ended one only what it cost."""
    t = await get_task(db, brand, project_id, task_id)
    if t.status not in OPEN and (body.steps is not None or body.checkpoint is not None):
        raise _ended(t)
    _note(t, body)
    return await _news(db, t)


async def go_on(
    db: AsyncSession, brand: str, project_id: str, task_id: uuid.UUID
) -> dict[str, Any]:
    """A later session of an agent takes the task up. A person's pause stays a pause."""
    t = await working(db, brand, project_id, task_id)
    assert t is not None
    t.sessions += 1
    return await _news(db, t)


async def end(
    db: AsyncSession, brand: str, project_id: str, task_id: uuid.UUID, *, status: str,
    result: str | None = None, actor: uuid.UUID | None = None,
    body: StudioTaskReportIn | None = None,
) -> StudioAgentTask:  # fmt: skip
    t = await get_task(db, brand, project_id, task_id)
    if t.status not in OPEN:
        raise _ended(t)
    if t.status == "paused" and actor is None:
        raise _paused()  # only a person ends what a person stopped
    if body is not None:
        _note(t, body)
    t.status, t.result = status, result or None
    t.stopped_by = actor
    t.ended_at = t.updated_at = func.now()
    await db.flush()
    await db.refresh(t)
    return t


async def hold(
    db: AsyncSession, brand: str, project_id: str, task_id: uuid.UUID, *, paused: bool,
    actor: uuid.UUID,
) -> StudioAgentTask:  # fmt: skip
    """A person pauses a task or lets it go on. Its next edit already feels it."""
    t = await get_task(db, brand, project_id, task_id)
    if t.status not in OPEN:
        raise _ended(t)
    t.status = "paused" if paused else "working"
    t.stopped_by = actor if paused else None
    t.updated_at = func.now()
    await db.flush()
    await db.refresh(t)
    return t
