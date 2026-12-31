"""Graph execution on the existing orch tables (PHASE_3_CONTRACTS.md section 6.2).

A graph run is an ordinary `orch.tasks` row with `engine='graph'`. Its static steps are all
created up front (`orch.task_steps` with `step_key`, `depends_on`, `trigger_rule`,
`condition`, `on_failure`, retry policy); `foreach` steps expand into child steps
(`parent_step_id`, `iteration_index`) at run time, bounded by `max_items`. The Phase 1/2
sequential engine (task_store.claim_due / recover_expired) never touches graph tasks, and
nothing here touches sequential ones.

Concurrency model:

* Advancing a run (readiness, skips, foreach expansion, claims, roll-up) happens under the
  task row lock (`FOR UPDATE SKIP LOCKED` on the task: one worker advances one run at a
  time; other workers skip it), and the claimed step rows are locked `FOR UPDATE SKIP LOCKED`.
* Each claim is a **step lease** with a **fence**: `fence` increments, `lease_owner` and
  `locked_until = now + ORCH_STEP_LEASE_SECONDS` are set. The worker renews the lease with a
  fenced UPDATE (`renew_lease`). A result is accepted only while `(lease_owner, fence)` still
  match and the step is still `running`; otherwise it is discarded with the event
  `late_result_discarded` and nothing changes.
* `recover_expired_steps` takes back only expired step leases. A plugin step whose execution
  for that fenced attempt finished keeps that result; a still-running execution is abandoned
  (timed_out/worker_lost) and the retry rules decide (non-idempotent -> `uncertain`).

Every public function takes an open AsyncSession and leaves committing to the caller (one
transition = one transaction), like task_store. Events go through task_store's single
writer (`record_event`), so parent links and correlation ids follow the Phase 2 rules.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import and_, func, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.auth import User
from app.models.orch import OrchStep, OrchTask, OrchWorkflowAiPolicy
from app.models.plugins import PluginExecution, PluginVersion
from app.orchestrator import side_effects as ledger
from app.orchestrator import tasks as rules
from app.orchestrator.task_store import (
    MAX_OUTPUT_BYTES,
    PLUGIN_ACTION_PREFIX,
    PLUGIN_AGENT_ID,
    TaskError,
    record_event,
)
from app.workflows import conditions
from app.workflows.definition import GRAPH_REF_RE

ENGINE = "graph"
# When nothing is claimable, a run sleeps until an event wakes it (a step finishing, a
# retry falling due, recovery, resume, reconcile). Leases are recovered independently.
IDLE_WAKE = timedelta(hours=1)
CAPACITY_WAKE = timedelta(seconds=2)
MAX_CHECKPOINT_BYTES = 65_536
SKIP_UPSTREAM_FAILED = "upstream_failed"
SKIP_UPSTREAM_SKIPPED = "upstream_skipped"
# A dependency's plugin version was revoked before that step finished (registry
# RevocationStatus.dependents_refused): its dependents never run, whatever the trigger rule.
SKIP_UPSTREAM_REVOKED = "upstream_revoked"
MAX_STEP_KEY_CHARS = 64  # orch.task_steps.step_key is String(64)
# A run whose advancement raised is retried after this, so it cannot stall the claim pass.
ADVANCE_FAILED_BACKOFF = timedelta(seconds=60)
CANCELLED_BY_USER = "cancelled_by_user"
BUDGET_EXHAUSTED = "budget_exhausted"
STEP_FAILED = "step_failed"
FAILED_STATES = frozenset({"failed", "cancelled"})
OK_STATES = frozenset({"succeeded", "skipped"})


def _now() -> datetime:
    return datetime.now(UTC)


def exec_idempotency_key(step_id: uuid.UUID, fence: int) -> str:
    """One execution per fenced claim: a retry (new fence) is a new execution; recovery finds
    exactly the execution of the attempt whose lease expired."""
    return f"graph-{step_id}-f{fence}"


# --- data passed to the runner ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class GraphClaim:
    task_id: uuid.UUID
    owner_user_id: uuid.UUID
    step_id: uuid.UUID
    step_key: str
    ordinal: int
    worker_id: str
    fence: int
    attempt: int
    max_attempts: int
    action: str
    agent_id: str
    input: dict[str, Any]
    idempotent: bool
    side_effect: str
    timeout_seconds: int
    retry_backoff_seconds: int
    correlation_id: uuid.UUID | None
    workflow_id: str | None
    workflow_version: int | None
    plugin_id: str | None
    plugin_version: str | None
    python_only: bool
    checkpoint: dict[str, Any] | None
    checkpoint_seq: int
    ready_at: datetime | None
    parent_step_id: uuid.UUID | None = None
    iteration_index: int | None = None


@dataclass(frozen=True, slots=True)
class GraphOutcome:
    ok: bool
    output: dict[str, Any] | None = None
    error_code: str | None = None
    timed_out: bool = False
    execution_id: uuid.UUID | None = None
    execution_status: str | None = None
    duration_ms: int | None = None
    cancelled: bool = False  # the run was cancelled / the lease lost while it ran
    uncertain: bool = False  # the outcome of a side effect is unknown
    policy_violation: str | None = None  # e.g. python_only_model_call (final, no retry)
    cpu_ms: int | None = None
    ai_calls: int = 0
    reused_side_effect: bool = False


# --- creation ---------------------------------------------------------------------------------


def _json_type(v: Any) -> str:
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, int):
        return "integer"
    if isinstance(v, float):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "array"
    if isinstance(v, dict):
        return "object"
    return "null"


def resolve_run_inputs(declared: dict[str, Any], given: dict[str, Any] | None) -> dict[str, Any]:
    """Declared run inputs (`{name: {type, default}}`) + the values given -> the run's
    inputs. Unknown names, missing values without default and type mismatches are 422."""
    given = dict(given or {})
    unknown = sorted(set(given) - set(declared))
    if unknown:
        raise TaskError(422, "unknown_input", ", ".join(unknown)[:200])
    out: dict[str, Any] = {}
    for name, spec in sorted(declared.items()):
        if name in given:
            value = given[name]
        elif spec.get("default") is not None:
            value = spec["default"]
        else:
            raise TaskError(422, "missing_input", f"run input {name} is required")
        want = spec.get("type")
        got = _json_type(value)
        if not (want == got or (want == "number" and got == "integer")):
            raise TaskError(422, "invalid_inputs", f"run input {name} must be {want}")
        out[name] = value
    return out


def _bind_inputs(node: Any, run_inputs: dict[str, Any]) -> Any:
    """Replace condition `{"input": name}` nodes by their literal value (inputs are fixed for
    the run, so the stored condition is self-contained and replayable)."""
    if isinstance(node, dict):
        if set(node) == {"input"}:
            return run_inputs.get(node["input"])
        return {k: _bind_inputs(v, run_inputs) for k, v in node.items()}
    if isinstance(node, list):
        return [_bind_inputs(v, run_inputs) for v in node]
    return node


def _step_body(step: dict[str, Any], run_inputs: dict[str, Any]) -> dict[str, Any]:
    inputs: dict[str, Any] = {}
    refs: dict[str, str] = dict(step.get("input_refs") or {})
    for name, value in (step.get("inputs") or {}).items():
        if isinstance(value, dict) and len(value) == 1:
            ((marker, arg),) = value.items()
            if marker == "$input":
                inputs[name] = run_inputs.get(arg)
                continue
            if marker == "$ref":
                refs[name] = arg
                continue
            # $first / $item stay as markers: resolved when the step (or child) runs.
        inputs[name] = value
    return {"inputs": inputs, "input_refs": refs, "config": dict(step.get("config") or {})}


def _digest(body: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


async def create_graph_task(
    db: AsyncSession,
    *,
    owner_user_id: uuid.UUID,
    actor: str,
    definition: dict[str, Any],
    plan: dict[str, Any],
    plan_sha256: str,
    workflow_id: str,
    workflow_version: int,
    run_inputs: dict[str, Any] | None,
    idempotency_key: str,
    settings: Settings,
    now: datetime | None = None,
    correlation_id: uuid.UUID | None = None,
) -> tuple[OrchTask, bool]:
    """Create the graph run of a compiled v2 workflow version. Returns (task, created); the
    same key + same body returns the existing run, a different body is 409."""
    now = now or _now()
    values = resolve_run_inputs(definition.get("inputs") or {}, run_inputs)
    digest = _digest(
        {"workflow": f"{workflow_id}@{workflow_version}", "plan": plan_sha256, "inputs": values}
    )
    existing = await db.scalar(
        select(OrchTask).where(
            OrchTask.owner_user_id == owner_user_id, OrchTask.idempotency_key == idempotency_key
        )
    )
    if existing is not None:
        if existing.request_digest == digest:
            return existing, False
        raise TaskError(
            409, "idempotency_conflict", "this Idempotency-Key was used for another task"
        )
    by_key = {s["key"]: s for s in definition["steps"]}
    # The owner's per-workflow AI switch (Phase 5, migration 0057) only tightens: AI off makes
    # this run Python-only, so the step policy refuses AI plugins and python_only_scope blocks
    # every model call. It never turns a Python-only version into an AI one.
    policy = await db.get(OrchWorkflowAiPolicy, workflow_id)
    ai_switched_off = policy is not None and not policy.ai_enabled
    max_parallel = min(
        int(plan.get("max_parallel") or settings.ORCH_GRAPH_MAX_PARALLEL),
        settings.ORCH_GRAPH_MAX_PARALLEL,
    )
    task = OrchTask(
        owner_user_id=owner_user_id,
        created_by=owner_user_id,
        title=str(definition.get("title") or workflow_id)[:200],
        status="queued",
        trigger="now",
        run_at=None,
        next_run_at=now,
        paused=False,
        cancel_requested=False,
        idempotency_key=idempotency_key,
        request_digest=digest,
        created_at=now,
        updated_at=now,
        workflow_id=workflow_id,
        workflow_version=workflow_version,
        correlation_id=correlation_id or uuid.uuid4(),
        engine=ENGINE,
        max_parallel=max_parallel,
        budget=dict(plan.get("budget") or {}),
        budget_used={"steps": 0, "cpu_ms": 0, "ai_calls": 0},
        python_only=bool(plan.get("python_only")) or ai_switched_off,
        plan_sha256=plan_sha256,
    )
    db.add(task)
    await db.flush()
    for ordinal, ps in enumerate(plan["steps"], start=1):
        st = by_key[ps["key"]]
        retry = ps["retry"]
        pid, _, ver = ps["plugin"].partition("@")
        db.add(
            OrchStep(
                task_id=task.id,
                ordinal=ordinal,
                name=str(st.get("name") or ps["key"])[:100],
                agent_id=PLUGIN_AGENT_ID,
                action=f"{PLUGIN_ACTION_PREFIX}{ps['plugin']}",
                input=_step_body(st, values),
                idempotent=bool(ps["idempotent"]),
                approval_required=False,
                approved=False,
                status="pending",
                attempt=0,
                max_attempts=int(retry["max_attempts"]),
                timeout_seconds=int(ps["timeout_seconds"]),
                retry_backoff_seconds=int(retry["backoff_seconds"]),
                max_backoff_seconds=retry.get("max_backoff_seconds"),
                plugin_id=pid,
                plugin_version=ver,
                step_key=ps["key"],
                depends_on=list(ps["depends_on"]),
                trigger_rule=ps["trigger_rule"],
                condition=_bind_inputs(st.get("when"), values),
                on_failure=ps["on_failure"],
                foreach=ps["foreach"],
            )
        )
    await db.flush()
    await record_event(
        db,
        task.id,
        actor,
        "created",
        detail={
            "engine": ENGINE,
            "steps": len(plan["steps"]),
            "workflow": f"{workflow_id}@{workflow_version}",
            "plan_sha256": plan_sha256,
            "python_only": task.python_only,
            "ai_switched_off": ai_switched_off,
            "max_parallel": max_parallel,
        },
        status="queued",
    )
    return task, True


# --- helpers ----------------------------------------------------------------------------------


async def _lock_task(
    db: AsyncSession, task_id: uuid.UUID, *, skip_locked: bool = False
) -> OrchTask | None:
    stmt = select(OrchTask).where(OrchTask.id == task_id, OrchTask.engine == ENGINE)
    stmt = stmt.with_for_update(skip_locked=skip_locked).execution_options(populate_existing=True)
    task: OrchTask | None = await db.scalar(stmt)
    return task


async def _steps(db: AsyncSession, task_id: uuid.UUID) -> list[OrchStep]:
    rows = await db.scalars(
        select(OrchStep)
        .where(OrchStep.task_id == task_id)
        .order_by(OrchStep.ordinal)
        .execution_options(populate_existing=True)
    )
    return list(rows)


def _actor(worker_id: str) -> str:
    return f"worker:{worker_id}"[:64]


def _is_container(step: OrchStep) -> bool:
    """A foreach step: it never executes itself; its children do."""
    return step.foreach is not None and step.parent_step_id is None


def _plugin_fields(step: OrchStep) -> dict[str, Any]:
    return {"plugin_id": step.plugin_id, "plugin_version": step.plugin_version}


def _bounded(output: dict[str, Any] | None) -> dict[str, Any]:
    if not output:
        return {}
    text = json.dumps(output, default=str)
    if len(text.encode()) > MAX_OUTPUT_BYTES:
        return {"truncated": True}
    loaded: dict[str, Any] = json.loads(text)
    return loaded


def _settled(step: OrchStep, *, cancelling: bool) -> bool:
    if step.status in rules.TERMINAL_STEP:
        return True
    return cancelling and step.status == "uncertain"


async def _execution_output(db: AsyncSession, step: OrchStep) -> Any:
    exec_id = (step.output or {}).get("execution_id")
    if step.status != "succeeded" or not exec_id:
        return conditions.MISSING
    out = await db.scalar(
        select(PluginExecution.output).where(PluginExecution.id == uuid.UUID(str(exec_id)))
    )
    if out is None or (isinstance(out, dict) and out.get("_truncated")):
        return conditions.MISSING
    return out


async def step_value(db: AsyncSession, steps: list[OrchStep], key: str, path: str | None) -> Any:
    """The value of `step:<key>[.path]` (plugins.executions output; for a foreach step, the
    list of its children's values). MISSING when it does not resolve."""
    top = {s.step_key: s for s in steps if s.parent_step_id is None}
    step = top.get(key)
    if step is None:
        return conditions.MISSING
    if _is_container(step):
        if step.status != "succeeded":
            return conditions.MISSING
        children = sorted(
            (c for c in steps if c.parent_step_id == step.id), key=lambda c: c.iteration_index or 0
        )
        values = []
        for c in children:
            v = conditions.follow_path(await _execution_output(db, c), path)
            values.append(None if v is conditions.MISSING else v)
        return values
    out = await _execution_output(db, step)
    if out is conditions.MISSING:
        return out
    return conditions.follow_path(out, path)


def _effective_parallel(task: OrchTask, settings: Settings) -> int:
    return max(
        1,
        min(
            task.max_parallel or settings.ORCH_GRAPH_MAX_PARALLEL, settings.ORCH_GRAPH_MAX_PARALLEL
        ),
    )


def _budget_problem(task: OrchTask, now: datetime, *, claiming: int = 0) -> str | None:
    b, used = task.budget or {}, task.budget_used or {}
    if b.get("max_steps") is not None and int(used.get("steps", 0)) + claiming > int(
        b["max_steps"]
    ):
        return "max_steps"
    if (
        b.get("max_cpu_seconds") is not None
        and int(used.get("cpu_ms", 0)) > int(b["max_cpu_seconds"]) * 1000
    ):
        return "max_cpu_seconds"
    if b.get("max_wall_seconds") is not None and (now - task.created_at).total_seconds() > int(
        b["max_wall_seconds"]
    ):
        return "max_wall_seconds"
    if b.get("max_ai_calls") is not None and int(used.get("ai_calls", 0)) > int(b["max_ai_calls"]):
        return "max_ai_calls"
    return None


async def _owner_running_tasks(db: AsyncSession, owner_id: uuid.UUID, now: datetime) -> int:
    """The existing per-user cap counts running tasks: sequential tasks holding a live lease
    plus graph tasks with at least one live step lease."""
    seq = await db.scalar(
        select(func.count())
        .select_from(OrchTask)
        .where(
            OrchTask.owner_user_id == owner_id,
            OrchTask.engine == "sequential",
            OrchTask.status == "running",
            OrchTask.locked_until > now,
        )
    )
    graph = await db.scalar(
        select(func.count(func.distinct(OrchStep.task_id)))
        .select_from(OrchStep)
        .join(OrchTask, OrchTask.id == OrchStep.task_id)
        .where(
            OrchTask.owner_user_id == owner_id,
            OrchTask.engine == ENGINE,
            OrchStep.status == "running",
            OrchStep.lease_owner.is_not(None),
            OrchStep.locked_until > now,
        )
    )
    return int(seq or 0) + int(graph or 0)


# --- advancing a run --------------------------------------------------------------------------


def _rule_verdict(step: OrchStep, deps: list[OrchStep]) -> Literal["wait", "ready"] | str:
    """'wait' (a dependency is not terminal), 'ready', or a skip reason."""
    if any(d.status not in rules.TERMINAL_STEP for d in deps):
        return "wait"  # includes `uncertain`: it blocks dependents until reconciled
    statuses = [d.status for d in deps]
    if step.trigger_rule == "all_done":
        return "ready"
    if step.trigger_rule == "none_failed":
        return "ready" if all(s in OK_STATES for s in statuses) else SKIP_UPSTREAM_FAILED
    if all(s == "succeeded" for s in statuses):
        return "ready"
    if any(s in FAILED_STATES for s in statuses):
        return SKIP_UPSTREAM_FAILED
    return SKIP_UPSTREAM_SKIPPED


async def revoked_before_finish(db: AsyncSession, steps: list[OrchStep]) -> set[uuid.UUID]:
    """Ids of the finished steps whose plugin version was revoked at or before the step
    finished (revocation is terminal, so `lifecycle_changed_at` is the revocation time; an
    unknown time counts as before). A foreach container is in the set when any of its
    children is. Skipped steps never ran and are not in it."""
    done = [
        s
        for s in steps
        if s.plugin_id
        and s.plugin_version
        and s.finished_at is not None
        and s.status in rules.TERMINAL_STEP
        and s.status != "skipped"
    ]
    if not done:
        return set()
    pairs = sorted({(s.plugin_id, s.plugin_version) for s in done})
    revoked = {
        (pid, ver): at
        for pid, ver, at in (
            await db.execute(
                select(
                    PluginVersion.plugin_id,
                    PluginVersion.version,
                    PluginVersion.lifecycle_changed_at,
                ).where(
                    tuple_(PluginVersion.plugin_id, PluginVersion.version).in_(pairs),
                    PluginVersion.lifecycle == "revoked",
                )
            )
        ).all()
    }
    if not revoked:
        return set()
    out: set[uuid.UUID] = set()
    for s in done:
        key = (s.plugin_id, s.plugin_version)
        if key in revoked and (revoked[key] is None or revoked[key] <= s.finished_at):
            out.add(s.id)
    out |= {s.parent_step_id for s in steps if s.id in out and s.parent_step_id is not None}
    return out


async def _skip(
    db: AsyncSession, task: OrchTask, step: OrchStep, reason: str, actor: str, now: datetime
) -> None:
    step.status = "skipped"
    step.skip_reason = reason
    step.finished_at = now
    await record_event(
        db,
        task.id,
        actor,
        "step_skipped",
        step_id=step.id,
        detail={"step": step.step_key, "reason": reason},
        status="skipped",
        **_plugin_fields(step),
    )


async def _expand_foreach(
    db: AsyncSession,
    task: OrchTask,
    step: OrchStep,
    steps: list[OrchStep],
    actor: str,
    now: datetime,
) -> list[OrchStep]:
    """Create the bounded children of a ready foreach step. Returns the new child rows."""
    fe = step.foreach or {}
    m = GRAPH_REF_RE.match(str(fe.get("items", "")))
    max_items = int(fe.get("max_items") or 0)
    items: Any = conditions.MISSING
    src: OrchStep | None = None
    if m is not None:
        items = await step_value(db, steps, m.group("key"), m.group("path"))
        src = next(
            (s for s in steps if s.step_key == m.group("key") and s.parent_step_id is None), None
        )
    if not isinstance(items, list):
        await _fail_step(db, task, step, steps, "foreach_items_invalid", actor, now)
        return []
    if len(items) > max_items:
        await _fail_step(db, task, step, steps, "foreach_too_many_items", actor, now)
        return []
    if items and len(f"{step.step_key}[{len(items) - 1}]") > MAX_STEP_KEY_CHARS:
        # SR-04: never truncate a child key (it would collide with a sibling or the parent).
        # The compiler bounds foreach keys; this guards versions published before that.
        await _fail_step(db, task, step, steps, "foreach_key_too_long", actor, now)
        return []
    step.status = "running"  # a container: no lease, never executes itself
    step.started_at = now
    step.ready_at = step.ready_at or now
    step.output = {"count": len(items)}
    await record_event(
        db,
        task.id,
        actor,
        "step_ready",
        step_id=step.id,
        detail={"step": step.step_key, "foreach": len(items), "max_items": max_items},
        status="running",
        **_plugin_fields(step),
    )
    if not items:
        step.status = "succeeded"
        step.finished_at = now
        await record_event(
            db,
            task.id,
            actor,
            "step_succeeded",
            step_id=step.id,
            detail={"step": step.step_key, "foreach": 0},
            status="succeeded",
            **_plugin_fields(step),
        )
        return []
    assert m is not None and src is not None
    path = m.group("path")
    src_children = (
        sorted(
            (c for c in steps if c.parent_step_id == src.id), key=lambda c: c.iteration_index or 0
        )
        if _is_container(src)
        else []
    )
    next_ordinal = max(s.ordinal for s in steps) + 1
    created: list[OrchStep] = []
    body = dict(step.input or {})
    for i in range(len(items)):
        if src_children:
            exec_id = (src_children[i].output or {}).get("execution_id")
            base = f"exec:{exec_id}" + (f".{path}" if path else "")
        else:
            exec_id = (src.output or {}).get("execution_id")
            base = f"exec:{exec_id}" + (f".{path}" if path else "") + f".{i}"
        inputs: dict[str, Any] = {}
        refs = dict(body.get("input_refs") or {})
        for name, value in (body.get("inputs") or {}).items():
            if isinstance(value, dict) and set(value) == {"$item"}:
                sub = value["$item"]
                refs[name] = base + (f".{sub}" if sub else "")
            else:
                inputs[name] = value
        child = OrchStep(
            task_id=task.id,
            ordinal=next_ordinal + i,
            name=f"{step.name}[{i}]"[:100],
            agent_id=step.agent_id,
            action=step.action,
            input={"inputs": inputs, "input_refs": refs, "config": dict(body.get("config") or {})},
            idempotent=step.idempotent,
            approval_required=False,
            approved=False,
            status="pending",
            attempt=0,
            max_attempts=step.max_attempts,
            timeout_seconds=step.timeout_seconds,
            retry_backoff_seconds=step.retry_backoff_seconds,
            max_backoff_seconds=step.max_backoff_seconds,
            plugin_id=step.plugin_id,
            plugin_version=step.plugin_version,
            step_key=f"{step.step_key}[{i}]",
            depends_on=[],
            trigger_rule="all_success",
            on_failure="continue",
            parent_step_id=step.id,
            iteration_index=i,
            ready_at=now,
        )
        db.add(child)
        created.append(child)
    await db.flush()
    return created


async def _fail_step(
    db: AsyncSession,
    task: OrchTask,
    step: OrchStep,
    steps: list[OrchStep],
    code: str,
    actor: str,
    now: datetime,
) -> None:
    step.status = "failed"
    step.error_code = code[:64]
    step.finished_at = now
    step.lease_owner = None
    step.locked_until = None
    await record_event(
        db,
        task.id,
        actor,
        "step_failed",
        step_id=step.id,
        detail={"step": step.step_key, "code": code},
        status="failed",
        **_plugin_fields(step),
    )
    await _after_failure(db, task, step, steps, actor, now)


async def _after_failure(
    db: AsyncSession,
    task: OrchTask,
    step: OrchStep,
    steps: list[OrchStep],
    actor: str,
    now: datetime,
) -> None:
    if step.parent_step_id is not None:
        return  # the foreach parent rolls up its children and applies its own policy
    if step.on_failure == "fail_run" and not task.cancel_requested:
        await _cancel_run(
            db,
            task,
            steps,
            reason=STEP_FAILED,
            actor=actor,
            now=now,
            detail={"failed_step": step.step_key},
        )


async def _cancel_run(
    db: AsyncSession,
    task: OrchTask,
    steps: list[OrchStep],
    *,
    reason: str,
    actor: str,
    now: datetime,
    detail: dict[str, Any] | None = None,
) -> None:
    """Cancel pending steps at once; ask running ones to stop (their workers see
    `cancel_requested` on the next heartbeat and set Hooks.cancelled)."""
    task.cancel_requested = True
    task.cancel_reason = reason[:64]
    task.updated_at = now
    pending = 0
    for s in steps:
        if s.status in ("pending", "awaiting_approval"):
            s.status = "cancelled"
            s.finished_at = now
            pending += 1
    running = sum(1 for s in steps if s.status == "running" and not _is_container(s))
    await record_event(
        db,
        task.id,
        actor,
        "cancel_propagated",
        detail={
            "reason": reason,
            "pending_cancelled": pending,
            "running": running,
            **(detail or {}),
        },
    )


async def _rollup(
    db: AsyncSession, task: OrchTask, steps: list[OrchStep], actor: str, now: datetime
) -> bool:
    """Finish foreach parents whose children are all done, then close the task when every
    step is settled. Returns True when the task closed."""
    changed = True
    while changed:
        changed = False
        for parent in [s for s in steps if _is_container(s) and s.status == "running"]:
            children = [c for c in steps if c.parent_step_id == parent.id]
            if not children or not all(
                _settled(c, cancelling=task.cancel_requested) for c in children
            ):
                continue
            ok = all(c.status in OK_STATES for c in children)
            parent.finished_at = now
            parent.output = _bounded(
                {
                    "count": len(children),
                    "succeeded": sum(1 for c in children if c.status == "succeeded"),
                    "execution_ids": [
                        (c.output or {}).get("execution_id")
                        for c in sorted(children, key=lambda c: c.iteration_index or 0)
                    ],
                }
            )
            changed = True
            if ok:
                parent.status = "succeeded"
                await record_event(
                    db,
                    task.id,
                    actor,
                    "step_succeeded",
                    step_id=parent.id,
                    detail={"step": parent.step_key, "foreach": len(children)},
                    status="succeeded",
                    **_plugin_fields(parent),
                )
            elif task.cancel_requested and all(
                c.status in ("cancelled", "succeeded", "skipped", "uncertain") for c in children
            ):
                parent.status = "cancelled"
            else:
                await _fail_step(db, task, parent, steps, "foreach_child_failed", actor, now)
    cancelling = task.cancel_requested
    if not all(_settled(s, cancelling=cancelling) for s in steps):
        return False
    failed = [s.step_key for s in steps if s.parent_step_id is None and s.status == "failed"]
    if cancelling:
        status = "cancelled" if task.cancel_reason == CANCELLED_BY_USER else "failed"
        reason = task.cancel_reason or "cancelled"
    else:
        status, reason = "succeeded", "all_steps_done"
    task.status = status
    task.lease_owner = None
    task.locked_until = None
    task.finished_at = now
    task.updated_at = now
    await record_event(
        db,
        task.id,
        actor,
        status,
        detail={
            "reason": reason,
            "failed_steps": failed[:20],
            "tolerated_failures": len(failed) if status == "succeeded" else 0,
        },
        status=status,
    )
    return True


async def _advance(
    db: AsyncSession,
    task: OrchTask,
    *,
    worker_id: str,
    settings: Settings,
    now: datetime,
    limit: int,
) -> list[GraphClaim]:
    """One deterministic advancement of a locked run: skips, conditions, foreach expansion,
    budget, claims (at most `limit`), roll-up and the next wake time."""
    actor = _actor(worker_id)
    steps = await _steps(db, task.id)
    if task.status in rules.TERMINAL_TASK:
        return []
    # budget (wall clock / cpu / ai calls can be exceeded while steps run)
    problem = _budget_problem(task, now)
    if problem and not task.cancel_requested:
        await record_event(
            db,
            task.id,
            actor,
            "budget_exhausted",
            detail={"budget": problem, "used": task.budget_used},
        )
        await _cancel_run(
            db,
            task,
            steps,
            reason=BUDGET_EXHAUSTED,
            actor=actor,
            now=now,
            detail={"budget": problem},
        )

    # readiness to a fixpoint (skips cascade)
    ready: list[OrchStep] = []
    if not task.cancel_requested:
        revoked = await revoked_before_finish(db, steps)
        changed = True
        while changed:
            changed = False
            top = {s.step_key: s for s in steps if s.parent_step_id is None}
            for s in steps:
                if s.status != "pending" or s.parent_step_id is not None or s in ready:
                    continue
                deps = [top[d] for d in s.depends_on if d in top]
                verdict = _rule_verdict(s, deps)
                if verdict == "wait":
                    continue
                if any(d.id in revoked or d.skip_reason == SKIP_UPSTREAM_REVOKED for d in deps):
                    verdict = SKIP_UPSTREAM_REVOKED
                if verdict != "ready":
                    await _skip(db, task, s, verdict, actor, now)
                    changed = True
                    continue
                if s.condition is not None and s.ready_at is None:
                    _, refs = conditions.validate(s.condition)
                    values = {(k, p): await step_value(db, steps, k, p) for k, p in refs.steps}
                    verdict_c = conditions.evaluate(s.condition, _lookup(values))
                    if not verdict_c.run:
                        await _skip(db, task, s, verdict_c.reason or "condition_false", actor, now)
                        changed = True
                        continue
                if _is_container(s):
                    children = await _expand_foreach(db, task, s, steps, actor, now)
                    steps.extend(children)
                    changed = True
                    continue
                if s.ready_at is None:
                    s.ready_at = now
                    await record_event(
                        db,
                        task.id,
                        actor,
                        "step_ready",
                        step_id=s.id,
                        detail={"step": s.step_key},
                        status="pending",
                        **_plugin_fields(s),
                    )
                ready.append(s)
        # foreach children are ready when created
        ready.extend(
            s
            for s in steps
            if s.status == "pending" and s.parent_step_id is not None and s not in ready
        )

    due = [s for s in ready if s.next_attempt_at is None or s.next_attempt_at <= now]
    due.sort(key=lambda s: (s.ready_at or now, s.ordinal))
    claims: list[GraphClaim] = []
    capacity_blocked = False
    if due and not task.paused and not task.cancel_requested:
        running = sum(1 for s in steps if s.status == "running" and s.lease_owner is not None)
        free = min(_effective_parallel(task, settings) - running, limit)
        if running == 0 and free > 0:
            await db.execute(select(User.id).where(User.id == task.owner_user_id).with_for_update())
            if (
                await _owner_running_tasks(db, task.owner_user_id, now)
                >= settings.ORCH_TASK_MAX_RUNNING_PER_USER
            ):
                free = 0
        if free <= 0:
            capacity_blocked = True
        take = due[: max(free, 0)]
        if take and _budget_problem(task, now, claiming=len(take)) == "max_steps":
            allowed = int(task.budget["max_steps"]) - int((task.budget_used or {}).get("steps", 0))
            take = take[: max(allowed, 0)]
            if not take:
                await record_event(
                    db,
                    task.id,
                    actor,
                    "budget_exhausted",
                    detail={"budget": "max_steps", "used": task.budget_used},
                )
                await _cancel_run(
                    db,
                    task,
                    steps,
                    reason=BUDGET_EXHAUSTED,
                    actor=actor,
                    now=now,
                    detail={"budget": "max_steps"},
                )
        if take:
            locked = set(
                await db.scalars(
                    select(OrchStep.id)
                    .where(OrchStep.id.in_([s.id for s in take]), OrchStep.status == "pending")
                    .with_for_update(skip_locked=True)
                )
            )
            lease_until = now + timedelta(seconds=settings.ORCH_STEP_LEASE_SECONDS)
            for s in take:
                if s.id not in locked:
                    continue
                s.status = "running"
                s.attempt += 1
                s.fence += 1
                s.lease_owner = worker_id[:64]
                s.locked_until = lease_until
                s.heartbeat_at = now
                s.started_at = now
                s.finished_at = None
                s.error_code = None
                s.next_attempt_at = None
                await record_event(
                    db,
                    task.id,
                    actor,
                    "step_claimed",
                    step_id=s.id,
                    detail={"step": s.step_key, "attempt": s.attempt, "fence": s.fence},
                    status="running",
                    **_plugin_fields(s),
                )
                claims.append(_claim(task, s, worker_id))
            used = dict(task.budget_used or {})
            used["steps"] = int(used.get("steps", 0)) + len(claims)
            task.budget_used = used
            if len(claims) < len(due):
                capacity_blocked = True

    if await _rollup(db, task, steps, actor, now):
        return claims
    task.status = "running" if any(s.status == "running" for s in steps) else "queued"
    task.updated_at = now
    waits = [
        s.next_attempt_at
        for s in ready
        if s.next_attempt_at is not None and s.next_attempt_at > now
    ]
    if capacity_blocked:
        task.next_run_at = now + CAPACITY_WAKE
    elif waits:
        task.next_run_at = min(waits)
    else:
        task.next_run_at = now + IDLE_WAKE
    return claims


def _claim(task: OrchTask, s: OrchStep, worker_id: str) -> GraphClaim:
    return GraphClaim(
        task_id=task.id,
        owner_user_id=task.owner_user_id,
        step_id=s.id,
        step_key=s.step_key or str(s.ordinal),
        ordinal=s.ordinal,
        worker_id=worker_id,
        fence=s.fence,
        attempt=s.attempt,
        max_attempts=s.max_attempts,
        action=s.action,
        agent_id=s.agent_id,
        input=dict(s.input or {}),
        idempotent=s.idempotent,
        side_effect="none",
        timeout_seconds=s.timeout_seconds,
        retry_backoff_seconds=s.retry_backoff_seconds,
        correlation_id=task.correlation_id,
        workflow_id=task.workflow_id,
        workflow_version=task.workflow_version,
        plugin_id=s.plugin_id,
        plugin_version=s.plugin_version,
        python_only=task.python_only,
        checkpoint=dict(s.checkpoint) if s.checkpoint is not None else None,
        checkpoint_seq=s.checkpoint_seq,
        ready_at=s.ready_at,
        parent_step_id=s.parent_step_id,
        iteration_index=s.iteration_index,
    )


def _lookup(values: dict[tuple[str, str | None], Any]) -> conditions.Resolver:
    def get(key: str, path: str | None) -> Any:
        return values.get((key, path), conditions.MISSING)

    return get


async def _advance_failed(
    db: AsyncSession, task_id: uuid.UUID, *, now: datetime, error: str, actor: str
) -> None:
    """Back off a run whose advancement raised (its changes were rolled back) and leave a
    trace event with the exception class only."""
    try:
        async with db.begin_nested():
            await db.execute(
                update(OrchTask)
                .where(OrchTask.id == task_id, OrchTask.status.in_(("queued", "running")))
                .values(next_run_at=now + ADVANCE_FAILED_BACKOFF)
            )
            await record_event(
                db, task_id, _actor(actor), "advance_failed", detail={"error": error[:64]}
            )
    except Exception:  # the pass goes on; the run is retried at its next wake
        return


async def claim_ready_steps(
    db: AsyncSession,
    *,
    worker_id: str,
    settings: Settings,
    limit: int,
    now: datetime | None = None,
) -> list[GraphClaim]:
    """Advance due graph runs and claim up to `limit` ready steps (one transaction)."""
    now = now or _now()
    if limit <= 0:
        return []
    candidates = list(
        await db.scalars(
            select(OrchTask.id)
            .where(
                OrchTask.engine == ENGINE,
                OrchTask.status.in_(("queued", "running")),
                OrchTask.next_run_at <= now,
            )
            .order_by(OrchTask.next_run_at, OrchTask.created_at)
            .limit(max(limit * 4, 8))
        )
    )
    claims: list[GraphClaim] = []
    for task_id in candidates:
        if len(claims) >= limit:
            break
        # One savepoint per run (SR-04): a run whose advancement raises is rolled back alone
        # and backed off; it never aborts the claims of the other runs in this pass.
        try:
            async with db.begin_nested():
                task = await _lock_task(db, task_id, skip_locked=True)
                if task is None or task.status in rules.TERMINAL_TASK:
                    continue
                if task.paused:
                    task.next_run_at = now + IDLE_WAKE  # resume wakes it
                    continue
                claims += await _advance(
                    db, task, worker_id=worker_id, settings=settings, now=now,
                    limit=limit - len(claims),
                )  # fmt: skip
        except Exception as exc:
            await _advance_failed(db, task_id, now=now, error=type(exc).__name__, actor=worker_id)
    if claims:
        se = dict(
            (
                await db.execute(
                    select(OrchStep.id, PluginVersion.side_effect)
                    .join(
                        PluginVersion,
                        and_(
                            PluginVersion.plugin_id == OrchStep.plugin_id,
                            PluginVersion.version == OrchStep.plugin_version,
                        ),
                    )
                    .where(OrchStep.id.in_([c.step_id for c in claims]))
                )
            )
            .tuples()
            .all()
        )
        claims = [replace(c, side_effect=se.get(c.step_id) or "none") for c in claims]
    return claims


# --- leases -----------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Renewal:
    held: bool
    cancel_requested: bool


async def renew_lease(
    db: AsyncSession,
    claim: GraphClaim,
    *,
    settings: Settings,
    now: datetime | None = None,
    event: bool = True,
) -> Renewal:
    """Fenced heartbeat. `held=False` means the lease is gone (expired and recovered, or the
    step was settled elsewhere): the caller must stop the work and expect its result to be
    discarded."""
    now = now or _now()
    won = (
        await db.execute(
            update(OrchStep)
            .where(
                OrchStep.id == claim.step_id,
                OrchStep.fence == claim.fence,
                OrchStep.lease_owner == claim.worker_id[:64],
                OrchStep.status == "running",
            )
            .values(
                locked_until=now + timedelta(seconds=settings.ORCH_STEP_LEASE_SECONDS),
                heartbeat_at=now,
            )
            .returning(OrchStep.id)
        )
    ).first()
    cancel = bool(
        await db.scalar(select(OrchTask.cancel_requested).where(OrchTask.id == claim.task_id))
    )
    if won is not None and event:
        await record_event(
            db,
            claim.task_id,
            _actor(claim.worker_id),
            "lease_renewed",
            step_id=claim.step_id,
            detail={"step": claim.step_key, "fence": claim.fence},
            correlation_id=claim.correlation_id,
            plugin_id=claim.plugin_id,
            plugin_version=claim.plugin_version,
        )
    return Renewal(held=won is not None, cancel_requested=cancel)


async def cancel_requested(db: AsyncSession, task_id: uuid.UUID) -> bool:
    return bool(await db.scalar(select(OrchTask.cancel_requested).where(OrchTask.id == task_id)))


async def save_checkpoint(
    db: AsyncSession, claim: GraphClaim, state: dict[str, Any], *, now: datetime | None = None
) -> int | None:
    """Fenced durable checkpoint of a running step. None when the lease is no longer held."""
    now = now or _now()
    text = json.dumps(state, sort_keys=True, default=str)
    if len(text.encode()) > MAX_CHECKPOINT_BYTES:
        raise ValueError("checkpoint_too_large")
    row = (
        await db.execute(
            update(OrchStep)
            .where(
                OrchStep.id == claim.step_id,
                OrchStep.fence == claim.fence,
                OrchStep.lease_owner == claim.worker_id[:64],
                OrchStep.status == "running",
            )
            .values(
                checkpoint=json.loads(text),
                checkpoint_seq=OrchStep.checkpoint_seq + 1,
                checkpoint_at=now,
            )
            .returning(OrchStep.checkpoint_seq)
        )
    ).first()
    if row is None:
        return None
    await record_event(
        db,
        claim.task_id,
        _actor(claim.worker_id),
        "checkpoint_saved",
        step_id=claim.step_id,
        detail={
            "step": claim.step_key,
            "seq": int(row[0]),
            "fence": claim.fence,
            "bytes": len(text),
        },
        correlation_id=claim.correlation_id,
        plugin_id=claim.plugin_id,
        plugin_version=claim.plugin_version,
    )
    return int(row[0])


# --- finishing --------------------------------------------------------------------------------


def _retry_delay(step: OrchStep, settings: Settings) -> int:
    cap = settings.ORCH_RETRY_MAX_BACKOFF_SECONDS
    if step.max_backoff_seconds is not None:
        cap = min(cap, step.max_backoff_seconds)
    return rules.retry_delay_seconds(max(step.attempt, 1), step.retry_backoff_seconds, cap)


async def _account(task: OrchTask, outcome: GraphOutcome) -> None:
    used = dict(task.budget_used or {})
    if outcome.cpu_ms is not None:
        used["cpu_ms"] = int(used.get("cpu_ms", 0)) + int(outcome.cpu_ms)
        used["cpu_measured_steps"] = int(used.get("cpu_measured_steps", 0)) + 1
    used["ai_calls"] = int(used.get("ai_calls", 0)) + int(outcome.ai_calls or 0)
    task.budget_used = used


async def _ledger_after(
    db: AsyncSession,
    task: OrchTask,
    step: OrchStep,
    outcome: GraphOutcome,
    fence: int,
    now: datetime,
) -> None:
    """The engine-level ledger entry of a side-effecting plugin step (key per step, not per
    attempt): committed with the step's success, aborted on a sure failure, uncertain when
    the outcome is unknown."""
    key = ledger.step_key(task.id, step.step_key or str(step.ordinal), "plugin")
    row = await ledger.lookup(db, key)
    if row is None or row.status != "pending":
        return
    if outcome.ok:
        if await ledger.commit(
            db,
            key,
            fence=fence,
            result=_bounded(outcome.output),
            execution_id=outcome.execution_id,
            now=now,
        ):
            await record_event(
                db,
                task.id,
                "engine",
                "side_effect_recorded",
                step_id=step.id,
                detail={
                    "step": step.step_key,
                    "key_sha": hashlib.sha256(key.encode()).hexdigest()[:16],
                    "kind": row.kind,
                    "status": "committed",
                    "fence": fence,
                },
                execution_id=outcome.execution_id,
                **_plugin_fields(step),
            )
    elif outcome.uncertain or outcome.error_code == rules.OUTCOME_UNKNOWN:
        await ledger.mark_uncertain(db, key, fence=fence, now=now)
    else:
        await ledger.abort(db, key, fence=fence, now=now)


async def _apply(
    db: AsyncSession,
    task: OrchTask,
    step: OrchStep,
    steps: list[OrchStep],
    outcome: GraphOutcome,
    *,
    settings: Settings,
    actor: str,
    now: datetime,
) -> None:
    fence = step.fence
    step.lease_owner = None
    step.locked_until = None
    step.finished_at = now
    task.updated_at = now
    task.next_run_at = now  # wake the run: dependents may be ready
    await _account(task, outcome)
    trace = {
        "execution_id": outcome.execution_id,
        "duration_ms": outcome.duration_ms,
        **_plugin_fields(step),
    }
    await _ledger_after(db, task, step, outcome, fence, now)
    if outcome.ok:
        step.status = "succeeded"
        step.output = _bounded(outcome.output)
        step.error_code = None
        await record_event(
            db,
            task.id,
            actor,
            "step_succeeded",
            step_id=step.id,
            detail={
                "step": step.step_key,
                "attempt": step.attempt,
                "fence": fence,
                "reused_side_effect": outcome.reused_side_effect,
            },
            status="succeeded",
            **trace,
        )
    elif outcome.cancelled:
        step.status = "cancelled"
        step.error_code = "cancelled"
        await record_event(
            db,
            task.id,
            actor,
            "step_cancelled",
            step_id=step.id,
            detail={"step": step.step_key, "fence": fence},
            status="cancelled",
            **trace,
        )
    else:
        code = outcome.policy_violation or rules.classify_error(
            outcome.error_code or "failed", idempotent=step.idempotent, timed_out=outcome.timed_out
        )
        step.error_code = code[:64]
        if outcome.policy_violation:
            await record_event(
                db,
                task.id,
                actor,
                "policy_violation",
                step_id=step.id,
                detail={"step": step.step_key, "code": outcome.policy_violation},
                status="failed",
                **trace,
            )
        if outcome.uncertain or (code == rules.OUTCOME_UNKNOWN):
            step.status = "uncertain"
            await record_event(
                db,
                task.id,
                actor,
                "step_uncertain",
                step_id=step.id,
                detail={"step": step.step_key, "code": code, "fence": fence},
                status="uncertain",
                **trace,
            )
        elif (
            not outcome.policy_violation
            and not task.cancel_requested
            and rules.should_retry(
                idempotent=step.idempotent,
                error_code=code,
                attempts_started=step.attempt,
                max_attempts=step.max_attempts,
            )
        ):
            delay = _retry_delay(step, settings)
            step.status = "pending"
            step.finished_at = None
            step.next_attempt_at = now + timedelta(seconds=delay)
            await record_event(
                db,
                task.id,
                actor,
                "step_retry",
                step_id=step.id,
                detail={
                    "step": step.step_key,
                    "code": code,
                    "attempt": step.attempt,
                    "delay_seconds": delay,
                },
                status="retry",
                **trace,
            )
        elif task.cancel_requested and code in ("cancelled", "plugin_cancelled"):
            step.status = "cancelled"
        else:
            step.status = "failed"
            await record_event(
                db,
                task.id,
                actor,
                "step_failed",
                step_id=step.id,
                detail={"step": step.step_key, "code": code, "attempt": step.attempt},
                status="failed",
                **trace,
            )
            await _after_failure(db, task, step, steps, actor, now)
    problem = _budget_problem(task, now)
    if problem in ("max_ai_calls", "max_cpu_seconds") and not task.cancel_requested:
        await record_event(
            db,
            task.id,
            actor,
            "budget_exhausted",
            detail={"budget": problem, "used": task.budget_used},
        )
        await _cancel_run(
            db,
            task,
            steps,
            reason=BUDGET_EXHAUSTED,
            actor=actor,
            now=now,
            detail={"budget": problem},
        )
    if not await _rollup(db, task, steps, actor, now):
        task.status = "running" if any(s.status == "running" for s in steps) else "queued"


async def finish_graph_step(
    db: AsyncSession,
    claim: GraphClaim,
    outcome: GraphOutcome,
    *,
    settings: Settings,
    now: datetime | None = None,
) -> bool:
    """Record a step result. Accepted only while (lease_owner, fence) still match and the step
    is running; otherwise `late_result_discarded` and nothing else changes."""
    now = now or _now()
    task = await _lock_task(db, claim.task_id)
    step = await db.scalar(
        select(OrchStep)
        .where(OrchStep.id == claim.step_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    actor = _actor(claim.worker_id)
    if (
        task is None
        or step is None
        or step.status != "running"
        or step.fence != claim.fence
        or step.lease_owner != claim.worker_id[:64]
    ):
        if task is not None:
            await record_event(
                db,
                task.id,
                actor,
                "late_result_discarded",
                step_id=claim.step_id,
                detail={
                    "step": claim.step_key,
                    "fence": claim.fence,
                    "current_fence": step.fence if step else None,
                    "current_status": step.status if step else None,
                    "ok": outcome.ok,
                },
                execution_id=outcome.execution_id,
                plugin_id=claim.plugin_id,
                plugin_version=claim.plugin_version,
            )
        return False
    steps = await _steps(db, task.id)
    step = next(s for s in steps if s.id == claim.step_id)
    await _apply(db, task, step, steps, outcome, settings=settings, actor=actor, now=now)
    return True


# --- recovery ---------------------------------------------------------------------------------


async def _outcome_from_execution(db: AsyncSession, step: OrchStep, now: datetime) -> GraphOutcome:
    """The Phase 2 execution-row rule, per fenced attempt: finished -> keep its result;
    running -> abandon it (timed_out / worker_lost); none -> it never started."""
    from app.orchestrator.task_runner import graph_outcome_from_result  # local: cycle
    from app.plugins.executor import abandon_running, result_from_row

    row = await db.scalar(
        select(PluginExecution)
        .where(PluginExecution.idempotency_key == exec_idempotency_key(step.id, step.fence))
        .execution_options(populate_existing=True)
    )
    if row is None:
        # The executor commits the `running` row before the handler runs: no row means the
        # plugin never started, so even a non-idempotent step is safe to retry.
        return GraphOutcome(ok=False, error_code="unreachable")
    if row.status == "running":
        await abandon_running(db, execution_ids=[row.id], now=now)
        await record_event(
            db,
            step.task_id,
            "recovery",
            "plugin_execution_finished",
            step_id=step.id,
            detail={
                "step": step.step_key,
                "execution_id": str(row.id),
                "status": "timed_out",
                "code": "worker_lost",
                "fence": step.fence,
            },
            execution_id=row.id,
            plugin_id=row.plugin_id,
            plugin_version=row.plugin_version,
            status="timed_out",
            duration_ms=row.duration_ms,
        )
        return GraphOutcome(
            ok=False,
            error_code="timeout",
            timed_out=True,
            execution_id=row.id,
            execution_status="timed_out",
            duration_ms=row.duration_ms,
        )
    return graph_outcome_from_result(
        result_from_row(row), summary_bytes=2048, idempotent=step.idempotent
    )


async def recover_expired_steps(
    db: AsyncSession, *, settings: Settings, now: datetime | None = None
) -> int:
    """Take back expired step leases (only those; other steps are untouched)."""
    now = now or _now()
    expired = (
        await db.execute(
            select(OrchStep.id, OrchStep.task_id)
            .join(OrchTask, OrchTask.id == OrchStep.task_id)
            .where(
                OrchTask.engine == ENGINE,
                OrchStep.status == "running",
                OrchStep.lease_owner.is_not(None),
                OrchStep.locked_until < now,
            )
            .order_by(OrchStep.locked_until)
            .limit(100)
        )
    ).all()
    count = 0
    for step_id, task_id in expired:
        task = await _lock_task(db, task_id, skip_locked=True)
        if task is None:
            continue
        steps = await _steps(db, task.id)
        step = next((s for s in steps if s.id == step_id), None)
        if (
            step is None
            or step.status != "running"
            or step.locked_until is None
            or step.locked_until >= now
        ):
            continue
        await record_event(
            db,
            task.id,
            "recovery",
            "lease_expired",
            step_id=step.id,
            detail={"step": step.step_key, "fence": step.fence, "owner": step.lease_owner},
            **_plugin_fields(step),
        )
        outcome = await _outcome_from_execution(db, step, now)
        await _apply(db, task, step, steps, outcome, settings=settings, actor="recovery", now=now)
        count += 1
    return count


async def release_lease(
    db: AsyncSession,
    claim: GraphClaim,
    *,
    settings: Settings,
    reason: str = "shutdown",
    now: datetime | None = None,
) -> bool:
    """Give a claimed step back (worker shutdown after the grace period). An attempt that
    never started, or an idempotent one, goes back to pending (the attempt is not counted);
    a non-idempotent attempt that may have acted becomes uncertain."""
    from app.plugins.executor import abandon_running

    now = now or _now()
    task = await _lock_task(db, claim.task_id)
    if task is None:
        return False
    steps = await _steps(db, task.id)
    step = next((s for s in steps if s.id == claim.step_id), None)
    if (
        step is None
        or step.status != "running"
        or step.fence != claim.fence
        or step.lease_owner != claim.worker_id[:64]
    ):
        return False
    row = await db.scalar(
        select(PluginExecution)
        .where(PluginExecution.idempotency_key == exec_idempotency_key(step.id, step.fence))
        .execution_options(populate_existing=True)
    )
    started = row is not None
    if row is not None and row.status == "running":
        await abandon_running(db, execution_ids=[row.id], now=now)
    step.lease_owner = None
    step.locked_until = None
    await record_event(
        db,
        task.id,
        _actor(claim.worker_id),
        "lease_released",
        step_id=step.id,
        detail={"step": step.step_key, "fence": step.fence, "reason": reason, "started": started},
        **_plugin_fields(step),
    )
    if started and not step.idempotent and (row is None or row.status != "succeeded"):
        await _apply(
            db,
            task,
            step,
            steps,
            GraphOutcome(ok=False, error_code="timeout", timed_out=True),
            settings=settings,
            actor="recovery",
            now=now,
        )
        return True
    step.status = "pending"
    step.attempt = max(step.attempt - 1, 0)
    step.started_at = None
    step.next_attempt_at = None
    task.next_run_at = now
    task.status = "running" if any(s.status == "running" for s in steps) else "queued"
    return True


# --- user / operator controls -------------------------------------------------------------------


async def _locked_or_404(db: AsyncSession, task_id: uuid.UUID) -> OrchTask:
    task = await _lock_task(db, task_id)
    if task is None:
        raise TaskError(404, "not_found", "no such graph run")
    return task


async def cancel_run(
    db: AsyncSession,
    task_id: uuid.UUID,
    *,
    actor: str,
    reason: str = CANCELLED_BY_USER,
    now: datetime | None = None,
) -> OrchTask:
    now = now or _now()
    task = await _locked_or_404(db, task_id)
    if task.status in rules.TERMINAL_TASK:
        return task
    steps = await _steps(db, task.id)
    await record_event(db, task.id, actor, "cancel_requested", detail={"reason": reason})
    await _cancel_run(db, task, steps, reason=reason, actor=actor, now=now)
    if not await _rollup(db, task, steps, actor, now):
        task.next_run_at = now
    return task


async def pause_run(
    db: AsyncSession, task_id: uuid.UUID, *, actor: str, now: datetime | None = None
) -> OrchTask:
    now = now or _now()
    task = await _locked_or_404(db, task_id)
    if task.status in rules.TERMINAL_TASK:
        raise TaskError(409, "task_finished", "a finished run cannot be paused")
    if not task.paused:
        task.paused = True
        task.updated_at = now
        await record_event(db, task.id, actor, "run_paused")
    return task


async def resume_run(
    db: AsyncSession, task_id: uuid.UUID, *, actor: str, now: datetime | None = None
) -> OrchTask:
    now = now or _now()
    task = await _locked_or_404(db, task_id)
    if task.status in rules.TERMINAL_TASK:
        raise TaskError(409, "task_finished", "a finished run cannot be resumed")
    if task.paused:
        task.paused = False
        task.next_run_at = now
        task.updated_at = now
        await record_event(db, task.id, actor, "run_resumed")
    return task


def _downstream(steps: list[OrchStep], keys: set[str]) -> set[str]:
    out = set(keys)
    changed = True
    while changed:
        changed = False
        for s in steps:
            if s.parent_step_id is None and s.step_key not in out and set(s.depends_on) & out:
                out.add(s.step_key or "")
                changed = True
    return out


async def retry_run(
    db: AsyncSession,
    task_id: uuid.UUID,
    *,
    actor: str,
    step_keys: list[str] | None = None,
    paused: bool = False,
    now: datetime | None = None,
) -> OrchTask:
    """Re-queue only the failed / cancelled steps (or the given ones) and their dependents
    that were skipped or cancelled because of them. Succeeded steps keep their outputs;
    condition-skipped steps stay skipped. Fences keep increasing, so no execution key is ever
    reused.

    `uncertain` steps are never re-queued here (SR-05): their side effect may have happened,
    and only an admin's `reconcile_step` decides. They are kept as they are and keep blocking
    their dependents.

    The pause state is explicit (F-1): `paused` replaces whatever the run had before, so a run
    cancelled or failed while paused runs again unless the caller asks for it to stay paused.
    The trace records both the old and the new state."""
    now = now or _now()
    task = await _locked_or_404(db, task_id)
    if task.status not in ("failed", "cancelled"):
        raise TaskError(409, "not_retryable", "only a failed or cancelled run can be retried")
    steps = await _steps(db, task.id)
    top = [s for s in steps if s.parent_step_id is None]
    retryable = {"failed", "cancelled"}  # never "uncertain": admin reconcile only (SR-05)
    if step_keys:
        unknown = set(step_keys) - {s.step_key for s in top}
        if unknown:
            raise TaskError(422, "unknown_step_key", ", ".join(sorted(unknown))[:200])
        roots = {s.step_key for s in top if s.step_key in step_keys and s.status in retryable}
        if not roots:
            raise TaskError(409, "not_retryable", "none of these steps failed")
    else:
        roots = {s.step_key for s in top if s.status in retryable and s.step_key}
    roots = {k for k in roots if k}
    affected = _downstream(steps, roots)
    requeued: list[str] = []
    for s in top:
        if s.step_key not in affected:
            continue
        downstream_only = s.step_key not in roots
        if downstream_only and not (
            s.status == "cancelled"
            or (
                s.status == "skipped"
                and s.skip_reason in (SKIP_UPSTREAM_FAILED, SKIP_UPSTREAM_SKIPPED)
            )
        ):
            continue
        if s.status in ("succeeded",) or (
            s.status == "skipped"
            and s.skip_reason not in (SKIP_UPSTREAM_FAILED, SKIP_UPSTREAM_SKIPPED)
        ):
            continue
        children = [c for c in steps if c.parent_step_id == s.id]
        if _is_container(s) and children:
            for c in children:
                if c.status in retryable:
                    _reset(c)
            s.status = "running"
            s.finished_at = None
            s.error_code = None
        else:
            _reset(s)
        requeued.append(s.step_key or "")
    was_paused = bool(task.paused)
    task.status = "queued"
    task.finished_at = None
    task.cancel_requested = False
    task.cancel_reason = None
    task.paused = paused
    task.next_run_at = now
    task.updated_at = now
    await record_event(
        db,
        task.id,
        actor,
        "run_retry_requested",
        detail={"steps": sorted(requeued)[:64], "paused": paused, "was_paused": was_paused},
    )
    return task


def _reset(s: OrchStep) -> None:
    s.status = "pending"
    s.attempt = 0
    s.error_code = None
    s.finished_at = None
    s.started_at = None
    s.next_attempt_at = None
    s.skip_reason = None
    s.ready_at = None
    s.output = {}
    s.lease_owner = None
    s.locked_until = None


async def reconcile_step(
    db: AsyncSession,
    task_id: uuid.UUID,
    step_id: uuid.UUID,
    *,
    decision: Literal["done", "not_done"],
    actor: str,
    now: datetime | None = None,
) -> OrchTask:
    """An operator's decision on an `uncertain` step. done: the effect happened (the step
    succeeds; ledger entries become reconciled_done). not_done: it did not (entries become
    reconciled_not_done and the step is re-queued with one more attempt)."""
    now = now or _now()
    task = await _locked_or_404(db, task_id)
    steps = await _steps(db, task.id)
    step = next((s for s in steps if s.id == step_id), None)
    if step is None:
        raise TaskError(404, "not_found", "no such step")
    if step.status != "uncertain":
        raise TaskError(409, "not_uncertain", f"step is {step.status}")
    for row in await ledger.for_step(db, step.id):
        if row.status in ("pending", "uncertain"):
            await ledger.reconcile(db, row.idempotency_key, decision=decision, now=now)
    await record_event(
        db,
        task.id,
        actor,
        "step_reconciled",
        step_id=step.id,
        detail={"step": step.step_key, "decision": decision},
        status=step.status,
        **_plugin_fields(step),
    )
    if decision == "done":
        step.status = "succeeded"
        step.finished_at = now
        step.output = {**(step.output or {}), "reconciled": "done"}
    else:
        step.status = "pending"
        step.max_attempts = min(10, max(step.max_attempts, step.attempt + 1))
        step.next_attempt_at = None
        step.finished_at = None
    if task.status not in rules.TERMINAL_TASK:
        task.next_run_at = now
        if not await _rollup(db, task, steps, actor, now):
            task.status = "running" if any(s.status == "running" for s in steps) else "queued"
    return task


async def ledger_begin_for_step(
    db: AsyncSession, claim: GraphClaim, *, now: datetime | None = None
) -> ledger.Begin | None:
    """The engine-level ledger entry of a side-effecting plugin step, before it executes.
    Takeover is safe: the executor persists a plugin's artifact in the same transaction that
    finishes its execution row, so a dead attempt's missing commit proves nothing happened."""
    if claim.side_effect in ("none", "") or claim.side_effect not in ledger.KINDS:
        return None
    key = ledger.step_key(claim.task_id, claim.step_key, "plugin")
    return await ledger.begin(
        db,
        key,
        kind=claim.side_effect,
        target=f"plugin:{claim.plugin_id}@{claim.plugin_version}",
        fence=claim.fence,
        task_id=claim.task_id,
        step_id=claim.step_id,
        plugin_id=claim.plugin_id,
        plugin_version=claim.plugin_version,
        takeover=True,
        now=now,
    )


__all__ = [
    "ENGINE",
    "MAX_STEP_KEY_CHARS",
    "SKIP_UPSTREAM_REVOKED",
    "GraphClaim",
    "GraphOutcome",
    "Renewal",
    "cancel_requested",
    "cancel_run",
    "claim_ready_steps",
    "create_graph_task",
    "exec_idempotency_key",
    "finish_graph_step",
    "ledger_begin_for_step",
    "pause_run",
    "reconcile_step",
    "recover_expired_steps",
    "release_lease",
    "renew_lease",
    "resolve_run_inputs",
    "resume_run",
    "retry_run",
    "revoked_before_finish",
    "save_checkpoint",
    "step_value",
]
