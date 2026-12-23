"""/api/v1/runtime: graph workflow runs for the Astra runtime workspace (Phase 3,
PHASE_3_CONTRACTS.md section 8).

Reads are built only from durable rows (orch.tasks, orch.task_steps, orch.task_events,
plugins.executions, orch.side_effects, ai.usage). A number that was not measured is null,
never 0 or an estimate.

Ownership is the observatory's: a signed-in user sees their own runs, an admin sees every run,
and a run the caller may not see answers 404 (existence is not revealed). Mutations need the
session cookie, the CSRF header and an `Idempotency-Key`: a replay of the same request returns
the run as it is now and does not act again (orch.control_requests); the same key for another
request is 409 `idempotency_conflict`. A control the run's state does not allow is 409 with
`detail.code`. Reconcile is admin-only (403 for a non-admin who can see the run).

Graph runs use the engine's controls (app/orchestrator/graph_store.py). Legacy sequential runs
keep the Phase 1/2 controls (task_store pause / resume / cancel); retry and reconcile do not
exist for them and answer 409 `sequential_run`.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import uuid
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response, status
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.api.ui import ui_meta, ui_module
from app.auth.deps import CsrfProtected, Current, DbSession
from app.models.orch import OrchEvent, OrchSideEffect, OrchStep, OrchTask, OrchWorkflowVersion
from app.models.runtime import OrchControlRequest
from app.orchestrator import graph_store, task_store
from app.orchestrator import tasks as rules
from app.orchestrator.task_store import TaskError
from app.plugins import metrics
from app.plugins.workflows import WorkflowDefinition
from app.schemas.common import Page
from app.schemas.plugins import RunStatusLit
from app.schemas.runtime import (
    RuntimeControlIn,
    RuntimeEdge,
    RuntimeEventsPage,
    RuntimeGraph,
    RuntimeGraphNode,
    RuntimeReconcileIn,
    RuntimeRetryIn,
    RuntimeRunDetail,
    RuntimeRunSummary,
    RuntimeSideEffect,
    RuntimeStep,
)
from app.services import audit
from app.services.audit import ClientInfo

UI_MODULE = ui_module(
    "runtime", label="Workflow runtime", group="platform", icon="workflow", order=63
)
router = APIRouter(prefix="/v1/runtime", tags=["runtime"])

NOT_FOUND = {"code": "not_found"}
IdemKey = Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)]


def _admin(current: Current) -> bool:
    return bool(current.user.role.name == "admin")


def _http(exc: TaskError) -> HTTPException:
    return HTTPException(exc.status, {"code": exc.code, "detail": exc.message})


def _conflict(code: str, detail: str) -> HTTPException:
    return HTTPException(status.HTTP_409_CONFLICT, {"code": code, "detail": detail})


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


# --- reads --------------------------------------------------------------------------------------


def _step_key(s: OrchStep) -> str:
    """Graph steps have their key; a sequential step is named by its ordinal."""
    return s.step_key or str(s.ordinal)


def _summary(task: OrchTask, counts: dict[str, int], ai: metrics.RunAi) -> RuntimeRunSummary:
    return RuntimeRunSummary(
        id=task.id,
        workflow_id=task.workflow_id,
        workflow_version=task.workflow_version,
        title=task.title,
        status=task.status,  # type: ignore[arg-type]
        paused=task.paused,
        cancel_requested=task.cancel_requested,
        engine=task.engine,  # type: ignore[arg-type]
        python_only=task.python_only if task.engine == graph_store.ENGINE else None,
        created_at=task.created_at,
        finished_at=task.finished_at,
        step_counts=counts,
        ai_calls=ai.calls,
        ai_tokens=ai.tokens,
    )


async def _step_counts(db: DbSession, ids: list[uuid.UUID]) -> dict[uuid.UUID, dict[str, int]]:
    out: dict[uuid.UUID, dict[str, int]] = {i: {} for i in ids}
    if ids:
        for tid, st, n in await db.execute(
            select(OrchStep.task_id, OrchStep.status, func.count())
            .where(OrchStep.task_id.in_(ids))
            .group_by(OrchStep.task_id, OrchStep.status)
        ):
            out[tid][st] = int(n)
    return out


async def _summaries(db: DbSession, tasks: list[OrchTask]) -> list[RuntimeRunSummary]:
    ids = [t.id for t in tasks]
    counts = await _step_counts(db, ids)
    ai = await metrics.run_ai_usage(db, ids)
    return [_summary(t, counts[t.id], ai.get(t.id, metrics.RunAi())) for t in tasks]


def _current_execution(s: OrchStep, execs: list[Any]) -> Any | None:
    """The execution of the step's latest attempt: the one the engine recorded on the step
    (`output.execution_id`), else the newest execution started in the current attempt. A step
    that was re-queued (retry) and has not started again has none."""
    ref = (s.output or {}).get("execution_id")
    if ref:
        for x in execs:
            if str(x.id) == str(ref):
                return x
    if s.started_at is None:
        return None
    current = [x for x in execs if x.started_at >= s.started_at]
    return max(current, key=lambda x: (x.started_at, str(x.id))) if current else None


def _ms_between(start: Any, end: Any) -> int | None:
    if start is None or end is None:
        return None
    return max(0, int((end - start).total_seconds() * 1000))


def _step_out(s: OrchStep, x: Any | None, parent_key: str | None, prev: str | None) -> RuntimeStep:
    graph = s.step_key is not None
    depends_on = list(s.depends_on or []) if graph else ([prev] if prev else [])
    return RuntimeStep(
        id=s.id,
        key=_step_key(s),
        name=s.name,
        status=s.status,  # type: ignore[arg-type]
        skip_reason=s.skip_reason,
        parent_key=parent_key,
        iteration_index=s.iteration_index,
        depends_on=depends_on,
        trigger_rule=s.trigger_rule if graph else None,  # type: ignore[arg-type]
        condition=s.condition,
        plugin_id=s.plugin_id,
        plugin_version=s.plugin_version,
        isolation=x.isolation if x is not None else None,
        python_only=x.python_only if x is not None else None,
        attempt=s.attempt,
        max_attempts=s.max_attempts,
        error_code=s.error_code,
        execution_id=x.id if x is not None else None,
        approval_request_id=s.approval_request_id,
        artifact_refs=list(x.artifact_refs or []) if x is not None else None,
        ready_at=s.ready_at,
        started_at=s.started_at,
        finished_at=s.finished_at,
        queue_ms=_ms_between(s.ready_at, s.started_at),
        duration_ms=x.duration_ms if x is not None else None,
        cpu_ms=x.cpu_ms if x is not None else None,
        peak_memory_bytes=x.peak_memory_bytes if x is not None else None,
        resource_source=x.resource_source if x is not None else None,
        checkpoint_seq=s.checkpoint_seq if graph else None,
        fence=s.fence if graph else None,
        worker_id=x.worker_id if x is not None else None,
        sandbox_id=x.sandbox_id if x is not None else None,
        policy_violations=list(x.policy_violations or []) if x is not None else None,
        error_class=x.error_class if x is not None else None,
        execution_status=x.status if x is not None else None,
    )


def _owner_view(detail: RuntimeRunDetail, *, admin: bool) -> RuntimeRunDetail:
    """Worker, sandbox and lease identity is operator detail: admins only (SR-10)."""
    if admin:
        return detail
    return detail.model_copy(
        update={
            "steps": [
                st.model_copy(update={"worker_id": None, "sandbox_id": None, "fence": None})
                for st in detail.steps
            ],
            "side_effects": [se.model_copy(update={"fence": None}) for se in detail.side_effects]
            if detail.side_effects is not None
            else None,
        }
    )


async def _detail(db: DbSession, task: OrchTask) -> RuntimeRunDetail:
    from app.models.plugins import PluginExecution

    steps = list(
        await db.scalars(
            select(OrchStep)
            .where(OrchStep.task_id == task.id)
            .order_by(OrchStep.ordinal)
            .execution_options(populate_existing=True)
        )
    )
    execs = list(
        await db.scalars(
            select(PluginExecution)
            .where(PluginExecution.run_id == task.id)
            .execution_options(populate_existing=True)
        )
    )
    by_step: dict[uuid.UUID, list[Any]] = {}
    for x in execs:
        if x.step_id is not None:
            by_step.setdefault(x.step_id, []).append(x)
    keys = {s.id: _step_key(s) for s in steps}
    out: list[RuntimeStep] = []
    prev: str | None = None
    for s in steps:
        parent = keys.get(s.parent_step_id) if s.parent_step_id else None
        out.append(_step_out(s, _current_execution(s, by_step.get(s.id, [])), parent, prev))
        prev = keys[s.id]
    edges = sorted(
        {(d, st.key) for st in out if st.parent_key is None for d in st.depends_on},
    )
    ledger = list(
        await db.scalars(
            select(OrchSideEffect)
            .where(OrchSideEffect.task_id == task.id)
            .order_by(OrchSideEffect.id)
            .execution_options(populate_existing=True)
        )
    )
    (summary,) = await _summaries(db, [task])
    graph = task.engine == graph_store.ENGINE
    return RuntimeRunDetail(
        **summary.model_dump(),
        budget=dict(task.budget or {}) if graph else None,
        budget_used=dict(task.budget_used or {}) if graph else None,
        steps=out,
        edges=[RuntimeEdge(from_=a, to=b) for a, b in edges],
        correlation_id=task.correlation_id,
        side_effects=[
            RuntimeSideEffect(
                id=r.id,
                step_id=r.step_id,
                execution_id=r.execution_id,
                kind=r.kind,
                status=r.status,
                plugin_id=r.plugin_id,
                plugin_version=r.plugin_version,
                fence=r.fence,
                created_at=r.created_at,
                updated_at=r.updated_at,
            )
            for r in ledger
        ],
    )


async def _own_run(db: DbSession, current: Current, run_id: uuid.UUID) -> OrchTask:
    return await _visible_run(db, run_id, user_id=current.user.id, admin=_admin(current))


async def _visible_run(
    db: DbSession, run_id: uuid.UUID, *, user_id: uuid.UUID, admin: bool
) -> OrchTask:
    task = await db.get(OrchTask, run_id, populate_existing=True)
    if task is None or (not admin and task.owner_user_id != user_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND)
    return task


@router.get("/runs", response_model=Page[RuntimeRunSummary])
async def list_runs(
    response: Response,
    current: Current,
    db: DbSession,
    workflow_id: Annotated[str | None, Query(max_length=100)] = None,
    run_status: Annotated[RunStatusLit | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[RuntimeRunSummary]:
    """Runs (graph and sequential orch tasks), newest first. Owner-scoped; admins see all."""
    _no_store(response)
    conds: list[Any] = []
    if not _admin(current):
        conds.append(OrchTask.owner_user_id == current.user.id)
    if workflow_id:
        conds.append(OrchTask.workflow_id == workflow_id)
    if run_status:
        conds.append(OrchTask.status == run_status)
    total = await db.scalar(select(func.count()).select_from(OrchTask).where(*conds))
    tasks = list(
        await db.scalars(
            select(OrchTask)
            .where(*conds)
            .order_by(OrchTask.created_at.desc(), OrchTask.id)
            .limit(limit)
            .offset(offset)
        )
    )
    return Page(items=await _summaries(db, tasks), total=total or 0, limit=limit, offset=offset)


@router.get("/runs/{run_id}", response_model=RuntimeRunDetail)
async def get_run(
    run_id: uuid.UUID, response: Response, current: Current, db: DbSession
) -> RuntimeRunDetail:
    """A run with its steps (identity, graph, plugin, execution, timing, resources), its
    edges and its side-effect ledger rows."""
    _no_store(response)
    detail = await _detail(db, await _own_run(db, current, run_id))
    return _owner_view(detail, admin=_admin(current))


@router.get("/runs/{run_id}/events", response_model=RuntimeEventsPage)
async def get_run_events(
    run_id: uuid.UUID,
    response: Response,
    current: Current,
    db: DbSession,
    after_id: Annotated[int | None, Query(ge=0)] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> RuntimeEventsPage:
    """Trace events with `id > after_id`, oldest first (incremental polling). `last_id` is
    always present: the last id returned, else the cursor sent (null only when no cursor was
    sent and nothing exists yet). A full page (`len(items) == limit`) means more may follow."""
    from app.api.v1.observatory import _event_out

    _no_store(response)
    task = await _own_run(db, current, run_id)
    conds: list[Any] = [OrchEvent.task_id == task.id]
    if after_id is not None:
        conds.append(OrchEvent.id > after_id)
    rows = list(
        await db.scalars(select(OrchEvent).where(*conds).order_by(OrchEvent.id).limit(limit))
    )
    return RuntimeEventsPage(
        items=[_event_out(e) for e in rows], last_id=rows[-1].id if rows else after_id
    )


# --- workflow graph -----------------------------------------------------------------------------


def _v1_graph(row: OrchWorkflowVersion) -> RuntimeGraph:
    """A Phase 2 (v1) version has no compiled plan: its steps run in order, one per level."""
    defn = WorkflowDefinition.model_validate(row.definition)
    keys = [s.key for s in defn.steps]
    nodes = [
        RuntimeGraphNode.model_validate(
            {
                "key": s.key,
                "level": i,
                "plugin": s.plugin,
                "depends_on": [keys[i - 1]] if i else [],
            }
        )
        for i, s in enumerate(defn.steps)
    ]
    return RuntimeGraph(
        workflow_id=row.workflow_id,
        version=row.version,
        schema_version=1,
        nodes=nodes,
        edges=[RuntimeEdge(from_=a, to=b) for a, b in itertools.pairwise(keys)],
        levels=[[k] for k in keys],
        plan_sha256=None,
    )


@router.get(
    "/workflows/{workflow_id}/versions/{version}/graph",
    response_model=RuntimeGraph,
)
async def get_workflow_graph(
    workflow_id: str, version: int, current: Current, db: DbSession
) -> RuntimeGraph:
    """The compiled plan of a workflow version: nodes, edges and topological levels (step
    keys per level; steps in one level may run in parallel)."""
    row = await db.scalar(
        select(OrchWorkflowVersion).where(
            OrchWorkflowVersion.workflow_id == workflow_id, OrchWorkflowVersion.version == version
        )
    )
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND)
    if row.schema_version != 2:
        return _v1_graph(row)
    plan = row.plan or {}
    if not plan or not row.plan_sha256:
        raise _conflict("plan_missing", "this version has no compiled plan")
    return RuntimeGraph(
        workflow_id=row.workflow_id,
        version=row.version,
        schema_version=2,
        nodes=[RuntimeGraphNode.model_validate(n) for n in plan.get("steps") or []],
        edges=[RuntimeEdge(from_=e["from"], to=e["to"]) for e in plan.get("edges") or []],
        levels=[list(level) for level in plan.get("levels") or []],
        plan_sha256=row.plan_sha256,
    )


# --- controls -----------------------------------------------------------------------------------


def _digest(payload: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


async def _control(
    *,
    action: str,
    run_id: uuid.UUID,
    request: Request,
    response: Response,
    current: CsrfProtected,
    db: DbSession,
    key: str,
    body: dict[str, Any],
    apply: Callable[[OrchTask, str], Awaitable[None]],
    step_id: uuid.UUID | None = None,
    admin_only: bool = False,
) -> RuntimeRunDetail:
    _no_store(response)
    # Plain values: a rollback below expires the session's ORM objects (the user's too).
    user_id, is_admin = current.user.id, _admin(current)
    task = await _visible_run(db, run_id, user_id=user_id, admin=is_admin)
    if admin_only and not is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, {"code": "admin_required"})
    digest = _digest(
        {"action": action, "run_id": str(run_id), "step_id": str(step_id or ""), "body": body}
    )
    won = (
        await db.execute(
            pg_insert(OrchControlRequest)
            .values(
                user_id=user_id,
                idempotency_key=key,
                task_id=task.id,
                step_id=step_id,
                action=action,
                request_digest=digest,
            )
            .on_conflict_do_nothing(constraint="uq_orch_control_requests_key")
            .returning(OrchControlRequest.id)
        )
    ).first()
    if won is None:  # this key was used before (a concurrent twin waits on the unique index)
        prior = await db.scalar(
            select(OrchControlRequest).where(
                OrchControlRequest.user_id == user_id, OrchControlRequest.idempotency_key == key
            )
        )
        same = prior is not None and prior.request_digest == digest
        await db.rollback()
        if not same:
            raise _conflict(
                "idempotency_conflict", "this Idempotency-Key was used for another request"
            )
        response.headers["Idempotent-Replayed"] = "true"
        return _owner_view(
            await _detail(db, await _visible_run(db, run_id, user_id=user_id, admin=is_admin)),
            admin=is_admin,
        )
    actor = f"user:{user_id}"
    try:
        await apply(task, actor)
    except TaskError as exc:
        await db.rollback()  # also forgets the key: the same request may be sent again
        raise _http(exc) from exc
    audit.record(
        db,
        f"runtime_run_{action}",
        ClientInfo.from_request(request),
        actor_user_id=user_id,
        details={
            "task_id": str(run_id),
            **({"step_id": str(step_id)} if step_id else {}),
            **{k: v for k, v in body.items() if v is not None},
        },
    )
    await db.commit()
    return _owner_view(
        await _detail(db, await _visible_run(db, run_id, user_id=user_id, admin=is_admin)),
        admin=is_admin,
    )


def _graph(task: OrchTask) -> bool:
    return task.engine == graph_store.ENGINE


def _refuse_finished(task: OrchTask, verb: str) -> None:
    if task.status in rules.TERMINAL_TASK:
        raise TaskError(409, "task_finished", f"a finished run cannot be {verb}")


@router.post(
    "/runs/{run_id}/pause",
    response_model=RuntimeRunDetail,
    openapi_extra=ui_meta(label="Pause run", kind="action", danger="confirm"),
)
async def pause_run(
    run_id: uuid.UUID,
    request: Request,
    response: Response,
    current: CsrfProtected,
    db: DbSession,
    idempotency_key: IdemKey,
    body: RuntimeControlIn | None = None,
) -> RuntimeRunDetail:
    """Stop new step claims; running steps finish."""

    async def apply(task: OrchTask, actor: str) -> None:
        if _graph(task):
            await graph_store.pause_run(db, task.id, actor=actor)
        else:
            await task_store.pause_task(db, task.id, actor=actor)

    return await _control(
        action="pause", run_id=run_id, request=request, response=response, current=current,
        db=db, key=idempotency_key, body=(body or RuntimeControlIn()).model_dump(), apply=apply,
    )  # fmt: skip


@router.post(
    "/runs/{run_id}/resume",
    response_model=RuntimeRunDetail,
    openapi_extra=ui_meta(label="Resume run", kind="action", danger="confirm"),
)
async def resume_run(
    run_id: uuid.UUID,
    request: Request,
    response: Response,
    current: CsrfProtected,
    db: DbSession,
    idempotency_key: IdemKey,
    body: RuntimeControlIn | None = None,
) -> RuntimeRunDetail:
    """Allow step claims again."""

    async def apply(task: OrchTask, actor: str) -> None:
        if _graph(task):
            await graph_store.resume_run(db, task.id, actor=actor)
        else:
            await task_store.resume_task(db, task.id, actor=actor)

    return await _control(
        action="resume", run_id=run_id, request=request, response=response, current=current,
        db=db, key=idempotency_key, body=(body or RuntimeControlIn()).model_dump(), apply=apply,
    )  # fmt: skip


@router.post(
    "/runs/{run_id}/cancel",
    response_model=RuntimeRunDetail,
    openapi_extra=ui_meta(label="Cancel run", kind="action", danger="confirm"),
)
async def cancel_run(
    run_id: uuid.UUID,
    request: Request,
    response: Response,
    current: CsrfProtected,
    db: DbSession,
    idempotency_key: IdemKey,
    body: RuntimeControlIn | None = None,
) -> RuntimeRunDetail:
    """Cancel pending steps now and ask running ones to stop. The free-text reason goes to
    the audit log only; the trace records the code `cancelled_by_user`."""

    async def apply(task: OrchTask, actor: str) -> None:
        _refuse_finished(task, "cancelled")
        if _graph(task):
            await graph_store.cancel_run(db, task.id, actor=actor)
        else:
            await task_store.cancel_task(db, task.id, actor=actor)

    return await _control(
        action="cancel", run_id=run_id, request=request, response=response, current=current,
        db=db, key=idempotency_key, body=(body or RuntimeControlIn()).model_dump(), apply=apply,
    )  # fmt: skip


@router.post(
    "/runs/{run_id}/retry",
    response_model=RuntimeRunDetail,
    openapi_extra=ui_meta(label="Retry run", kind="action", danger="confirm"),
)
async def retry_run(
    run_id: uuid.UUID,
    request: Request,
    response: Response,
    current: CsrfProtected,
    db: DbSession,
    idempotency_key: IdemKey,
    body: RuntimeRetryIn | None = None,
) -> RuntimeRunDetail:
    """Re-queue the failed and cancelled steps (or the given ones) and the dependents
    skipped or cancelled because of them. Succeeded steps keep their outputs. `paused` sets
    the run's pause state explicitly (default false: it runs at once, whatever it was before);
    uncertain steps need an admin reconcile instead."""
    payload = body or RuntimeRetryIn()
    keys = sorted(set(payload.step_keys)) if payload.step_keys else None

    async def apply(task: OrchTask, actor: str) -> None:
        if not _graph(task):
            raise TaskError(409, "sequential_run", "retry exists for graph runs only")
        await graph_store.retry_run(db, task.id, actor=actor, step_keys=keys, paused=payload.paused)

    return await _control(
        action="retry", run_id=run_id, request=request, response=response, current=current,
        db=db, key=idempotency_key, body={"step_keys": keys, "paused": payload.paused},
        apply=apply,
    )  # fmt: skip


@router.post(
    "/runs/{run_id}/steps/{step_id}/reconcile",
    response_model=RuntimeRunDetail,
    openapi_extra=ui_meta(label="Reconcile step", kind="form", danger="confirm"),
)
async def reconcile_step(
    run_id: uuid.UUID,
    step_id: uuid.UUID,
    body: RuntimeReconcileIn,
    request: Request,
    response: Response,
    current: CsrfProtected,
    db: DbSession,
    idempotency_key: IdemKey,
) -> RuntimeRunDetail:
    """An operator's decision on an `uncertain` step (admin): `done` (the effect happened;
    the step succeeds) or `not_done` (it did not; the step runs again). The note goes to the
    audit log only."""

    async def apply(task: OrchTask, actor: str) -> None:
        if not _graph(task):
            raise TaskError(409, "sequential_run", "reconcile exists for graph runs only")
        await graph_store.reconcile_step(db, task.id, step_id, decision=body.decision, actor=actor)

    return await _control(
        action="reconcile", run_id=run_id, request=request, response=response, current=current,
        db=db, key=idempotency_key, body=body.model_dump(), apply=apply, step_id=step_id,
        admin_only=True,
    )  # fmt: skip
