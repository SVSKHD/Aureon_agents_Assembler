"""Runs one claimed step by calling its agent (docs/45 section 4).

The runner knows the catalogue in app/orchestrator/actions.py and nothing else. It returns an
Outcome (ok/output or an error code). It never writes task rows; the worker passes the result
to task_store.finish_step.

Error codes are the ones tasks.py understands: `not_configured` and `unreachable` mean the call
never reached the agent; `timeout` and `upstream_error` are transient; anything else is final.

Plugin steps (agent_id "plugins", Phase 2) run through app/plugins/executor.py with the trace
events `plugin_execution_started` / `plugin_execution_finished` written in the executor's own
transactions. Their orch step output is a bounded summary; the full output lives in
plugins.executions. Executor error classes map onto the codes above (`plugin_outcome`).
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.models.orch import OrchEvent, OrchStep
from app.models.plugins import PluginExecution, PluginVersion
from app.orchestrator import graph_store, policy_hooks, task_store
from app.orchestrator.freefall.client import FreefallClient, FreefallError
from app.orchestrator.graph_store import GraphClaim, GraphOutcome
from app.orchestrator.scopes import scopes_for_role
from app.orchestrator.task_store import Claim, Outcome
from app.plugins import context as trace
from app.plugins import exec_trace
from app.plugins.contract import ErrorClass, ExecutionRequest, ExecutionResult, PermissionContext
from app.plugins.redact import bounded_preview


class StepFailure(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _freefall_code(exc: FreefallError) -> str:
    # The code only: never the URL or the upstream message.
    return (exc.code or "upstream_error")[:64]


async def _call_freefall(claim: Claim, freefall: FreefallClient | None) -> dict[str, Any]:
    if freefall is None:
        raise StepFailure("not_configured")
    on_behalf = str(claim.owner_user_id)
    try:
        if claim.action == "freefall.capabilities":
            return await freefall.capabilities(on_behalf_of=on_behalf)
        if claim.action == "freefall.task.submit":
            # Freefall keys task submit by Idempotency-Key, so a retry cannot create two tasks.
            out = await freefall.submit_task(
                claim.input["session_id"],
                instruction=claim.input["instruction"],
                background=claim.input["background"],
                idempotency_key=f"orch-{claim.step_id}",
                on_behalf_of=on_behalf,
            )
            return {"task_id": out.get("id"), "status": out.get("status")}
        if claim.action == "freefall.task.cancel":
            out = await freefall.cancel_task(claim.input["task_id"], on_behalf_of=on_behalf)
            return {"task_id": out.get("id"), "status": out.get("status")}
    except FreefallError as exc:
        raise StepFailure(_freefall_code(exc)) from exc
    raise StepFailure("unknown_action")


async def run_action(
    claim: Claim,
    *,
    freefall: FreefallClient | None,
    sm: async_sessionmaker[AsyncSession] | None = None,
    settings: Settings | None = None,
) -> Outcome:
    """Run the step, bounded by its own timeout. Never raises: every failure is an Outcome."""
    if claim.agent_id == task_store.PLUGIN_AGENT_ID:
        # The executor enforces the timeout itself and always records the attempt; an outer
        # wait_for could cancel it between running the handler and writing the row.
        if sm is None:
            return Outcome(ok=False, error_code="not_configured")
        try:
            return await run_plugin_step(claim, sm, settings)
        except Exception:  # never the message; the worker logs the class name only
            # FINAL: only the executor's own retry-eligible result may produce the transient
            # codes (it knows whether the plugin is retry-eligible and idempotent). Retrying
            # an unexplained failure here would orphan one execution row per attempt.
            return Outcome(ok=False, error_code=_FINAL_CODES[ErrorClass.internal_error])
    try:
        output = await asyncio.wait_for(_dispatch(claim, freefall), timeout=claim.timeout_seconds)
    except TimeoutError:
        return Outcome(ok=False, error_code="timeout", timed_out=True)
    except StepFailure as exc:
        return Outcome(ok=False, error_code=exc.code)
    except Exception:  # never store the message; the worker logs the class name only
        return Outcome(ok=False, error_code="upstream_error")
    return Outcome(ok=True, output=output)


async def _dispatch(claim: Claim, freefall: FreefallClient | None) -> dict[str, Any]:
    if claim.agent_id == "freefall":
        return await _call_freefall(claim, freefall)
    raise StepFailure("unknown_action")


# --- plugin steps (Phase 2) -------------------------------------------------------------------

# ErrorClass -> orch step code. Only retry-eligible timeouts/internal errors become the
# transient codes tasks.should_retry() knows; everything else is a final `plugin_*` code.
_FINAL_CODES: dict[ErrorClass, str] = {c: f"plugin_{c.value}"[:64] for c in ErrorClass}


def orch_code(result: ExecutionResult) -> tuple[str, bool]:
    """(step error code, timed_out) for a failed/refused execution."""
    cls = result.error_class or ErrorClass.internal_error
    if result.retry_eligible and cls is ErrorClass.timeout:
        return "timeout", True
    if result.retry_eligible and cls is ErrorClass.internal_error:
        return "upstream_error", False
    return _FINAL_CODES[cls], False


def plugin_outcome(result: ExecutionResult, *, summary_bytes: int) -> Outcome:
    """The orch view of an execution: a bounded summary (the step output cap is 8 KB)."""
    if result.status == "succeeded":
        return Outcome(
            ok=True,
            output={
                "execution_id": str(result.execution_id),
                "status": result.status,
                "output_digest": result.output_digest,
                "artifact_refs": result.artifact_refs[:20],
                "python_only": result.python_only,
                "replayed": result.replayed,
                "summary": bounded_preview(result.output or {}, min(summary_bytes, 4096)),
            },
            execution_id=result.execution_id,
            execution_status=result.status,
            duration_ms=result.duration_ms,
        )
    code, timed_out = orch_code(result)
    return Outcome(
        ok=False,
        error_code=code,
        timed_out=timed_out,
        execution_id=result.execution_id,
        execution_status=result.status,
        duration_ms=result.duration_ms,
    )


def _finished_detail(row: PluginExecution, claim: Claim, cap: int) -> dict[str, Any]:
    detail = {
        "step": claim.ordinal,
        "execution_id": str(row.id),
        "status": row.status,
        "duration_ms": row.duration_ms,
        "error_class": row.error_class,
        "error_code": row.error_code,
        "retry_count": max(claim.attempt - 1, 0),
        "output_digest": row.output_digest,
        "artifact_refs": list(row.artifact_refs or [])[:20],
        "ai_calls": row.ai_calls,
        "python_only": row.python_only,
        # Phase 3 accounting (workstream F): measured values only.
        **exec_trace.accounting(row),
    }
    return bounded_preview(detail, cap)


async def _derived_events(
    db: AsyncSession,
    task_id: uuid.UUID,
    actor: str,
    step_id: uuid.UUID,
    step: Any,
    row: PluginExecution,
    events: list[tuple[str, dict[str, Any]]],
    correlation_id: uuid.UUID | None,
) -> None:
    """Section 7 events implied by the execution row (sandbox_started / sandbox_finished /
    isolation_refused / policy_violation), in the executor's transaction (workstream F)."""
    for event, detail in events:
        await task_store.record_event(
            db,
            task_id,
            actor,
            event,
            step_id=step_id,
            detail={"step": step, "execution_id": str(row.id), **detail},
            correlation_id=correlation_id,
            execution_id=row.id,
            plugin_id=row.plugin_id,
            plugin_version=row.plugin_version,
            status=row.status,
        )


