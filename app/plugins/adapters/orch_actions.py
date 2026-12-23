"""The orchestrator's closed action catalogue (app/orchestrator/actions.py ACTIONS) described
as plugins, so discovery sees agent actions and pure capabilities through one contract.

These are *descriptions*: `execution_mode=worker`, no in-process handler. The orchestrator
worker keeps running them exactly as today (task_runner -> action); nothing here changes
actions.py. Each spec copies the action's input model, idempotency, approval flag and scopes.

Side effects: the contract requires approval for every write classification, so only actions
with `approval_required=True` are declared `external_write`. `freefall.task.cancel` is a stop
action that is deliberately approval-free (stopping is always allowed, docs/45); it is declared
`side_effect=none` and tagged `approval_exempt_stop` so the gap stays visible
(PHASE_3_HANDOVER: a "stop" side-effect class)."""

from __future__ import annotations

import re
from typing import Any

from pydantic import Field

from app.orchestrator.actions import ACTIONS, ActionSpec
from app.plugins.contract import (
    Category,
    Determinism,
    ExecutionMode,
    NetworkAccess,
    PluginSpec,
    ResourceLimits,
    Security,
    SideEffect,
    Strict,
)
from app.plugins.library.common import make

_LIMITS = ResourceLimits(
    timeout_seconds=120,
    max_input_bytes=64_000,
    max_output_bytes=1_000_000,
    memory_mb=128,
    cpu_seconds=10,
)


class ActionResult(Strict):
    """Whatever the agent returned for the step (recorded verbatim in orch.task_steps)."""

    result: dict[str, Any] = Field(default_factory=dict)


def _spec(a: ActionSpec) -> PluginSpec:
    agent = re.sub(r"[^a-z0-9_]", "_", a.agent_id.lower())
    write = a.approval_required
    stop = a.name.endswith(".cancel")
    ref = f"app.orchestrator.actions:ACTIONS[{a.name!r}]"
    return make(
        plugin_id=f"orch.{a.name}",
        name=f"Agent action {a.name}",
        description=a.description,
        category=Category.integration,
        capabilities={"agent.action", f"agent.{agent}"},
        input_model=a.input_model,
        output_model=ActionResult,
        handler=None,
        execution_mode=ExecutionMode.worker,
        determinism=Determinism.nondeterministic,
        idempotent=a.idempotent,
        limits=_LIMITS,
        side_effect=SideEffect.external_write if write else SideEffect.none,
        security=Security(
            permissions=a.scopes,
            network=NetworkAccess.allowlist,
            approval_required=a.approval_required,
        ),
        wraps=ref,
        source_ref=ref,
        tests=("test_orch_action_adapters",),
        tags={"agent", agent, *({"approval_exempt_stop"} if stop and not write else set())},
    )


def plugins() -> list[PluginSpec]:
    return [_spec(ACTIONS[name]) for name in sorted(ACTIONS)]
