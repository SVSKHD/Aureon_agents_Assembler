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
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.models.orch import OrchEvent, OrchStep
from app.models.plugins import PluginExecution, PluginVersion
from app.orchestrator import task_store
from app.orchestrator.freefall.client import FreefallClient, FreefallError
from app.orchestrator.scopes import scopes_for_role
from app.orchestrator.task_store import Claim, Outcome
from app.plugins import context as trace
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
    }
    return bounded_preview(detail, cap)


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