async def _resolve_step_refs(
    sm: async_sessionmaker[AsyncSession], claim: Claim, refs: dict[str, str]
) -> dict[str, str]:
    """`step:<ordinal>[.path]` -> `exec:<execution id of that step>[.path]`. A step that did not
    produce an execution is left unresolvable (the executor refuses it)."""
    out: dict[str, str] = {}
    async with sm() as db:
        for name, ref in refs.items():
            m = task_store.STEP_REF_RE.match(ref)
            if m is None:
                out[name] = ref
                continue
            step = await db.scalar(
                select(OrchStep).where(
                    OrchStep.task_id == claim.task_id, OrchStep.ordinal == int(m.group("ordinal"))
                )
            )
            exec_id = (step.output or {}).get("execution_id") if step is not None else None
            if step is None or step.status != "succeeded" or not exec_id:
                out[name] = "unresolved:" + ref
                continue
            path = m.group("path")
            out[name] = f"exec:{exec_id}" + (f".{path}" if path else "")
    return out


async def _owner_permission(
    sm: async_sessionmaker[AsyncSession], owner_user_id: uuid.UUID
) -> PermissionContext:
    from app.models.auth import Role, User

    async with sm() as db:
        role = await db.scalar(
            select(Role.name).join(User, User.role_id == Role.id).where(User.id == owner_user_id)
        )
    role_name = role or "user"
    return PermissionContext(
        user_id=owner_user_id, role=role_name, scopes=scopes_for_role(role_name)
    )


