"""Agent Observatory insights (Phase 5, Workstream D; docs/platform/PHASE_5_OBSERVATORY.md).

Everything here is computed from durable rows that other systems already write:
orch.tasks / task_steps (runtime), plugins.executions and plugin_versions (registry),
ai.usage (the gateway's accounting), audit.approval_requests (the approval engine) and
orch.workflow_ai_policies (the per-workflow AI switch). Nothing is estimated silently: a
value that was not measured is reported as unknown (None), never as 0, and every
recommendation carries the counts it was derived from.

- `classify_step`      Python vs AI for one step, with a plain explanation of why
- `operations`         every step of a run, classified, with its AI calls
- `attention`          runs that wait for a person (approval, paused) or failed recently
- `failure_groups`     failures grouped by workflow and error code, with sample runs
- `recommendations`    rule-based AI dependency reduction suggestions with their evidence
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ai import Usage
from app.models.orch import OrchEvent, OrchStep, OrchTask, OrchWorkflowAiPolicy
from app.models.plugins import PluginExecution, PluginVersion
from app.plugins import metrics

OpKind = Literal["python", "ai", "not_run", "unknown"]

NECESSITY_TEXT = {
    "required": "the plugin declares that this step needs a model",
    "optional": "the plugin declares AI as optional here; a Python path may cover it",
    "replaceable": "a deterministic Python implementation is declared plausible",
    "user_requested": "the user asked for AI on this request",
    "unspecified": "no necessity was declared for the call",
}
SAMPLE_RUNS = 5


@dataclass(frozen=True)
class StepClass:
    kind: OpKind
    explanation: str


def classify_step(
    *,
    executions: list[PluginExecution],
    ai_calls: list[Usage],
    run_python_only: bool,
    ai_switched_off: bool,
    plugin_ai_usage: str | None,
) -> StepClass:
    """Python vs AI for one step. `ai` when any ai.usage row belongs to the step or one of its
    executions (the same definition as the analytics); `python` when it ran and none does;
    `not_run` before any execution; `unknown` when the plugin's AI use is not known."""
    if ai_calls:
        purposes = sorted({c.purpose for c in ai_calls})
        necessities = sorted({c.necessity for c in ai_calls})
        why = "; ".join(NECESSITY_TEXT.get(n, n) for n in necessities)
        return StepClass(
            "ai",
            f"Used AI: {len(ai_calls)} call(s) for {', '.join(purposes)}. Why: {why}.",
        )
    if not executions:
        if run_python_only:
            return StepClass("not_run", "Not run yet. The run is Python-only: no model call.")
        return StepClass("not_run", "Not run yet.")
    if run_python_only:
        reason = (
            "AI is switched off for this workflow"
            if ai_switched_off
            else "the workflow version is Python-only"
        )
        return StepClass("python", f"Python only: {reason}, so model calls are blocked.")
    if plugin_ai_usage is None:
        return StepClass("unknown", "Ran, but the plugin's AI use is not recorded.")
    if plugin_ai_usage == "none":
        return StepClass("python", "Python: the plugin never calls a model.")
    return StepClass(
        "python",
        f"Python: the plugin may use AI ({plugin_ai_usage}) but made no model call here.",
    )


# --- one run ----------------------------------------------------------------------------------


@dataclass
class Operation:
    step: OrchStep
    executions: list[PluginExecution]
    ai_calls: list[Usage]
    kind: OpKind
    explanation: str
    plugin_ai_usage: str | None
    replaces_ai_purpose: str | None


async def run_ai_switched_off(db: AsyncSession, task: OrchTask) -> bool:
    """The run was created while the workflow's AI switch was off (its `created` event)."""

    detail = await db.scalar(
        select(OrchEvent.detail)
        .where(OrchEvent.task_id == task.id, OrchEvent.event == "created")
        .order_by(OrchEvent.id)
        .limit(1)
    )
    return bool((detail or {}).get("ai_switched_off"))


