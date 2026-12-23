"""The graph engine's hooks into the execution policy and plugin lifecycle (Phase 3
integration of workstreams B+C with D+E; docs/platform/phase3-notes/wire.md).

All of it runs on the orchestrator worker's dispatch path (task_runner.run_graph_step and
the worker heartbeat in app/workers/orchestrator.py). Deterministic, read-mostly, no model
calls.

* `dispatch_gate`: before a claimed step dispatches. Revocation (`plugin_revoked`, refuse
  new executions) and, for a `side_effect=stop` version, the stop scope: the concrete target
  goes through `registry.authorize_stop_target` and the result is passed to
  `resolve_policy(..., stop_target_in_scope=..., worker_available=True)`. Only the codes the
  gate owns (`GATE_CODES`) refuse here; every other code is decided by the executor's own
  `resolve_policy` call (with the sandbox launcher's isolation and the artifact re-hash).
  NOTE: the executor (app/plugins/executor.py, owned by the lead) still calls
  `check_eligible` without `stop_target_in_scope`, so it refuses every in-process `stop`
  version even after the gate let it through; it should call `registry.stop_scope` itself
  (see wire.md). Until then a stop step can only be refused here, never run.
* `heartbeat_action`: at each heartbeat, `RevocationStatus.running_action(isolation)` of the
  running attempt's execution: `cancel_at_heartbeat` (security revocation of a sandbox
  execution: the worker sets Hooks.cancelled, which kills the container) or
  `finish_flagged` (the step finishes; `flag_revoked` then appends `plugin_revoked` to the
  execution's `policy_violations`).
* Dependents of a step whose plugin was revoked before it finished are skipped as
  `upstream_revoked` by the graph store itself (`graph_store.revoked_before_finish`).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.plugins import PluginExecution
from app.orchestrator.graph_store import GraphClaim, exec_idempotency_key
from app.plugins import registry
from app.plugins.contract import PermissionContext
from app.plugins.registry import RevocationStatus, RunningAction, StopScope
from app.runtime.policy import resolve_policy

GATE_CODES: tuple[str, ...] = ("plugin_revoked", "stop_target_out_of_scope")
REVOKED_VIOLATION = "plugin_revoked"


@dataclass(frozen=True, slots=True)
class DispatchGate:
    refusals: tuple[str, ...]
    stop_scope: StopScope | None = None
    revocation: RevocationStatus | None = None

    @property
    def allowed(self) -> bool:
        return not self.refusals


async def dispatch_gate(
    db: AsyncSession,
    claim: GraphClaim,
    *,
    permission: PermissionContext,
    inputs: dict[str, Any],
    input_refs: dict[str, str],
    settings: Settings | None,
) -> DispatchGate:
    """Refusals of the gate for one claimed graph step (empty: dispatch). Read-only."""
    from app.runtime.policy import DefaultPolicySettings

    if not claim.plugin_id or not claim.plugin_version:
        return DispatchGate(())
    ref = f"{claim.plugin_id}@{claim.plugin_version}"
    row = await registry.get_version(db, claim.plugin_id, claim.plugin_version)
    if row is None:
        return DispatchGate(())  # the executor refuses an unknown version itself
    status = (await registry.revocation_status(db, [ref]))[ref]
    scope = await registry.stop_scope(
        db,
        row,
        inputs=inputs,
        input_refs=input_refs,
        correlation_id=claim.correlation_id or claim.task_id,
        owner_user_id=permission.user_id,
        run_id=claim.task_id,
    )
    decision = resolve_policy(
        row,
        permission,
        settings=settings or DefaultPolicySettings(),
        python_only=claim.python_only,
        granted_secrets=await registry.granted_secrets(db, row),
        stop_target_in_scope=None if scope is None else scope.allowed,
        stage="execute",
        worker_available=True,  # this is the orchestrator worker's dispatch path
    )
    codes = {c for c in decision.refusals if c in GATE_CODES}
    if status.revoked:
        codes.add("plugin_revoked")
    return DispatchGate(tuple(c for c in GATE_CODES if c in codes), scope, status)


async def heartbeat_action(db: AsyncSession, claim: GraphClaim) -> RunningAction:
    """What the engine does now about the running attempt of `claim` if its plugin version
    was revoked (`none` otherwise). The isolation is the attempt's execution row's (no row
    yet: treated as not sandboxed, so `finish_flagged`)."""
    if not claim.plugin_id or not claim.plugin_version:
        return "none"
    ref = f"{claim.plugin_id}@{claim.plugin_version}"
    status = (await registry.revocation_status(db, [ref]))[ref]
    if not status.revoked:
        return "none"
    isolation = await db.scalar(
        select(PluginExecution.isolation).where(
            PluginExecution.idempotency_key == exec_idempotency_key(claim.step_id, claim.fence)
        )
    )
    return status.running_action(isolation)


async def flag_revoked(db: AsyncSession, execution_id: uuid.UUID | None) -> bool:
    """Append `plugin_revoked` to the execution's `policy_violations` (once). Returns whether
    the row changed."""
    if execution_id is None:
        return False
    res = await db.execute(
        text(
            "UPDATE plugins.executions"
            " SET policy_violations = COALESCE(policy_violations, '[]'::jsonb)"
            " || jsonb_build_array(CAST(:code AS text))"
            " WHERE id = :id"
            " AND NOT COALESCE(policy_violations, '[]'::jsonb)"
            " @> jsonb_build_array(CAST(:code AS text))"
        ),
        {"id": execution_id, "code": REVOKED_VIOLATION},
    )
    return bool(getattr(res, "rowcount", 0))


__all__ = [
    "GATE_CODES",
    "REVOKED_VIOLATION",
    "DispatchGate",
    "dispatch_gate",
    "flag_revoked",
    "heartbeat_action",
]