async def _finished_event_exists(
    sm: async_sessionmaker[AsyncSession], claim: Claim, result: ExecutionResult
) -> bool:
    if result.replayed:
        return False  # a replay is traced as such on this step
    async with sm() as db:
        found = await db.scalar(
            select(OrchEvent.id)
            .where(
                OrchEvent.task_id == claim.task_id,
                OrchEvent.execution_id == result.execution_id,
                OrchEvent.event == "plugin_execution_finished",
            )
            .limit(1)
        )
    return found is not None


async def run_plugin_step(
    claim: Claim, sm: async_sessionmaker[AsyncSession], settings: Settings | None
) -> Outcome:
    from app.plugins.executor import Hooks, execute  # local: executor -> models only

    assert claim.plugin_id and claim.plugin_version
    cap = settings.PLUGINS_MAX_EVENT_DETAIL_BYTES if settings else 2048
    body = task_store.PluginStepInput.model_validate(claim.input)
    refs = await _resolve_step_refs(sm, claim, body.input_refs)
    permission = await _owner_permission(sm, claim.owner_user_id)
    correlation_id = claim.correlation_id or claim.task_id
    actor = f"worker:{claim.worker_id}"
    finished_written = False

    async def started(db: AsyncSession, row: PluginExecution) -> None:
        detail: dict[str, Any] = {
            "step": claim.ordinal,
            "attempt": claim.attempt,
            "execution_id": str(row.id),
        }
        lifecycle = await db.scalar(
            select(PluginVersion.lifecycle).where(
                PluginVersion.plugin_id == row.plugin_id,
                PluginVersion.version == row.plugin_version,
            )
        )
        if lifecycle == "deprecated":  # executable, with a warning on the trace
            detail["warning"] = "plugin_version_deprecated"
        await task_store.record_event(
            db,
            claim.task_id,
            actor,
            "plugin_execution_started",
            step_id=claim.step_id,
            detail=detail,
            correlation_id=claim.correlation_id,
            execution_id=row.id,
            plugin_id=row.plugin_id,
            plugin_version=row.plugin_version,
            status="running",
        )
        await _derived_events(
            db, claim.task_id, actor, claim.step_id, claim.ordinal, row,
            exec_trace.started_events(row), claim.correlation_id,
        )  # fmt: skip

    async def finished(db: AsyncSession, row: PluginExecution) -> None:
        nonlocal finished_written
        await task_store.record_event(
            db,
            claim.task_id,
            actor,
            "plugin_execution_finished",
            step_id=claim.step_id,
            detail=_finished_detail(row, claim, cap),
            correlation_id=claim.correlation_id,
            execution_id=row.id,
            plugin_id=row.plugin_id,
            plugin_version=row.plugin_version,
            status=row.status,
            duration_ms=row.duration_ms,
        )
        await _derived_events(
            db, claim.task_id, actor, claim.step_id, claim.ordinal, row,
            exec_trace.finished_events(row), claim.correlation_id,
        )  # fmt: skip
        finished_written = True

    request = ExecutionRequest(
        correlation_id=correlation_id,
        workflow_id=claim.workflow_id,
        workflow_version=claim.workflow_version,
        run_id=claim.task_id,
        step_id=claim.step_id,
        plugin_id=claim.plugin_id,
        plugin_version=claim.plugin_version,
        inputs=body.inputs,
        input_refs=refs,
        config=body.config,
        permission=permission,
        # One key per step attempt: a retry is a new execution, a re-dispatch of the same
        # attempt (crash between run and finish) replays the recorded one.
        idempotency_key=f"orch-{claim.step_id}-a{claim.attempt}",
        timeout_seconds=claim.timeout_seconds,
        attempt=min(claim.attempt, 10),
    )
    with trace.bind(
        trace.TraceContext(
            correlation_id=correlation_id,
            workflow_id=claim.workflow_id,
            workflow_version=claim.workflow_version,
            run_id=claim.task_id,
            step_id=claim.step_id,
            plugin_id=claim.plugin_id,
            plugin_version=claim.plugin_version,
            agent_id="plugins",
            retry_count=max(claim.attempt - 1, 0),
        )
    ):
        result = await execute(
            sm, request, settings=settings, hooks=Hooks(started=started, finished=finished)
        )
    if not finished_written and not await _finished_event_exists(sm, claim, result):
        # Replay or a refusal with no execution row: still leave the trace event. (A late
        # finish of an execution recovery already closed has its event: no second one.)
        async with sm() as db:
            await task_store.record_event(
                db,
                claim.task_id,
                actor,
                "plugin_execution_finished",
                step_id=claim.step_id,
                detail=bounded_preview(
                    {
                        "step": claim.ordinal,
                        "execution_id": str(result.execution_id),
                        "status": result.status,
                        "error_code": result.error_code,
                        "replayed": result.replayed,
                        "retry_count": max(claim.attempt - 1, 0),
                        "output_digest": result.output_digest,
                    },
                    cap,
                ),
                correlation_id=claim.correlation_id,
                execution_id=result.execution_id if result.replayed else None,
                plugin_id=claim.plugin_id,
                plugin_version=claim.plugin_version,
                status=result.status,
                duration_ms=result.duration_ms,
            )
            await db.commit()
    return plugin_outcome(result, summary_bytes=cap)


