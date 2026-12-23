"""Persistent task store: create, claim, finish, recover, cancel (docs/45).

Every public function takes an open AsyncSession and leaves committing to the caller, so one
transition is one transaction. The worker (app/workers/orchestrator.py) and the API both use
these functions; neither writes task rows directly.

Concurrency:
* A worker claims a task by flipping it from `queued` to `running` with a lease, in a single
  conditional UPDATE. Two workers cannot both claim it.
* The per-owner running cap is enforced under a row lock on the owner (core.users), so two
  workers cannot both see room under the cap for the same owner.
* Finishing a step checks that the lease is still ours. A lease that expired and was taken
  over is not written over.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.auth import User
from app.models.orch import OrchEvent, OrchStep, OrchTask
from app.orchestrator import tasks as rules
from app.orchestrator.actions import ACTIONS, validate_input
from app.plugins import catalogue as plugin_catalogue
from app.plugins import registry as plugin_registry
from app.plugins.contract import PermissionContext
from app.services.approvals import (
    REGISTRY,
    ApprovalGate,
    ExecContext,
    ExecutorSpec,
)
from app.services.audit import ClientInfo

APPROVAL_KIND = "orch.step"
# Steps with this agent id run a registered plugin version through app/plugins/executor.py;
# their action is "plugin:<plugin_id>@<MAJOR.MINOR.PATCH>" (exact pin, Phase 2).
PLUGIN_AGENT_ID = "plugins"
PLUGIN_ACTION_PREFIX = "plugin:"
MAX_OUTPUT_BYTES = 8192
# A step's timeout must end before the lease does, or the lease could be taken while the step
# is still running and its outcome would be lost.
LEASE_MARGIN_SECONDS = 15


class TaskError(Exception):
    """A task request that cannot proceed. `status` is the HTTP status to answer with."""

    def __init__(self, status: int, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.status = status
        self.code = code
        self.message = message or code


class StepIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    agent_id: str = Field(min_length=1, max_length=64)
    action: str = Field(min_length=1, max_length=100)
    input: dict[str, Any] = Field(default_factory=dict)
    timeout_seconds: int = Field(default=60, ge=1, le=900)
    max_attempts: int = Field(default=1, ge=1, le=5)
    retry_backoff_seconds: int = Field(default=30, ge=0, le=3600)


class TaskIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    trigger: Literal["now", "at"] = "now"
    run_at: datetime | None = None
    steps: list[StepIn] = Field(min_length=1)

    @model_validator(mode="after")
    def _trigger_matches_run_at(self) -> TaskIn:
        if self.trigger == "at" and self.run_at is None:
            raise ValueError("run_at is required when trigger is 'at'")
        if self.trigger == "now" and self.run_at is not None:
            raise ValueError("run_at is only allowed when trigger is 'at'")
        return self


class PluginStepInput(BaseModel):
    """The input of a plugin step: literal inputs, references and the plugin config.
    `input_refs` values are `exec:<uuid>[.path]` (an earlier execution of this run) or
    `step:<ordinal>[.path]` (an earlier plugin step of this task, resolved at run time)."""

    model_config = ConfigDict(extra="forbid")

    inputs: dict[str, Any] = Field(default_factory=dict)
    input_refs: dict[str, str] = Field(default_factory=dict, max_length=32)
    config: dict[str, Any] = Field(default_factory=dict)


STEP_REF_RE = re.compile(
    r"^step:(?P<ordinal>[1-9][0-9]?)(?:\.(?P<path>[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+){0,7}))?$"
)
REF_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


async def _prepare_plugin_step(
    db: AsyncSession,
    st: StepIn,
    ordinal: int,
    *,
    owner_user_id: uuid.UUID,
    scopes: frozenset[str],
    plugin_ordinals: set[int],
) -> dict[str, Any]:
    """Validate a plugin step at creation: exact version registered and eligible for this
    owner, refs well-formed and pointing only backwards, config valid for the plugin."""
    from app.plugins.executor import REF_RE  # local: keeps the import graph one-way

    if not st.action.startswith(PLUGIN_ACTION_PREFIX):
        raise TaskError(
            422, "unknown_action", f"step {ordinal}: plugin steps run plugin:<id>@<x.y.z>"
        )
    try:
        plugin_id, version = plugin_registry.parse_ref(st.action[len(PLUGIN_ACTION_PREFIX) :])
    except plugin_registry.RegistryError as exc:
        raise TaskError(422, exc.code, f"step {ordinal}: {exc.message}") from exc
    row = await plugin_registry.get_version(db, plugin_id, version)
    if row is None:
        raise TaskError(422, "unknown_plugin_version", f"step {ordinal}: not registered")
    reasons = plugin_registry.check_eligible(
        row, PermissionContext(user_id=owner_user_id, scopes=scopes)
    )
    if reasons == ["permission_denied"]:
        raise TaskError(403, "scope_not_allowed", f"step {ordinal}: missing scope for plugin")
    if reasons:
        raise TaskError(422, "plugin_not_eligible", f"step {ordinal}: {', '.join(reasons)}")
    try:
        body = PluginStepInput.model_validate(st.input)
    except ValidationError as exc:
        raise TaskError(
            422, "invalid_step_input", f"step {ordinal}: {len(exc.errors())} problem(s)"
        ) from exc
    if set(body.inputs) & set(body.input_refs):
        raise TaskError(422, "invalid_step_input", f"step {ordinal}: input and ref share a name")
    for name, ref in body.input_refs.items():
        if not REF_NAME_RE.match(name):
            raise TaskError(422, "invalid_step_input", f"step {ordinal}: bad ref name")
        m = STEP_REF_RE.match(ref)
        if m is not None:
            target = int(m.group("ordinal"))
            if target >= ordinal or target not in plugin_ordinals:
                raise TaskError(
                    422, "invalid_step_input", f"step {ordinal}: refs point to earlier plugin steps"
                )
        elif not REF_RE.match(ref):
            raise TaskError(422, "invalid_step_input", f"step {ordinal}: malformed ref")
    spec = plugin_catalogue.current().get(plugin_id, version)
    if spec is not None:
        try:
            spec.config_model.model_validate(body.config)
        except ValidationError as exc:
            raise TaskError(
                422,
                "invalid_step_input",
                f"step {ordinal}: config has {len(exc.errors())} problem(s)",
            ) from exc
    return {
        "input": body.model_dump(),
        "idempotent": row.idempotent,
        "approval_required": row.approval_required,
        "plugin_id": plugin_id,
        "plugin_version": version,
        "plugin_timeout_seconds": row.timeout_seconds,
    }


@dataclass(frozen=True, slots=True)
class Claim:
    """Everything the runner needs for one step, copied out of the ORM before the call."""

    task_id: uuid.UUID
    owner_user_id: uuid.UUID
    step_id: uuid.UUID
    ordinal: int
    worker_id: str
    action: str
    agent_id: str
    input: dict[str, Any]
    idempotent: bool
    attempt: int
    max_attempts: int
    timeout_seconds: int
    retry_backoff_seconds: int
    # Phase 2 trace fields (None for tasks created before migration 0042 / non-plugin steps).
    correlation_id: uuid.UUID | None = None
    workflow_id: str | None = None
    workflow_version: int | None = None
    plugin_id: str | None = None
    plugin_version: str | None = None


@dataclass(frozen=True, slots=True)
class Outcome:
    ok: bool
    output: dict[str, Any] | None = None
    error_code: str | None = None
    timed_out: bool = False
    # Plugin steps: the plugins.executions row this outcome came from.
    execution_id: uuid.UUID | None = None
    execution_status: str | None = None
    duration_ms: int | None = None


def _now() -> datetime:
    return datetime.now(UTC)


def _actor_label(actor: str) -> str:
    return actor[:64]


async def _event(
    db: AsyncSession,
    task_id: uuid.UUID,
    actor: str,
    event: str,
    *,
    step_id: uuid.UUID | None = None,
    detail: dict[str, Any] | None = None,
    correlation_id: uuid.UUID | None = None,
    execution_id: uuid.UUID | None = None,
    plugin_id: str | None = None,
    plugin_version: str | None = None,
    status: str | None = None,
    duration_ms: int | None = None,
    parent_event_uuid: uuid.UUID | None = None,
) -> OrchEvent:
    """The single orch event writer. Trace fields are optional, so every pre-Phase-2 caller
    works unchanged: the correlation id defaults to the task's, and the parent is the previous
    event of the same step (or, for task-level events, of the task)."""
    if correlation_id is None:
        task = await db.get(OrchTask, task_id)
        correlation_id = task.correlation_id if task is not None else None
    if parent_event_uuid is None:
        prev = select(OrchEvent.event_uuid).where(OrchEvent.task_id == task_id)
        if step_id is not None:
            prev = prev.where(OrchEvent.step_id == step_id)
        parent_event_uuid = await db.scalar(prev.order_by(OrchEvent.id.desc()).limit(1))
        if parent_event_uuid is None and step_id is not None:
            parent_event_uuid = await db.scalar(
                select(OrchEvent.event_uuid)
                .where(OrchEvent.task_id == task_id)
                .order_by(OrchEvent.id.desc())
                .limit(1)
            )
    ev = OrchEvent(
        task_id=task_id,
        step_id=step_id,
        event=event[:40],
        actor=_actor_label(actor),
        detail=detail or {},
        event_uuid=uuid.uuid4(),
        parent_event_uuid=parent_event_uuid,
        correlation_id=correlation_id,
        execution_id=execution_id,
        plugin_id=plugin_id,
        plugin_version=plugin_version,
        status=status[:24] if status else None,
        duration_ms=duration_ms,
    )
    db.add(ev)
    await db.flush()
    return ev


record_event = _event  # public name for the plugin bridge (app/orchestrator/task_runner.py)


def _digest(
    title: str,
    trigger: str,
    run_at: datetime | None,
    steps: list[dict[str, Any]],
    workflow: str | None = None,
) -> str:
    body: dict[str, Any] = {
        "title": title,
        "trigger": trigger,
        "run_at": run_at.isoformat() if run_at else None,
        "steps": steps,
    }
    if workflow is not None:  # only workflow runs: ad-hoc digests stay as they were
        body["workflow"] = workflow
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


def _artifact(task: OrchTask, step: OrchStep) -> dict[str, Any]:
    """What the approver is shown. Stored with the approval, so any later change is caught."""
    return {
        "task_id": str(task.id),
        "title": task.title,
        "step": step.ordinal,
        "step_name": step.name,
        "agent_id": step.agent_id,
        "action": step.action,
        "input": step.input,
    }


# --- create / read ----------------------------------------------------------------------------


async def create_task(
    db: AsyncSession,
    *,
    owner_user_id: uuid.UUID,
    actor: str,
    body: TaskIn,
    idempotency_key: str,
    scopes: frozenset[str],
    settings: Settings,
    now: datetime | None = None,
    workflow_id: str | None = None,
    workflow_version: int | None = None,
    correlation_id: uuid.UUID | None = None,
) -> tuple[OrchTask, bool]:
    """Create a task. Returns (task, created). A repeat with the same key and body returns the
    existing task (created=False). The same key with a different body is a conflict.

    Plugin steps (agent_id "plugins") pin an exact registered version; see
    `_prepare_plugin_step`. Every new task gets a correlation id (trace root).
    """
    now = now or _now()
    if len(body.steps) > settings.ORCH_TASK_MAX_STEPS:
        raise TaskError(422, "too_many_steps", f"at most {settings.ORCH_TASK_MAX_STEPS} steps")
    max_timeout = settings.ORCH_TASK_LEASE_SECONDS - LEASE_MARGIN_SECONDS

    prepared: list[dict[str, Any]] = []
    plugin_ordinals: set[int] = set()
    for ordinal, st in enumerate(body.steps, start=1):
        if st.agent_id == PLUGIN_AGENT_ID:
            # Only a timeout the caller asked for can exceed the lease; a plugin's own declared
            # limit (up to 900 s by contract) is clamped, so it never makes a plugin unusable.
            explicit = "timeout_seconds" in st.model_fields_set
            if explicit and st.timeout_seconds > max_timeout:
                raise TaskError(
                    422, "timeout_exceeds_lease", f"step {ordinal}: timeout is too long"
                )
            plugin = await _prepare_plugin_step(
                db,
                st,
                ordinal,
                owner_user_id=owner_user_id,
                scopes=scopes,
                plugin_ordinals=plugin_ordinals,
            )
            plugin_ordinals.add(ordinal)
            prepared.append(
                {
                    "ordinal": ordinal,
                    "name": st.name,
                    "agent_id": st.agent_id,
                    "action": st.action,
                    "max_attempts": st.max_attempts,
                    "retry_backoff_seconds": st.retry_backoff_seconds,
                    **plugin,
                    # effective = min(asked or the plugin's limit, the plugin's limit, lease cap)
                    "timeout_seconds": min(
                        st.timeout_seconds if explicit else plugin["plugin_timeout_seconds"],
                        plugin["plugin_timeout_seconds"],
                        max_timeout,
                    ),
                }
            )
            continue
        spec = ACTIONS.get(st.action)
        if spec is None:
            raise TaskError(
                422, "unknown_action", f"step {ordinal}: action is not in the catalogue"
            )
        if spec.agent_id != st.agent_id:
            raise TaskError(
                422, "agent_mismatch", f"step {ordinal}: action belongs to another agent"
            )
        if not spec.scopes <= scopes:
            raise TaskError(403, "scope_not_allowed", f"step {ordinal}: missing scope for action")
        if st.timeout_seconds > max_timeout:
            raise TaskError(422, "timeout_exceeds_lease", f"step {ordinal}: timeout is too long")
        try:
            clean = validate_input(spec, st.input)
        except ValidationError as exc:
            raise TaskError(
                422, "invalid_step_input", f"step {ordinal}: {len(exc.errors())} problem(s)"
            ) from exc
        prepared.append(
            {
                "ordinal": ordinal,
                "name": st.name,
                "agent_id": st.agent_id,
                "action": st.action,
                "input": clean,
                "idempotent": spec.idempotent,
                "approval_required": spec.approval_required,
                "timeout_seconds": st.timeout_seconds,
                "max_attempts": st.max_attempts,
                "retry_backoff_seconds": st.retry_backoff_seconds,
            }
        )

    run_at = body.run_at
    if run_at is not None:
        if run_at.tzinfo is None:
            raise TaskError(422, "run_at_needs_timezone", "run_at must include a timezone")
        if run_at <= now:
            raise TaskError(422, "run_at_in_past", "run_at must be in the future")
    digest = _digest(
        body.title,
        body.trigger,
        run_at,
        [
            {
                k: p[k]
                for k in (
                    "name",
                    "agent_id",
                    "action",
                    "input",
                    "timeout_seconds",
                    "max_attempts",
                    "retry_backoff_seconds",
                )
            }
            for p in prepared
        ],
        workflow=f"{workflow_id}@{workflow_version}" if workflow_id else None,
    )

    existing = await db.scalar(
        select(OrchTask).where(
            OrchTask.owner_user_id == owner_user_id,
            OrchTask.idempotency_key == idempotency_key,
        )
    )
    if existing is not None:
        if existing.request_digest == digest:
            return existing, False
        raise TaskError(
            409, "idempotency_conflict", "this Idempotency-Key was used for another task"
        )

    task = OrchTask(
        owner_user_id=owner_user_id,
        created_by=owner_user_id,
        title=body.title,
        status="queued",
        trigger=body.trigger,
        run_at=run_at,
        next_run_at=run_at or now,
        paused=False,
        cancel_requested=False,
        idempotency_key=idempotency_key,
        request_digest=digest,
        created_at=now,
        updated_at=now,
        workflow_id=workflow_id,
        workflow_version=workflow_version,
        correlation_id=correlation_id or uuid.uuid4(),
    )
    db.add(task)
    await db.flush()
    for p in prepared:
        db.add(
            OrchStep(
                task_id=task.id,
                ordinal=p["ordinal"],
                name=p["name"],
                agent_id=p["agent_id"],
                action=p["action"],
                input=p["input"],
                idempotent=p["idempotent"],
                approval_required=p["approval_required"],
                approved=False,
                status="pending",
                attempt=0,
                max_attempts=p["max_attempts"],
                timeout_seconds=p["timeout_seconds"],
                retry_backoff_seconds=p["retry_backoff_seconds"],
                plugin_id=p.get("plugin_id"),
                plugin_version=p.get("plugin_version"),
            )
        )
    await db.flush()
    detail: dict[str, Any] = {"steps": len(prepared), "trigger": body.trigger}
    if workflow_id:
        detail["workflow"] = f"{workflow_id}@{workflow_version}"
    await _event(db, task.id, actor, "created", detail=detail, status="queued")
    return task, True


async def get_task(db: AsyncSession, task_id: uuid.UUID) -> OrchTask | None:
    return await db.get(OrchTask, task_id, populate_existing=True)


async def list_steps(db: AsyncSession, task_id: uuid.UUID) -> list[OrchStep]:
    rows = await db.scalars(
        select(OrchStep).where(OrchStep.task_id == task_id).order_by(OrchStep.ordinal)
    )
    return list(rows)


async def list_events(db: AsyncSession, task_id: uuid.UUID, limit: int = 200) -> list[OrchEvent]:
    rows = await db.scalars(
        select(OrchEvent)
        .where(OrchEvent.task_id == task_id)
        .order_by(OrchEvent.id.desc())
        .limit(limit)
    )
    return list(reversed(list(rows)))


async def list_tasks(
    db: AsyncSession, *, owner_user_id: uuid.UUID | None, limit: int = 50
) -> list[OrchTask]:
    stmt = select(OrchTask).order_by(OrchTask.created_at.desc()).limit(limit)
    if owner_user_id is not None:
        stmt = stmt.where(OrchTask.owner_user_id == owner_user_id)
    return list(await db.scalars(stmt))


# --- user controls ----------------------------------------------------------------------------


async def _locked(db: AsyncSession, task_id: uuid.UUID) -> OrchTask:
    task = await db.scalar(
        select(OrchTask)
        .where(OrchTask.id == task_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if task is None:
        raise TaskError(404, "not_found", "no such task")
    return task


async def _steps_locked(db: AsyncSession, task_id: uuid.UUID) -> list[OrchStep]:
    return list(
        await db.scalars(
            select(OrchStep)
            .where(OrchStep.task_id == task_id)
            .order_by(OrchStep.ordinal)
            .with_for_update()
        )
    )


async def _close_task(
    db: AsyncSession,
    task: OrchTask,
    steps: list[OrchStep],
    *,
    status: Literal["succeeded", "failed", "cancelled"],
    step_status: Literal["skipped", "cancelled"],
    now: datetime,
    actor: str,
    reason: str,
) -> None:
    """End a task: every step that has not succeeded gets `step_status`, the task gets `status`."""
    for step in steps:
        if step.status not in ("succeeded", "failed", "skipped", "cancelled"):
            step.status = step_status
            step.finished_at = now
    task.status = status
    task.lease_owner = None
    task.locked_until = None
    task.finished_at = now
    task.updated_at = now
    await _event(db, task.id, actor, status, detail={"reason": reason})


async def cancel_task(
    db: AsyncSession, task_id: uuid.UUID, *, actor: str, now: datetime | None = None
) -> OrchTask:
    """Cancel now if no step is running. A running step is asked to stop; the worker ends the
    task when the step returns. A finished task is returned unchanged.
    """
    now = now or _now()
    task = await _locked(db, task_id)
    if task.engine == "graph":  # Phase 3 graph hook: step-level cancellation
        from app.orchestrator import graph_store

        return await graph_store.cancel_run(db, task_id, actor=actor, now=now)
    if task.status in rules.TERMINAL_TASK:
        return task
    if task.status == "running":
        task.cancel_requested = True
        task.updated_at = now
        await _event(db, task.id, actor, "cancel_requested")
        return task
    steps = await _steps_locked(db, task.id)
    await _close_task(
        db,
        task,
        steps,
        status="cancelled",
        step_status="cancelled",
        now=now,
        actor=actor,
        reason="cancelled_by_user",
    )
    return task


async def pause_task(
    db: AsyncSession, task_id: uuid.UUID, *, actor: str, now: datetime | None = None
) -> OrchTask:
    now = now or _now()
    task = await _locked(db, task_id)
    if task.engine == "graph":  # Phase 3 graph hook
        from app.orchestrator import graph_store

        return await graph_store.pause_run(db, task_id, actor=actor, now=now)
    if task.status in rules.TERMINAL_TASK:
        raise TaskError(409, "task_finished", "a finished task cannot be paused")
    if not task.paused:
        task.paused = True
        task.updated_at = now
        await _event(db, task.id, actor, "paused")
    return task


async def resume_task(
    db: AsyncSession, task_id: uuid.UUID, *, actor: str, now: datetime | None = None
) -> OrchTask:
    now = now or _now()
    task = await _locked(db, task_id)
    if task.engine == "graph":  # Phase 3 graph hook
        from app.orchestrator import graph_store

        return await graph_store.resume_run(db, task_id, actor=actor, now=now)
    if task.status in rules.TERMINAL_TASK:
        raise TaskError(409, "task_finished", "a finished task cannot be resumed")
    if task.paused:
        task.paused = False
        task.updated_at = now
        if task.status == "queued":
            task.next_run_at = now
        await _event(db, task.id, actor, "resumed")
    return task


# --- worker: claim, finish, recover -----------------------------------------------------------


async def _current_step(db: AsyncSession, task_id: uuid.UUID) -> OrchStep | None:
    step: OrchStep | None = await db.scalar(
        select(OrchStep)
        .where(OrchStep.task_id == task_id, OrchStep.status.not_in(("succeeded", "skipped")))
        .order_by(OrchStep.ordinal)
        .limit(1)
    )
    return step


async def _prepare_step(
    db: AsyncSession,
    task: OrchTask,
    *,
    worker_id: str,
    gate: ApprovalGate,
    now: datetime,
) -> Claim | None:
    """Pick the step to run. Files its approval if it still needs one. Returns None if nothing
    can run now (the task is then awaiting approval or finished)."""
    step = await _current_step(db, task.id)
    if step is None:
        steps = await _steps_locked(db, task.id)
        await _close_task(
            db,
            task,
            steps,
            status="succeeded",
            step_status="skipped",
            now=now,
            actor=f"worker:{worker_id}",
            reason="all_steps_done",
        )
        return None

    if step.approval_required and not step.approved:
        req = await gate.request(
            APPROVAL_KIND,
            target=f"task:{task.id}:step:{step.ordinal}",
            payload={"task_id": str(task.id), "step_id": str(step.id)},
            artifact=_artifact(task, step),
            requested_by=task.owner_user_id,
            client=ClientInfo(),
            db=db,
            summary=f"{task.title}: step {step.ordinal} ({step.name})"[:500],
        )
        step.approval_request_id = req.id
        step.status = "awaiting_approval"
        task.status = "awaiting_approval"
        task.lease_owner = None
        task.locked_until = None
        task.updated_at = now
        await _event(
            db,
            task.id,
            f"worker:{worker_id}",
            "approval_requested",
            step_id=step.id,
            detail={"approval_id": str(req.id), "step": step.ordinal},
        )
        return None

    step.status = "running"
    step.attempt += 1
    step.started_at = now
    step.finished_at = None
    await _event(
        db,
        task.id,
        f"worker:{worker_id}",
        "step_started",
        step_id=step.id,
        detail={"step": step.ordinal, "attempt": step.attempt},
        plugin_id=step.plugin_id,
        plugin_version=step.plugin_version,
        status="running",
    )
    return _claim(task, step, worker_id)


def _claim(task: OrchTask, step: OrchStep, worker_id: str) -> Claim:
    return Claim(
        task_id=task.id,
        owner_user_id=task.owner_user_id,
        step_id=step.id,
        ordinal=step.ordinal,
        worker_id=worker_id,
        action=step.action,
        agent_id=step.agent_id,
        input=dict(step.input),
        idempotent=step.idempotent,
        attempt=step.attempt,
        max_attempts=step.max_attempts,
        timeout_seconds=step.timeout_seconds,
        retry_backoff_seconds=step.retry_backoff_seconds,
        correlation_id=task.correlation_id,
        workflow_id=task.workflow_id,
        workflow_version=task.workflow_version,
        plugin_id=step.plugin_id,
        plugin_version=step.plugin_version,
    )


async def claim_due(
    db: AsyncSession,
    *,
    worker_id: str,
    settings: Settings,
    gate: ApprovalGate,
    now: datetime | None = None,
) -> list[Claim]:
    """Lease up to ORCH_TASK_WORKER_CONCURRENCY due tasks and return their next runnable step.

    Honours pause, the per-owner cap and approval gates. Runs in one transaction.
    """
    now = now or _now()
    lease_until = now + timedelta(seconds=settings.ORCH_TASK_LEASE_SECONDS)
    candidates = (
        await db.execute(
            select(OrchTask.id, OrchTask.owner_user_id)
            .where(
                OrchTask.status == "queued",
                OrchTask.paused.is_(False),
                OrchTask.next_run_at <= now,
                # Phase 3: graph runs are advanced by graph_store.claim_ready_steps only.
                OrchTask.engine == "sequential",
            )
            .order_by(OrchTask.next_run_at, OrchTask.created_at)
            .limit(settings.ORCH_TASK_WORKER_CONCURRENCY * 4)
        )
    ).all()

    claims: list[Claim] = []
    for task_id, owner_id in candidates:
        if len(claims) >= settings.ORCH_TASK_WORKER_CONCURRENCY:
            break
        # Serialise claims for one owner, so the running count below is exact.
        await db.execute(select(User.id).where(User.id == owner_id).with_for_update())
        running = await db.scalar(
            select(func.count())
            .select_from(OrchTask)
            .where(
                OrchTask.owner_user_id == owner_id,
                OrchTask.status == "running",
                OrchTask.locked_until > now,
            )
        )
        # Phase 3: a graph run with a live step lease counts as one running task of its owner.
        running = (running or 0) + await _graph_running_tasks(db, owner_id, now)
        if (running or 0) >= settings.ORCH_TASK_MAX_RUNNING_PER_USER:
            continue
        won = await db.execute(
            update(OrchTask)
            .where(
                OrchTask.id == task_id,
                OrchTask.status == "queued",
                OrchTask.paused.is_(False),
            )
            .values(
                status="running",
                lease_owner=worker_id[:64],
                locked_until=lease_until,
                updated_at=now,
            )
            .returning(OrchTask.id)
        )
        if won.first() is None:
            continue
        task = await get_task(db, task_id)
        if task is None:
            continue
        claim = await _prepare_step(db, task, worker_id=worker_id, gate=gate, now=now)
        if claim is not None:
            claims.append(claim)
        else:
            # Not runnable now: release the lease so the task is not stuck in `running`.
            if task.status == "running":
                task.status = "queued"
                task.next_run_at = now
            task.lease_owner = None
            task.locked_until = None
    return claims


async def _graph_running_tasks(db: AsyncSession, owner_id: uuid.UUID, now: datetime) -> int:
    count = await db.scalar(
        select(func.count(func.distinct(OrchStep.task_id)))
        .select_from(OrchStep)
        .join(OrchTask, OrchTask.id == OrchStep.task_id)
        .where(
            OrchTask.owner_user_id == owner_id,
            OrchTask.engine == "graph",
            OrchStep.status == "running",
            OrchStep.lease_owner.is_not(None),
            OrchStep.locked_until > now,
        )
    )
    return int(count or 0)


def _bounded(output: dict[str, Any] | None) -> dict[str, Any]:
    if not output:
        return {}
    text = json.dumps(output, default=str)
    if len(text.encode()) > MAX_OUTPUT_BYTES:
        return {"truncated": True}
    loaded: dict[str, Any] = json.loads(text)
    return loaded


def _trace_fields(step: OrchStep, outcome: Outcome, status: str) -> dict[str, Any]:
    return {
        "execution_id": outcome.execution_id,
        "plugin_id": step.plugin_id,
        "plugin_version": step.plugin_version,
        "status": status,
        "duration_ms": outcome.duration_ms,
    }


async def finish_step(
    db: AsyncSession,
    claim: Claim,
    outcome: Outcome,
    *,
    settings: Settings,
    now: datetime | None = None,
    expected_owner: str | None = None,
) -> bool:
    """Record the result of one step. Returns False when the lease is no longer ours (nothing
    is written then). `expected_owner` defaults to the claim's worker; recovery passes the
    previous owner.
    """
    now = now or _now()
    owner = expected_owner or claim.worker_id
    task = await _locked(db, claim.task_id)
    if task.lease_owner != owner:
        await _event(
            db, task.id, f"worker:{claim.worker_id}", "lease_lost", detail={"step": claim.ordinal}
        )
        return False
    step = await db.get(OrchStep, claim.step_id, populate_existing=True)
    steps = await _steps_locked(db, task.id)
    if step is None:
        return False

    actor = f"worker:{claim.worker_id}"
    step.finished_at = now
    task.updated_at = now
    if outcome.ok:
        step.status = "succeeded"
        step.output = _bounded(outcome.output)
        step.error_code = None
        await _event(
            db,
            task.id,
            actor,
            "step_succeeded",
            step_id=step.id,
            detail={"step": step.ordinal},
            **_trace_fields(step, outcome, "succeeded"),
        )
        remaining = [s for s in steps if s.status not in ("succeeded", "skipped")]
        if task.cancel_requested:
            await _close_task(
                db,
                task,
                steps,
                status="cancelled",
                step_status="cancelled",
                now=now,
                actor=actor,
                reason="cancelled_by_user",
            )
        elif remaining:
            task.status = "queued"
            task.next_run_at = now
            task.lease_owner = None
            task.locked_until = None
        else:
            await _close_task(
                db,
                task,
                steps,
                status="succeeded",
                step_status="skipped",
                now=now,
                actor=actor,
                reason="all_steps_done",
            )
        return True

    code = rules.classify_error(
        outcome.error_code or "failed", idempotent=step.idempotent, timed_out=outcome.timed_out
    )
    step.error_code = code
    if not task.cancel_requested and rules.should_retry(
        idempotent=step.idempotent,
        error_code=code,
        attempts_started=step.attempt,
        max_attempts=step.max_attempts,
    ):
        delay = rules.retry_delay_seconds(
            step.attempt, step.retry_backoff_seconds, settings.ORCH_TASK_RETRY_CAP_SECONDS
        )
        step.status = "pending"
        task.status = "queued"
        task.next_run_at = now + timedelta(seconds=delay)
        task.lease_owner = None
        task.locked_until = None
        await _event(
            db,
            task.id,
            actor,
            "step_retry",
            step_id=step.id,
            detail={"step": step.ordinal, "code": code, "delay_seconds": delay},
            **_trace_fields(step, outcome, "retry"),
        )
        return True

    step.status = "failed"
    await _event(
        db,
        task.id,
        actor,
        "step_failed",
        step_id=step.id,
        detail={"step": step.ordinal, "code": code},
        **_trace_fields(step, outcome, "failed"),
    )
    if task.cancel_requested:
        await _close_task(
            db,
            task,
            steps,
            status="cancelled",
            step_status="cancelled",
            now=now,
            actor=actor,
            reason="cancelled_by_user",
        )
    else:
        await _close_task(
            db,
            task,
            steps,
            status="failed",
            step_status="skipped",
            now=now,
            actor=actor,
            reason=code,
        )
    return True


async def recover_expired(
    db: AsyncSession, *, settings: Settings, now: datetime | None = None
) -> int:
    """Take back tasks whose worker died mid-step. Returns how many were recovered.

    The step is treated as a timeout: an idempotent one is retried if it has attempts left, a
    non-idempotent one is failed with outcome_unknown, because the agent may have acted.
    """
    now = now or _now()
    expired = (
        await db.execute(
            select(OrchTask.id, OrchTask.lease_owner, OrchTask.owner_user_id)
            .where(
                OrchTask.status == "running",
                OrchTask.locked_until < now,
                OrchTask.engine == "sequential",  # graph runs: graph_store step recovery
            )
            .order_by(OrchTask.locked_until)
            .limit(100)
            .with_for_update(skip_locked=True)
        )
    ).all()
    count = 0
    for task_id, old_owner, _owner in expired:
        task = await _locked(db, task_id)
        if task.status != "running" or task.lease_owner != old_owner:
            continue
        step = await _current_step(db, task.id)
        if step is None or step.status != "running":
            task.status = "queued"
            task.next_run_at = now
            task.lease_owner = None
            task.locked_until = None
            await _event(db, task.id, "recovery", "lease_expired", detail={})
            count += 1
            continue
        claim = _claim(task, step, old_owner or "unknown")
        await _event(
            db, task.id, "recovery", "lease_expired", step_id=step.id, detail={"step": step.ordinal}
        )
        outcome = Outcome(ok=False, error_code="timeout", timed_out=True)
        if step.agent_id == PLUGIN_AGENT_ID:
            outcome = await _recover_plugin_step(db, task, step, now=now) or outcome
        await finish_step(
            db,
            claim,
            outcome,
            settings=settings,
            now=now,
            expected_owner=old_owner,
        )
        count += 1
    return count


async def _recover_plugin_step(
    db: AsyncSession, task: OrchTask, step: OrchStep, *, now: datetime
) -> Outcome | None:
    """A plugin step whose worker died: if its execution for this attempt finished, keep that
    result (no re-run); if it is still `running`, close it as timed_out/worker_lost."""
    from app.orchestrator.task_runner import plugin_outcome  # local: task_runner imports us
    from app.plugins.executor import abandon_running, latest_for_step, result_from_row

    row = await latest_for_step(db, step.id, step.attempt)
    if row is None:
        return None
    if row.status == "running":
        await abandon_running(db, execution_ids=[row.id], now=now)
        await _event(
            db,
            task.id,
            "recovery",
            "plugin_execution_finished",
            step_id=step.id,
            detail={"execution_id": str(row.id), "status": "timed_out", "code": "worker_lost"},
            execution_id=row.id,
            plugin_id=row.plugin_id,
            plugin_version=row.plugin_version,
            status="timed_out",
            duration_ms=row.duration_ms,
        )
    return plugin_outcome(result_from_row(row), summary_bytes=2048)


# --- approvals --------------------------------------------------------------------------------


async def _approval_artifact(ctx: ExecContext, req: Any) -> dict[str, Any]:
    """Recompute what the approver saw, so an edited step invalidates the approval."""
    payload = req.payload or {}
    async with ctx.maker() as db:
        task = await db.get(OrchTask, uuid.UUID(payload["task_id"]))
        step = await db.get(OrchStep, uuid.UUID(payload["step_id"]))
        if task is None or step is None:
            return {"missing": True}
        return _artifact(task, step)


async def _on_approval_status(db: AsyncSession, req: Any) -> None:
    """Keep the step and task in step with the approval (fires inside the approval's txn)."""
    payload = req.payload or {}
    task_id = uuid.UUID(payload["task_id"])
    step_id = uuid.UUID(payload["step_id"])
    task = await _locked(db, task_id)
    step = await db.get(OrchStep, step_id, populate_existing=True)
    if step is None or step.approval_request_id != req.id:
        return
    if task.status != "awaiting_approval":
        return  # cancelled or finished meanwhile; nothing to do
    now = _now()
    actor = "approval"
    if req.status == "approved":
        step.approved = True
        step.status = "pending"
        task.status = "queued"
        task.next_run_at = now
        task.updated_at = now
        await _event(
            db, task.id, actor, "approval_granted", step_id=step.id, detail={"step": step.ordinal}
        )
    elif req.status in ("denied", "expired", "invalidated"):
        steps = await _steps_locked(db, task.id)
        step.error_code = f"approval_{req.status}"
        step.status = "failed"
        step.finished_at = now
        await _event(
            db,
            task.id,
            actor,
            f"approval_{req.status}",
            step_id=step.id,
            detail={"step": step.ordinal},
        )
        await _close_task(
            db,
            task,
            steps,
            status="failed",
            step_status="skipped",
            now=now,
            actor=actor,
            reason=f"approval_{req.status}",
        )


def register_task_approvals() -> None:
    """Register the `orch.step` approval kind. Call once in each process that files or decides
    approvals (the API and the worker). Idempotent."""

    async def _execute(ctx: ExecContext, req: Any) -> dict[str, Any]:
        # Approval itself runs nothing: the worker runs the step once it is approved.
        return {"approved_step": req.payload.get("step_id")}

    REGISTRY.register(
        ExecutorSpec(
            kind=APPROVAL_KIND,
            execute=_execute,
            current_artifact=_approval_artifact,
            on_status=_on_approval_status,
        )
    )