async def operations(db: AsyncSession, task: OrchTask) -> list[Operation]:
    steps = list(
        await db.scalars(
            select(OrchStep).where(OrchStep.task_id == task.id).order_by(OrchStep.ordinal)
        )
    )
    execs = list(
        await db.scalars(
            select(PluginExecution)
            .where(PluginExecution.run_id == task.id)
            .order_by(PluginExecution.started_at, PluginExecution.id)
        )
    )
    exec_ids = [x.id for x in execs] or [uuid.UUID(int=0)]
    usage = list(
        await db.scalars(
            select(Usage)
            .where(or_(Usage.run_id == task.id, Usage.execution_id.in_(exec_ids)))
            .order_by(Usage.id)
        )
    )
    refs = {(s.plugin_id, s.plugin_version) for s in steps if s.plugin_id and s.plugin_version}
    versions: dict[tuple[str, str], PluginVersion] = {}
    if refs:
        for pv in await db.scalars(
            select(PluginVersion).where(
                or_(
                    *(
                        and_(PluginVersion.plugin_id == p, PluginVersion.version == ver)
                        for p, ver in refs
                    )
                )
            )
        ):
            versions[(pv.plugin_id, pv.version)] = pv
    switched_off = await run_ai_switched_off(db, task) if task.python_only else False

    by_step: dict[uuid.UUID, list[PluginExecution]] = defaultdict(list)
    for x in execs:
        if x.step_id is not None:
            by_step[x.step_id].append(x)
    exec_step = {x.id: x.step_id for x in execs}
    calls_by_step: dict[uuid.UUID, list[Usage]] = defaultdict(list)
    for u in usage:
        sid = u.step_id or (exec_step.get(u.execution_id) if u.execution_id else None)
        if sid is not None:
            calls_by_step[sid].append(u)

    out = []
    for s in steps:
        v = versions.get((s.plugin_id or "", s.plugin_version or ""))
        c = classify_step(
            executions=by_step.get(s.id, []),
            ai_calls=calls_by_step.get(s.id, []),
            run_python_only=bool(task.python_only),
            ai_switched_off=switched_off,
            plugin_ai_usage=v.ai_usage if v is not None else None,
        )
        out.append(
            Operation(
                step=s,
                executions=by_step.get(s.id, []),
                ai_calls=calls_by_step.get(s.id, []),
                kind=c.kind,
                explanation=c.explanation,
                plugin_ai_usage=v.ai_usage if v is not None else None,
                replaces_ai_purpose=v.replaces_ai_purpose if v is not None else None,
            )
        )
    return out


# --- runs that need a person ------------------------------------------------------------------


@dataclass(frozen=True)
class Attention:
    task: OrchTask
    reason: Literal["awaiting_approval", "paused", "failed"]
    approval_request_id: uuid.UUID | None


async def attention(
    db: AsyncSession, *, user_id: uuid.UUID | None, now: datetime, failed_hours: int = 24
) -> list[Attention]:
    """Runs waiting for an approval, paused runs, and runs that failed in the last
    `failed_hours`, newest first. `user_id=None` = every owner (admin)."""
    own = [OrchTask.owner_user_id == user_id] if user_id is not None else []
    rows = list(
        await db.scalars(
            select(OrchTask)
            .where(
                *own,
                or_(
                    OrchTask.status == "awaiting_approval",
                    and_(OrchTask.paused.is_(True), OrchTask.status.in_(("queued", "running"))),
                    and_(
                        OrchTask.status == "failed",
                        OrchTask.updated_at >= now - timedelta(hours=failed_hours),
                    ),
                ),
            )
            .order_by(OrchTask.updated_at.desc())
            .limit(200)
        )
    )
    waiting = [t.id for t in rows if t.status == "awaiting_approval"]
    approvals: dict[uuid.UUID, uuid.UUID] = {}
    if waiting:
        for tid, aid in await db.execute(
            select(OrchStep.task_id, OrchStep.approval_request_id).where(
                OrchStep.task_id.in_(waiting),
                OrchStep.status == "awaiting_approval",
                OrchStep.approval_request_id.is_not(None),
            )
        ):
            approvals.setdefault(tid, aid)
    out = []
    for t in rows:
        if t.status == "awaiting_approval":
            out.append(Attention(t, "awaiting_approval", approvals.get(t.id)))
        elif t.status == "failed":
            out.append(Attention(t, "failed", None))
        else:
            out.append(Attention(t, "paused", None))
    return out


# --- failures ---------------------------------------------------------------------------------


@dataclass
class FailureGroup:
    workflow_id: str | None
    plugin_id: str
    error_class: str | None
    error_code: str | None
    count: int
    last_at: datetime | None
    sample_run_ids: list[uuid.UUID] = field(default_factory=list)


async def failure_groups(db: AsyncSession, s: metrics.Scope) -> list[FailureGroup]:
    """Failed, timed-out and refused executions grouped by workflow, plugin and error, with up
    to SAMPLE_RUNS of the newest runs of each group."""
    bad = PluginExecution.status.in_(("failed", "timed_out", "refused"))
    conds = [bad, *metrics._exec_conds(s)]  # the same scope rules
    key = (
        PluginExecution.workflow_id,
        PluginExecution.plugin_id,
        PluginExecution.error_class,
        PluginExecution.error_code,
    )
    groups = [
        FailureGroup(w, p, ec, code, int(n), last)
        for w, p, ec, code, n, last in await db.execute(
            select(*key, func.count(), func.max(PluginExecution.started_at))
            .where(*conds)
            .group_by(*key)
            .order_by(func.count().desc())
            .limit(100)
        )
    ]
    for g in groups:
        g.sample_run_ids = [
            rid
            for (rid,) in await db.execute(
                select(PluginExecution.run_id)
                .where(
                    *conds,
                    PluginExecution.run_id.is_not(None),
                    PluginExecution.workflow_id.is_not_distinct_from(g.workflow_id),
                    PluginExecution.plugin_id == g.plugin_id,
                    PluginExecution.error_class.is_not_distinct_from(g.error_class),
                    PluginExecution.error_code.is_not_distinct_from(g.error_code),
                )
                .group_by(PluginExecution.run_id)
                .order_by(func.max(PluginExecution.started_at).desc())
                .limit(SAMPLE_RUNS)
            )
        ]
    return groups