# --- graph steps (Phase 3, app/orchestrator/graph_store.py) ------------------------------------

# How long a cancelled step's execution may take to stop by itself (the executor honours
# Hooks.cancelled; a sandbox kills its container) before the engine abandons the wait.
CANCEL_GRACE_SECONDS = 5.0
UNRESOLVED = "unresolved:"


def graph_outcome_from_result(
    result: ExecutionResult, *, summary_bytes: int, idempotent: bool | None = None
) -> GraphOutcome:
    """The engine's view of one execution (summary output, error code mapping as Phase 2).

    A timeout of a NON-idempotent plugin is an unknown outcome (the abandoned work may still
    act), whatever its retry eligibility: it maps to `timeout` + timed_out, which the retry
    rules turn into `outcome_unknown` -> the step becomes `uncertain`."""
    base = plugin_outcome(result, summary_bytes=summary_bytes)
    cpu = (result.resource or {}).get("cpu_ms")
    code, timed_out = base.error_code, base.timed_out
    if idempotent is False and result.error_class is ErrorClass.timeout:
        code, timed_out = "timeout", True
    return GraphOutcome(
        ok=base.ok,
        output=base.output,
        error_code=code,
        timed_out=timed_out,
        execution_id=base.execution_id,
        execution_status=base.execution_status,
        duration_ms=base.duration_ms,
        cancelled=result.status == "cancelled",
        cpu_ms=int(cpu) if isinstance(cpu, int | float) else None,
        ai_calls=len(result.ai_usage_ids),
    )


async def _graph_ref(db: AsyncSession, steps: list[OrchStep], ref: str) -> tuple[str | None, Any]:
    """`step:<key>[.path]` -> (exec ref, None) for a plugin step, (None, literal list) for a
    foreach step (fan-in of its children), or (unresolved marker, None)."""
    from app.workflows.conditions import MISSING
    from app.workflows.definition import GRAPH_REF_RE

    if ref.startswith("exec:"):
        return ref, None
    m = GRAPH_REF_RE.match(ref)
    if m is None:
        return UNRESOLVED + ref[:100], None
    key, path = m.group("key"), m.group("path")
    step = next((s for s in steps if s.step_key == key and s.parent_step_id is None), None)
    if step is None or step.status != "succeeded":
        return UNRESOLVED + ref[:100], None
    if step.foreach is not None:
        value = await graph_store.step_value(db, steps, key, path)
        return (UNRESOLVED + ref[:100], None) if value is MISSING else (None, value)
    exec_id = (step.output or {}).get("execution_id")
    if not exec_id:
        return UNRESOLVED + ref[:100], None
    return f"exec:{exec_id}" + (f".{path}" if path else ""), None


