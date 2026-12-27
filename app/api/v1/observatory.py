"""/api/v1/observatory: durable traces of runs, plugin executions and AI calls (Phase 2,
docs/platform/EXECUTION_TRACING.md). Read-only, except the per-workflow AI switch (Phase 5,
admin only; docs/platform/PHASE_5_OBSERVATORY.md).

Ownership: a signed-in user sees their own runs, executions, traces and the AI calls attributed
to them; an admin sees all. Anything else answers 404 (existence is not revealed). Executions
expose only the redacted input preview, never raw inputs.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Path, Query, Request, status
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.api.ui import ui_meta, ui_module
from app.auth.deps import CsrfProtected, Current, DbSession
from app.models.ai import Usage
from app.models.orch import (
    OrchEvent,
    OrchStep,
    OrchTask,
    OrchWorkflow,
    OrchWorkflowAiPolicy,
    OrchWorkflowVersion,
)
from app.models.plugins import PluginExecution
from app.observatory import insights
from app.plugins import metrics
from app.plugins.executor import TRUNCATED_MARK
from app.schemas.common import Page
from app.schemas.observatory import (
    AiPolicyIn,
    AiPolicyOut,
    AiRecommendationOut,
    AttentionOut,
    FailureGroupOut,
    OperationCountsOut,
    OperationOut,
    RunOperationsOut,
)
from app.schemas.plugins import (
    AiBreakdownOut,
    AiCallOut,
    AiTokenTotalsOut,
    AiTotalsOut,
    AnalyticsOut,
    EstimateOut,
    ExecutionDetailOut,
    ExecutionSummaryOut,
    FailureCountOut,
    PluginUsageOut,
    RunDetailOut,
    RunStepOut,
    RunSummaryOut,
    RuntimeStatsOut,
    TotalsOut,
    TraceEventOut,
    TraceOut,
)
from app.services import audit
from app.services.audit import ClientInfo

UI_MODULE = ui_module(
    "observatory", label="Observatory", group="platform", icon="activity", order=62
)
router = APIRouter(prefix="/v1/observatory", tags=["observatory"])

NOT_FOUND = {"code": "not_found"}


def _admin(current: Current) -> bool:
    return bool(current.user.role.name == "admin")


# --- converters -------------------------------------------------------------------------------


def _event_out(e: OrchEvent) -> TraceEventOut:
    return TraceEventOut(
        id=e.id,
        event_uuid=e.event_uuid,
        parent_event_uuid=e.parent_event_uuid,
        task_id=e.task_id,
        step_id=e.step_id,
        event=e.event,
        actor=e.actor,
        correlation_id=e.correlation_id,
        execution_id=e.execution_id,
        plugin_id=e.plugin_id,
        plugin_version=e.plugin_version,
        status=e.status,
        duration_ms=e.duration_ms,
        detail=e.detail or {},
        created_at=e.created_at,
    )


def _exec_summary(x: PluginExecution) -> dict[str, Any]:
    return {
        "id": x.id,
        "plugin_id": x.plugin_id,
        "plugin_version": x.plugin_version,
        "status": x.status,
        "correlation_id": x.correlation_id,
        "run_id": x.run_id,
        "step_id": x.step_id,
        "workflow_id": x.workflow_id,
        "workflow_version": x.workflow_version,
        "attempt": x.attempt,
        "error_class": x.error_class,
        "error_code": x.error_code,
        "python_only": x.python_only,
        "ai_calls": x.ai_calls,
        "started_at": x.started_at,
        "finished_at": x.finished_at,
        "duration_ms": x.duration_ms,
        # Phase 3 observability (additive)
        "isolation": x.isolation,
        "worker_id": x.worker_id,
        "sandbox_id": x.sandbox_id,
        "fence": x.fence,
        "queue_ms": x.queue_ms,
        "cpu_ms": x.cpu_ms,
        "peak_memory_bytes": x.peak_memory_bytes,
        "resource_source": x.resource_source,
        "policy_violation_count": len(x.policy_violations or []),
    }


def _ai_out(u: Usage) -> AiCallOut:
    known = bool(u.cost_known) and u.outcome != "reserved"
    return AiCallOut(
        id=u.id,
        at=u.at,
        provider=u.provider,
        model=u.model,
        response_model=u.response_model,
        agent=u.agent,
        purpose=u.purpose,
        necessity=u.necessity,
        category=u.category,
        outcome=u.outcome,
        input_tokens=u.input_tokens if u.tokens_known else None,
        output_tokens=u.output_tokens if u.tokens_known else None,
        cache_read_tokens=u.cache_read_tokens if u.tokens_known else None,
        cache_write_tokens=u.cache_write_tokens if u.tokens_known else None,
        tokens_known=u.tokens_known,
        cost_usd=u.cost_usd if known else None,
        cost_known=known,
        latency_ms=u.latency_ms,
        retry_count=u.retry_count,
        correlation_id=u.correlation_id,
        workflow_id=u.workflow_id,
        workflow_version=u.workflow_version,
        run_id=u.run_id,
        step_id=u.step_id,
        execution_id=u.execution_id,
    )


def _ai_totals(calls: list[AiCallOut]) -> AiTotalsOut:
    counted = calls  # a model refusal is a real, billed call: counted
    return AiTotalsOut(
        calls=len(counted),
        input_tokens=sum(c.input_tokens or 0 for c in counted if c.tokens_known),
        output_tokens=sum(c.output_tokens or 0 for c in counted if c.tokens_known),
        tokens_unknown_calls=sum(1 for c in counted if not c.tokens_known),
        cost_known_usd=sum((c.cost_usd for c in counted if c.cost_usd is not None), Decimal(0)),
        cost_unknown_calls=sum(1 for c in counted if not c.cost_known),
    )


async def _run_summaries(db: DbSession, tasks: list[OrchTask]) -> list[RunSummaryOut]:
    ids = [t.id for t in tasks]
    steps: dict[uuid.UUID, int] = {}
    execs: dict[uuid.UUID, int] = {}
    ai: dict[uuid.UUID, int] = {}
    if ids:
        for tid, n in await db.execute(
            select(OrchStep.task_id, func.count())
            .where(OrchStep.task_id.in_(ids))
            .group_by(OrchStep.task_id)
        ):
            steps[tid] = int(n)
        for rid, n in await db.execute(
            select(PluginExecution.run_id, func.count())
            .where(PluginExecution.run_id.in_(ids))
            .group_by(PluginExecution.run_id)
        ):
            execs[rid] = int(n)
        for rid, n in await db.execute(
            select(Usage.run_id, func.count()).where(Usage.run_id.in_(ids)).group_by(Usage.run_id)
        ):
            ai[rid] = int(n)
    return [
        RunSummaryOut(
            id=t.id,
            title=t.title,
            status=t.status,
            owner_user_id=t.owner_user_id,
            workflow_id=t.workflow_id,
            workflow_version=t.workflow_version,
            correlation_id=t.correlation_id,
            steps=steps.get(t.id, 0),
            executions=execs.get(t.id, 0),
            ai_calls=ai.get(t.id, 0),
            created_at=t.created_at,
            finished_at=t.finished_at,
        )
        for t in tasks
    ]


# --- runs -------------------------------------------------------------------------------------


@router.get("/runs", response_model=Page[RunSummaryOut])
async def list_runs(
    current: Current,
    db: DbSession,
    workflow_id: Annotated[str | None, Query(max_length=100)] = None,
    run_status: Annotated[str | None, Query(alias="status", max_length=24)] = None,
    all_owners: Annotated[bool, Query(alias="all")] = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[RunSummaryOut]:
    """Orch tasks (workflow runs and ad-hoc tasks), newest first. `all=true` for admins."""
    conds: list[Any] = []
    if not (_admin(current) and all_owners):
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
    return Page(items=await _run_summaries(db, tasks), total=total or 0, limit=limit, offset=offset)


async def _own_run(db: DbSession, current: Current, run_id: uuid.UUID) -> OrchTask:
    task = await db.get(OrchTask, run_id)
    if task is None or (not _admin(current) and task.owner_user_id != current.user.id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND)
    return task


@router.get("/runs/{run_id}", response_model=RunDetailOut)
async def get_run(run_id: uuid.UUID, current: Current, db: DbSession) -> RunDetailOut:
    """A run with its steps, every trace event, its plugin executions and AI calls."""
    task = await _own_run(db, current, run_id)
    steps = list(
        await db.scalars(
            select(OrchStep).where(OrchStep.task_id == task.id).order_by(OrchStep.ordinal)
        )
    )
    events = list(
        await db.scalars(
            select(OrchEvent).where(OrchEvent.task_id == task.id).order_by(OrchEvent.id)
        )
    )
    execs = list(
        await db.scalars(
            select(PluginExecution)
            .where(PluginExecution.run_id == task.id)
            .order_by(PluginExecution.started_at, PluginExecution.id)
        )
    )
    usage = list(
        await db.scalars(
            select(Usage)
            .where(
                or_(
                    Usage.run_id == task.id,
                    Usage.execution_id.in_([x.id for x in execs] or [uuid.UUID(int=0)]),
                )
            )
            .order_by(Usage.id)
        )
    )
    calls = [_ai_out(u) for u in usage]
    (summary,) = await _run_summaries(db, [task])
    return RunDetailOut(
        run=summary,
        steps=[
            RunStepOut(
                id=s.id,
                ordinal=s.ordinal,
                name=s.name,
                agent_id=s.agent_id,
                action=s.action,
                plugin_id=s.plugin_id,
                plugin_version=s.plugin_version,
                status=s.status,
                attempt=s.attempt,
                max_attempts=s.max_attempts,
                error_code=s.error_code,
                output=s.output or {},
                started_at=s.started_at,
                finished_at=s.finished_at,
            )
            for s in steps
        ],
        events=[_event_out(e) for e in events],
        executions=[ExecutionSummaryOut(**_exec_summary(x)) for x in execs],
        ai_calls=calls,
        ai_totals=_ai_totals(calls),
    )


@router.get("/traces/{correlation_id}", response_model=TraceOut)
async def get_trace(correlation_id: uuid.UUID, current: Current, db: DbSession) -> TraceOut:
    """Everything recorded under one correlation id, in order, with parent links."""
    admin = _admin(current)
    tasks = list(
        await db.scalars(
            select(OrchTask)
            .where(OrchTask.correlation_id == correlation_id)
            .order_by(OrchTask.created_at)
        )
    )
    execs = list(
        await db.scalars(
            select(PluginExecution)
            .where(PluginExecution.correlation_id == correlation_id)
            .order_by(PluginExecution.started_at, PluginExecution.id)
        )
    )
    owns = any(t.owner_user_id == current.user.id for t in tasks) or any(
        x.user_id == current.user.id for x in execs
    )
    if not (tasks or execs) or not (admin or owns):
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND)
    if not admin:
        tasks = [t for t in tasks if t.owner_user_id == current.user.id]
        execs = [x for x in execs if x.user_id == current.user.id]
    task_ids = [t.id for t in tasks]
    events = list(
        await db.scalars(
            select(OrchEvent)
            .where(
                OrchEvent.task_id.in_(task_ids or [uuid.UUID(int=0)]),
                or_(OrchEvent.correlation_id == correlation_id, OrchEvent.correlation_id.is_(None)),
            )
            .order_by(OrchEvent.id)
        )
    )
    usage = list(
        await db.scalars(
            select(Usage).where(Usage.correlation_id == correlation_id).order_by(Usage.id)
        )
    )
    if not admin:
        mine = set(task_ids) | {x.id for x in execs}
        usage = [u for u in usage if u.run_id in mine or u.execution_id in mine]
    uuids = {e.event_uuid for e in events}
    roots = [e for e in events if e.parent_event_uuid is None]
    complete = len(roots) <= max(1, len(tasks)) and all(
        e.parent_event_uuid in uuids for e in events if e.parent_event_uuid is not None
    )
    calls = [_ai_out(u) for u in usage]
    return TraceOut(
        correlation_id=correlation_id,
        runs=await _run_summaries(db, tasks),
        events=[_event_out(e) for e in events],
        executions=[ExecutionSummaryOut(**_exec_summary(x)) for x in execs],
        ai_calls=calls,
        ai_totals=_ai_totals(calls),
        parent_links_complete=complete,
    )


# --- executions -------------------------------------------------------------------------------


@router.get("/executions", response_model=Page[ExecutionSummaryOut])
async def list_executions(
    current: Current,
    db: DbSession,
    plugin_id: Annotated[str | None, Query(max_length=100)] = None,
    exec_status: Annotated[str | None, Query(alias="status", max_length=16)] = None,
    run_id: uuid.UUID | None = None,
    python_only: bool | None = None,
    isolation: Annotated[str | None, Query(max_length=16)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[ExecutionSummaryOut]:
    conds: list[Any] = []
    if not _admin(current):
        conds.append(PluginExecution.user_id == current.user.id)
    if plugin_id:
        conds.append(PluginExecution.plugin_id == plugin_id)
    if exec_status:
        conds.append(PluginExecution.status == exec_status)
    if run_id is not None:
        conds.append(PluginExecution.run_id == run_id)
    if isolation is not None:  # Phase 3: inproc | runc_hardened | runsc
        conds.append(PluginExecution.isolation == isolation)
    if python_only is not None:
        # the live definition (ai.usage), the same one /analytics uses
        conds.append(~metrics.HAS_AI if python_only else metrics.HAS_AI)
    total = await db.scalar(select(func.count()).select_from(PluginExecution).where(*conds))
    rows = await db.scalars(
        select(PluginExecution)
        .where(*conds)
        .order_by(PluginExecution.started_at.desc(), PluginExecution.id)
        .limit(limit)
        .offset(offset)
    )
    return Page(
        items=[ExecutionSummaryOut(**_exec_summary(x)) for x in rows],
        total=total or 0,
        limit=limit,
        offset=offset,
    )


@router.get("/executions/{execution_id}", response_model=ExecutionDetailOut)
async def get_execution(
    execution_id: uuid.UUID, current: Current, db: DbSession
) -> ExecutionDetailOut:
    x = await db.get(PluginExecution, execution_id)
    if x is None or (not _admin(current) and x.user_id != current.user.id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND)
    ai_ids = list(
        await db.scalars(select(Usage.id).where(Usage.execution_id == x.id).order_by(Usage.id))
    )
    truncated = bool(x.output and x.output.get(TRUNCATED_MARK))
    return ExecutionDetailOut(
        **_exec_summary(x),
        idempotency_key=x.idempotency_key,
        input_digest=x.input_digest,
        input_refs=x.input_refs or {},
        input_preview=x.input_preview or {},
        config=x.config or {},
        output=x.output,
        output_digest=x.output_digest,
        output_bytes=x.output_bytes,
        output_truncated=truncated,
        artifact_refs=list(x.artifact_refs or []),
        side_effects=list(x.side_effects or []),
        error_message=x.error_message,
        retry_eligible=x.retry_eligible,
        resource=x.resource or {},
        ai_usage_ids=ai_ids,
        queued_at=x.queued_at,
        policy_digest=x.policy_digest,
        policy_violations=list(x.policy_violations or []),
        artifact_sha256=x.artifact_sha256,
    )


# --- AI calls ---------------------------------------------------------------------------------


@router.get("/ai-calls", response_model=Page[AiCallOut])
async def list_ai_calls(
    current: Current,
    db: DbSession,
    purpose: Annotated[str | None, Query(max_length=40)] = None,
    category: Annotated[str | None, Query(max_length=16)] = None,
    provider: Annotated[str | None, Query(max_length=16)] = None,
    run_id: uuid.UUID | None = None,
    execution_id: uuid.UUID | None = None,
    correlation_id: uuid.UUID | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[AiCallOut]:
    """AI calls with their attribution. Users see calls attributed to their own runs or
    executions; admins see every call (including chat and devops)."""
    scope = metrics.Scope(
        user_id=None if _admin(current) else current.user.id, since=since, until=until
    )
    conds: list[Any] = metrics.usage_conds(scope)
    for col, val in (
        (Usage.purpose, purpose),
        (Usage.category, category),
        (Usage.provider, provider),
        (Usage.run_id, run_id),
        (Usage.execution_id, execution_id),
        (Usage.correlation_id, correlation_id),
    ):
        if val is not None:
            conds.append(col == val)
    total = await db.scalar(select(func.count()).select_from(Usage).where(*conds))
    rows = await db.scalars(
        select(Usage)
        .where(*conds)
        .order_by(Usage.at.desc(), Usage.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return Page(items=[_ai_out(u) for u in rows], total=total or 0, limit=limit, offset=offset)


# --- analytics --------------------------------------------------------------------------------


@router.get("/analytics", response_model=AnalyticsOut)
async def analytics(
    current: Current,
    db: DbSession,
    since: datetime | None = None,
    until: datetime | None = None,
    workflow_id: Annotated[str | None, Query(max_length=100)] = None,
) -> AnalyticsOut:
    """Python-only vs AI-assisted executions, reuse, AI calls by purpose, cost (known +
    unknown count), failures and durations, all computed from durable rows."""
    admin = _admin(current)
    scope = metrics.Scope(
        user_id=None if admin else current.user.id,
        since=since,
        until=until,
        workflow_id=workflow_id,
    )
    s = await metrics.summary(db, scope)
    fails = await metrics.failures(db, scope)
    rt = await metrics.runtime_stats(db, scope)
    t = s.totals
    return AnalyticsOut(
        scope="all" if admin else "own",
        since=since,
        until=until,
        totals=TotalsOut(**t.__dict__),
        python_only_ratio=(t.python_only / t.ran) if t.ran else None,
        ai_dependency_ratio=s.ai_dependency_ratio,
        plugins=[PluginUsageOut(**u.__dict__) for u in s.plugins],
        ai_by_purpose=[AiBreakdownOut(**b.__dict__) for b in s.ai_by_purpose],
        ai_by_category=[AiBreakdownOut(**b.__dict__) for b in s.ai_by_category],
        ai_calls=s.ai_calls,
        ai_cost_known_usd=s.ai_cost_known_usd,
        ai_cost_unknown_calls=s.ai_cost_unknown_calls,
        ai_tokens=AiTokenTotalsOut(
            input_tokens=s.ai_input_tokens,
            output_tokens=s.ai_output_tokens,
            cache_read_tokens=s.ai_cache_read_tokens,
            cache_write_tokens=s.ai_cache_write_tokens,
            unknown_token_calls=s.ai_unknown_token_calls,
        ),
        estimated_avoided_ai_calls=EstimateOut(
            value=s.estimated_avoided_ai_calls,
            method=(
                "one avoided AI call per succeeded python-only execution of a plugin version "
                "that declares replaces_ai_purpose"
            ),
        ),
        failures=[FailureCountOut(error_class=c, error_code=k, count=n) for c, k, n in fails],
        duration_p50_ms=s.duration_p50_ms,
        duration_p95_ms=s.duration_p95_ms,
        runtime=RuntimeStatsOut(**rt.__dict__),
    )


# --- Phase 5: operations, attention, failures, recommendations, AI switch ---------------------
# docs/platform/PHASE_5_OBSERVATORY.md. Controls (pause / resume / cancel / retry) stay in
# /api/v1/runtime and decisions in /api/v1/approvals: the Observatory links to them and never
# re-implements them.


def _scope(
    current: Current, since: datetime | None, until: datetime | None, workflow_id: str | None
) -> metrics.Scope:
    return metrics.Scope(
        user_id=None if _admin(current) else current.user.id,
        since=since,
        until=until,
        workflow_id=workflow_id,
    )


@router.get("/runs/{run_id}/operations", response_model=RunOperationsOut)
async def run_operations(run_id: uuid.UUID, current: Current, db: DbSession) -> RunOperationsOut:
    """Every step of a run classified as Python or AI, with why, and its AI calls (actual
    model, tokens and cost; unknown stays None)."""
    task = await _own_run(db, current, run_id)
    ops = await insights.operations(db, task)
    (summary,) = await _run_summaries(db, [task])
    counts = {"python": 0, "ai": 0, "not_run": 0, "unknown": 0}
    out = []
    for op in ops:
        counts[op.kind] += 1
        calls = [_ai_out(u) for u in op.ai_calls]
        s = op.step
        out.append(
            OperationOut(
                step=RunStepOut(
                    id=s.id,
                    ordinal=s.ordinal,
                    name=s.name,
                    agent_id=s.agent_id,
                    action=s.action,
                    plugin_id=s.plugin_id,
                    plugin_version=s.plugin_version,
                    status=s.status,
                    attempt=s.attempt,
                    max_attempts=s.max_attempts,
                    error_code=s.error_code,
                    output=s.output or {},
                    started_at=s.started_at,
                    finished_at=s.finished_at,
                ),
                kind=op.kind,
                explanation=op.explanation,
                plugin_ai_usage=op.plugin_ai_usage,
                replaces_ai_purpose=op.replaces_ai_purpose,
                executions=[ExecutionSummaryOut(**_exec_summary(x)) for x in op.executions],
                ai_calls=calls,
                ai_totals=_ai_totals(calls),
            )
        )
    return RunOperationsOut(
        run=summary,
        python_only=bool(task.python_only),
        ai_switched_off=(
            await insights.run_ai_switched_off(db, task) if task.python_only else False
        ),
        paused=bool(task.paused),
        counts=OperationCountsOut(**counts),
        operations=out,
    )


@router.get("/attention", response_model=list[AttentionOut])
async def attention(current: Current, db: DbSession) -> list[AttentionOut]:
    """Runs that wait for a person (an approval, a pause) or failed in the last 24 hours."""
    items = await insights.attention(
        db, user_id=None if _admin(current) else current.user.id, now=datetime.now(UTC)
    )
    summaries = {s.id: s for s in await _run_summaries(db, [a.task for a in items])}
    return [
        AttentionOut(
            run=summaries[a.task.id], reason=a.reason, approval_request_id=a.approval_request_id
        )
        for a in items
    ]


@router.get("/failures", response_model=list[FailureGroupOut])
async def failures(
    current: Current,
    db: DbSession,
    since: datetime | None = None,
    until: datetime | None = None,
    workflow_id: Annotated[str | None, Query(max_length=100)] = None,
) -> list[FailureGroupOut]:
    """Failures grouped by workflow, plugin and error, with sample runs to open."""
    groups = await insights.failure_groups(db, _scope(current, since, until, workflow_id))
    return [FailureGroupOut(**g.__dict__) for g in groups]


@router.get("/recommendations", response_model=list[AiRecommendationOut])
async def recommendations(
    current: Current,
    db: DbSession,
    since: datetime | None = None,
    until: datetime | None = None,
    workflow_id: Annotated[str | None, Query(max_length=100)] = None,
) -> list[AiRecommendationOut]:
    """Rule-based ways to depend less on AI, each with the counts it is based on."""
    recs = await insights.recommendations(db, _scope(current, since, until, workflow_id))
    return [AiRecommendationOut(**r.__dict__) for r in recs]


async def _policy_out(db: DbSession, workflow_id: str) -> AiPolicyOut:
    if await db.get(OrchWorkflow, workflow_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND)
    row = await db.get(OrchWorkflowAiPolicy, workflow_id)
    plan = await db.scalar(
        select(OrchWorkflowVersion.plan)
        .where(OrchWorkflowVersion.workflow_id == workflow_id)
        .order_by(OrchWorkflowVersion.version.desc())
        .limit(1)
    )
    latest = None if plan is None else bool(plan.get("python_only"))
    enabled = row is None or row.ai_enabled
    effective = (
        "python_only" if (not enabled or latest) else "unknown" if latest is None else "ai_allowed"
    )
    return AiPolicyOut(
        workflow_id=workflow_id,
        ai_enabled=enabled,
        latest_version_python_only=latest,
        effective_new_runs=effective,
        reason=row.reason if row is not None else "",
        changed_by=row.changed_by if row is not None else None,
        changed_at=row.changed_at if row is not None else None,
    )


@router.get("/workflows/{workflow_id}/ai-policy", response_model=AiPolicyOut)
async def get_ai_policy(
    workflow_id: Annotated[str, Path(max_length=100)], current: Current, db: DbSession
) -> AiPolicyOut:
    """The workflow's AI switch and what it means for new runs."""
    return await _policy_out(db, workflow_id)