# --- AI dependency reduction ------------------------------------------------------------------


@dataclass
class Recommendation:
    rule: Literal["plugin_replaces_purpose", "replaceable_calls", "unused_ai_allowance"]
    workflow_id: str | None
    purpose: str | None
    title: str
    detail: str
    ai_calls: int
    cost_known_usd: Decimal
    cost_unknown_calls: int
    plugin: str | None = None
    runs: int | None = None


async def _calls_by(
    db: AsyncSession, s: metrics.Scope, *extra: Any
) -> list[tuple[str | None, str, int, Decimal, int]]:
    known = and_(Usage.cost_known.is_(True), Usage.outcome != "reserved")
    rows = await db.execute(
        select(
            Usage.workflow_id,
            Usage.purpose,
            func.count(),
            func.coalesce(func.sum(Usage.cost_usd).filter(known), 0),
            func.count().filter(~known),
        )
        .where(*metrics.usage_conds(s), *extra)
        .group_by(Usage.workflow_id, Usage.purpose)
        .order_by(func.count().desc())
    )
    return [(w, p, int(n), Decimal(c), int(u)) for w, p, n, c, u in rows]


async def recommendations(db: AsyncSession, s: metrics.Scope) -> list[Recommendation]:
    """Deterministic rules over recorded usage; each states the counts it is based on.

    1. plugin_replaces_purpose: AI calls for a purpose that an approved or active plugin
       version declares it replaces (`replaces_ai_purpose`).
    2. replaceable_calls: AI calls whose declared necessity is `replaceable` or `optional`.
    3. unused_ai_allowance: workflows whose graph runs in the window made no AI call although
       the runs were allowed to (not Python-only): candidates for a Python-only version or for
       the AI switch."""
    out: list[Recommendation] = []
    replacing: dict[str, str] = {}
    for pid, ver, purpose in await db.execute(
        select(PluginVersion.plugin_id, PluginVersion.version, PluginVersion.replaces_ai_purpose)
        .where(
            PluginVersion.replaces_ai_purpose.is_not(None),
            PluginVersion.lifecycle.in_(("approved", "active")),
        )
        .order_by(PluginVersion.plugin_id, PluginVersion.version)
    ):
        replacing.setdefault(str(purpose), f"{pid}@{ver}")
    if replacing:
        for w, p, n, cost, unknown in await _calls_by(db, s, Usage.purpose.in_(list(replacing))):
            out.append(
                Recommendation(
                    "plugin_replaces_purpose", w, p,
                    f"Use {replacing[p]} instead of AI for {p}",
                    f"{n} AI call(s) for {p} in this window; {replacing[p]} declares that it "
                    "replaces this purpose deterministically.",
                    n, cost, unknown, plugin=replacing[p],
                )
            )  # fmt: skip
    for w, p, n, cost, unknown in await _calls_by(
        db, s, Usage.necessity.in_(("replaceable", "optional"))
    ):
        out.append(
            Recommendation(
                "replaceable_calls", w, p,
                f"Candidate for a Python plugin: {p}",
                f"{n} AI call(s) for {p} were declared replaceable or optional by their caller.",
                n, cost, unknown,
            )
        )  # fmt: skip

    run_conds: list[Any] = [
        OrchTask.engine == "graph",
        OrchTask.python_only.is_(False),
        OrchTask.status == "succeeded",
        OrchTask.workflow_id.is_not(None),
    ]
    if s.user_id is not None:
        run_conds.append(OrchTask.owner_user_id == s.user_id)
    if s.since is not None:
        run_conds.append(OrchTask.created_at >= s.since)
    if s.until is not None:
        run_conds.append(OrchTask.created_at < s.until)
    if s.workflow_id is not None:
        run_conds.append(OrchTask.workflow_id == s.workflow_id)
    has_ai = (
        select(Usage.id)
        .where(
            or_(
                Usage.run_id == OrchTask.id,
                Usage.execution_id.in_(
                    select(PluginExecution.id).where(PluginExecution.run_id == OrchTask.id)
                ),
            )
        )
        .exists()
    )
    off = select(OrchWorkflowAiPolicy.workflow_id).where(OrchWorkflowAiPolicy.ai_enabled.is_(False))
    for w, runs, with_ai in await db.execute(
        select(OrchTask.workflow_id, func.count(), func.count().filter(has_ai))
        .where(*run_conds, OrchTask.workflow_id.not_in(off))
        .group_by(OrchTask.workflow_id)
    ):
        if runs and not with_ai:
            out.append(
                Recommendation(
                    "unused_ai_allowance", w, None,
                    f"{w} never used AI: consider making it Python-only",
                    f"{runs} succeeded run(s) in this window were allowed to call a model and "
                    "made no AI call. Switching AI off for the workflow changes nothing they "
                    "did and blocks unexpected model calls.",
                    0, Decimal(0), 0, runs=int(runs),
                )
            )  # fmt: skip
    return out