async def resolve_graph_inputs(
    sm: async_sessionmaker[AsyncSession], claim: GraphClaim
) -> tuple[dict[str, Any], dict[str, str]]:
    """Literal inputs and `exec:` refs for one graph step. Refs are by step key; `$first`
    picks the first ancestor ref that succeeded (an optional branch's output)."""
    body = claim.input or {}
    inputs: dict[str, Any] = {}
    refs: dict[str, str] = {}
    async with sm() as db:
        steps = list(await db.scalars(select(OrchStep).where(OrchStep.task_id == claim.task_id)))
        for name, ref in (body.get("input_refs") or {}).items():
            exec_ref, literal = await _graph_ref(db, steps, str(ref))
            if exec_ref is not None:
                refs[name] = exec_ref
            else:
                inputs[name] = literal
        for name, value in (body.get("inputs") or {}).items():
            if isinstance(value, dict) and set(value) == {"$first"}:
                chosen: tuple[str | None, Any] = (UNRESOLVED + "first", None)
                for ref in value["$first"]:
                    exec_ref, literal = await _graph_ref(db, steps, str(ref))
                    if exec_ref is None or not exec_ref.startswith(UNRESOLVED):
                        chosen = (exec_ref, literal)
                        break
                if chosen[0] is not None:
                    refs[name] = chosen[0]
                else:
                    inputs[name] = chosen[1]
                continue
            inputs[name] = value
    return inputs, refs


async def _abandon_cancelled(
    sm: async_sessionmaker[AsyncSession], claim: GraphClaim, execution_id: uuid.UUID
) -> None:
    """Close an execution whose in-process wait was abandoned on cancellation (the thread
    cannot be killed; its late result is discarded by the executor's guarded finish)."""
    from datetime import UTC, datetime

    from sqlalchemy import update

    now = datetime.now(UTC)
    async with sm() as db:
        row = await db.get(PluginExecution, execution_id, with_for_update=True)
        if row is not None and row.status == "running":
            await db.execute(
                update(PluginExecution)
                .where(PluginExecution.id == execution_id, PluginExecution.status == "running")
                .values(
                    status="cancelled",
                    error_class=ErrorClass.cancelled.value,
                    error_code="step_cancelled",
                    error_message="the step was cancelled while it ran",
                    retry_eligible=False,
                    finished_at=now,
                    duration_ms=int((now - row.started_at).total_seconds() * 1000),
                )
            )
            await task_store.record_event(
                db,
                claim.task_id,
                f"worker:{claim.worker_id}",
                "plugin_execution_finished",
                step_id=claim.step_id,
                detail={
                    "step": claim.step_key,
                    "execution_id": str(execution_id),
                    "status": "cancelled",
                    "code": "step_cancelled",
                    "fence": claim.fence,
                },
                correlation_id=claim.correlation_id,
                execution_id=execution_id,
                plugin_id=claim.plugin_id,
                plugin_version=claim.plugin_version,
                status="cancelled",
            )
        await db.commit()


async def run_graph_step(
    claim: GraphClaim,
    sm: async_sessionmaker[AsyncSession],
    settings: Settings | None,
    *,
    cancelled: asyncio.Event | None = None,
) -> GraphOutcome:
    """Run one claimed graph step through the executor. Never raises.

    Binds the run's python-only scope (when `python_only`), the trace context and the step
    services (checkpoints, ledger) around the execution; `cancelled` (set by the worker on
    cancellation or lease loss) is handed to the executor as Hooks.cancelled."""
    try:
        return await _run_graph_step(claim, sm, settings, cancelled or asyncio.Event())
    except Exception:  # never the message
        return GraphOutcome(ok=False, error_code=_FINAL_CODES[ErrorClass.internal_error])