@router.put(
    "/workflows/{workflow_id}/ai-policy",
    response_model=AiPolicyOut,
    openapi_extra=ui_meta(label="Switch workflow AI", kind="action", danger="confirm"),
)
async def set_ai_policy(
    workflow_id: Annotated[str, Path(max_length=100)],
    body: AiPolicyIn,
    request: Request,
    current: CsrfProtected,
    db: DbSession,
) -> AiPolicyOut:
    """Admin only. Off: new graph runs of the workflow are Python-only (AI plugins refused,
    model calls blocked). On: back to the version's own setting; a Python-only version stays
    Python-only. Runs already created keep their setting (pause or cancel them in Runtime)."""
    if not _admin(current):
        raise HTTPException(status.HTTP_403_FORBIDDEN, {"code": "admin_required"})
    before = await _policy_out(db, workflow_id)
    stmt = pg_insert(OrchWorkflowAiPolicy).values(
        workflow_id=workflow_id,
        ai_enabled=body.ai_enabled,
        reason=body.reason,
        changed_by=current.user.id,
        changed_at=func.now(),
    )
    await db.execute(
        stmt.on_conflict_do_update(
            index_elements=[OrchWorkflowAiPolicy.workflow_id],
            set_={
                "ai_enabled": stmt.excluded.ai_enabled,
                "reason": stmt.excluded.reason,
                "changed_by": stmt.excluded.changed_by,
                "changed_at": stmt.excluded.changed_at,
            },
        )
    )
    audit.record(
        db,
        "workflow_ai_policy_set",
        ClientInfo.from_request(request),
        actor_user_id=current.user.id,
        details={
            "workflow_id": workflow_id,
            "ai_enabled": body.ai_enabled,
            "was_enabled": before.ai_enabled,
            "reason": body.reason,
        },
    )
    await db.commit()
    return await _policy_out(db, workflow_id)