async def _run_graph_step(
    claim: GraphClaim,
    sm: async_sessionmaker[AsyncSession],
    settings: Settings | None,
    cancelled: asyncio.Event,
) -> GraphOutcome:
    import contextlib

    from app.ai.python_only import python_only_scope
    from app.orchestrator import graph_runtime
    from app.plugins.executor import Hooks, execute

    assert claim.plugin_id and claim.plugin_version
    cap = settings.PLUGINS_MAX_EVENT_DETAIL_BYTES if settings else 2048
    actor = f"worker:{claim.worker_id}"
    async with sm() as db:
        begin = await graph_store.ledger_begin_for_step(db, claim)
        await db.commit()
    if begin is not None and begin.decision == "reuse":
        exec_id = begin.result.get("execution_id")
        return GraphOutcome(
            ok=True,
            output=dict(begin.result),
            reused_side_effect=True,
            execution_id=uuid.UUID(str(exec_id)) if exec_id else None,
        )
    if begin is not None and begin.decision == "blocked":
        return GraphOutcome(ok=False, error_code="outcome_unknown", uncertain=True)

    inputs, refs = await resolve_graph_inputs(sm, claim)
    permission = await _owner_permission(sm, claim.owner_user_id)
    correlation_id = claim.correlation_id or claim.task_id
    finished_written = False

    # Dispatch gate (policy_hooks): revocation and the stop scope, on the worker's path.
    async with sm() as db:
        gate = await policy_hooks.dispatch_gate(
            db, claim, permission=permission, inputs=inputs, input_refs=refs, settings=settings
        )
        if not gate.allowed:
            detail: dict[str, Any] = {
                "step": claim.step_key,
                "fence": claim.fence,
                "codes": list(gate.refusals),
            }
            if gate.stop_scope is not None:
                detail["stop_scope"] = gate.stop_scope.reason
            await task_store.record_event(
                db,
                claim.task_id,
                actor,
                "dispatch_refused",
                step_id=claim.step_id,
                detail=detail,
                correlation_id=claim.correlation_id,
                plugin_id=claim.plugin_id,
                plugin_version=claim.plugin_version,
                status="refused",
            )
            await db.commit()
            return GraphOutcome(ok=False, error_code=gate.refusals[0])

    def stamp(row: PluginExecution) -> None:
        # Phase 3 execution columns the engine knows (inside the executor's own transaction).
        row.worker_id = row.worker_id or claim.worker_id[:64]
        row.fence = row.fence if row.fence is not None else claim.fence
        if row.queued_at is None and claim.ready_at is not None:
            row.queued_at = claim.ready_at
            row.queue_ms = max(0, int((row.started_at - claim.ready_at).total_seconds() * 1000))

    async def started(db: AsyncSession, row: PluginExecution) -> None:
        stamp(row)
        await task_store.record_event(
            db,
            claim.task_id,
            actor,
            "plugin_execution_started",
            step_id=claim.step_id,
            detail={
                "step": claim.step_key,
                "attempt": claim.attempt,
                "fence": claim.fence,
                "execution_id": str(row.id),
            },
            correlation_id=claim.correlation_id,
            execution_id=row.id,
            plugin_id=row.plugin_id,
            plugin_version=row.plugin_version,
            status="running",
        )
        await _derived_events(
            db, claim.task_id, actor, claim.step_id, claim.step_key, row,
            exec_trace.started_events(row), claim.correlation_id,
        )  # fmt: skip

    async def finished(db: AsyncSession, row: PluginExecution) -> None:
        nonlocal finished_written
        stamp(row)
        detail = _finished_detail(row, claim, cap)  # type: ignore[arg-type]  # same fields
        detail["step"] = claim.step_key
        await task_store.record_event(
            db,
            claim.task_id,
            actor,
            "plugin_execution_finished",
            step_id=claim.step_id,
            detail=detail,
            correlation_id=claim.correlation_id,
            execution_id=row.id,
            plugin_id=row.plugin_id,
            plugin_version=row.plugin_version,
            status=row.status,
            duration_ms=row.duration_ms,
        )
        await _derived_events(
            db, claim.task_id, actor, claim.step_id, claim.step_key, row,
            exec_trace.finished_events(row), claim.correlation_id,
        )  # fmt: skip
        finished_written = True

    request = ExecutionRequest(
        correlation_id=correlation_id,
        workflow_id=claim.workflow_id,
        workflow_version=claim.workflow_version,
        run_id=claim.task_id,
        step_id=claim.step_id,
        plugin_id=claim.plugin_id,
        plugin_version=claim.plugin_version,
        inputs=inputs,
        input_refs=refs,
        config=dict((claim.input or {}).get("config") or {}),
        permission=permission,
        idempotency_key=graph_store.exec_idempotency_key(claim.step_id, claim.fence),
        timeout_seconds=claim.timeout_seconds,
        attempt=min(max(claim.attempt, 1), 10),
        worker_id=claim.worker_id[:64],
        fence=claim.fence,
        queued_at=claim.ready_at,
        python_only=claim.python_only,
    )
    services = graph_runtime.StepServices(claim, sm, asyncio.get_running_loop())
    hooks = Hooks(started=started, finished=finished, cancelled=cancelled)

    async def go() -> ExecutionResult:
        scope = (
            python_only_scope(
                run_id=str(claim.task_id),
                step_id=str(claim.step_id),
                plugin_ref=f"{claim.plugin_id}@{claim.plugin_version}",
            )
            if claim.python_only
            else contextlib.nullcontext()
        )
        with (
            trace.bind(
                trace.TraceContext(
                    correlation_id=correlation_id,
                    workflow_id=claim.workflow_id,
                    workflow_version=claim.workflow_version,
                    run_id=claim.task_id,
                    step_id=claim.step_id,
                    plugin_id=claim.plugin_id,
                    plugin_version=claim.plugin_version,
                    agent_id="plugins",
                    retry_count=max(claim.attempt - 1, 0),
                )
            ),
            graph_runtime.bind(services),
            scope,
        ):
            return await execute(sm, request, settings=settings, hooks=hooks)

    work = asyncio.ensure_future(go())
    stop = asyncio.ensure_future(cancelled.wait())
    try:
        done, _ = await asyncio.wait({work, stop}, return_when=asyncio.FIRST_COMPLETED)
        if work not in done:
            try:
                result = await asyncio.wait_for(asyncio.shield(work), CANCEL_GRACE_SECONDS)
            except TimeoutError:
                work.cancel()
                with contextlib.suppress(BaseException):
                    await work
                await _abandon_cancelled(sm, claim, request.execution_id)
                return GraphOutcome(
                    ok=False,
                    error_code="cancelled",
                    cancelled=True,
                    execution_id=request.execution_id,
                    execution_status="cancelled",
                )
        else:
            result = work.result()
    finally:
        stop.cancel()

    if not finished_written and not result.replayed:
        async with sm() as db:
            exists = await db.scalar(
                select(OrchEvent.id)
                .where(
                    OrchEvent.task_id == claim.task_id,
                    OrchEvent.execution_id == result.execution_id,
                    OrchEvent.event == "plugin_execution_finished",
                )
                .limit(1)
            )
            if exists is None:
                await task_store.record_event(
                    db,
                    claim.task_id,
                    actor,
                    "plugin_execution_finished",
                    step_id=claim.step_id,
                    detail=bounded_preview(
                        {
                            "step": claim.step_key,
                            "execution_id": str(result.execution_id),
                            "status": result.status,
                            "error_code": result.error_code,
                            "fence": claim.fence,
                        },
                        cap,
                    ),
                    correlation_id=claim.correlation_id,
                    plugin_id=claim.plugin_id,
                    plugin_version=claim.plugin_version,
                    status=result.status,
                    duration_ms=result.duration_ms,
                )
                await db.commit()

    outcome = graph_outcome_from_result(result, summary_bytes=cap, idempotent=claim.idempotent)
    if services.violations:
        return replace(outcome, ok=False, output=None, policy_violation="python_only_model_call")
    if result.error_code == "side_effect_uncertain":
        return replace(outcome, ok=False, uncertain=True, error_code="outcome_unknown")
    if not outcome.ok and (cancelled.is_set() or services.lease_lost):
        return replace(outcome, cancelled=True, error_code="cancelled")
    return outcome
