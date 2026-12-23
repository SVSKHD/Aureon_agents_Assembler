"""The orchestrator's closed action catalogue (app/orchestrator/actions.py ACTIONS) described
as plugins, so discovery sees agent actions and pure capabilities through one contract.

These are *descriptions*: `execution_mode=worker`, no in-process handler. The orchestrator
worker keeps running them exactly as today (task_runner -> action); nothing here changes
actions.py. Each spec copies the action's input model, idempotency, approval flag and scopes.

Side effects: the contract requires approval for every write classification, so only actions
with `approval_required=True` are declared `external_write`. `freefall.task.cancel` is a stop
action that is deliberately approval-free (stopping is always allowed, docs/45).

* 1.0.0 (Phase 2, immutable): declared `side_effect=none` and tagged `approval_exempt_stop`
  so the gap stayed visible. It is a draft description and never executes.
* 1.1.0 (Phase 3, P2-D5): `side_effect=stop`. Not read-only: the policy
  (app/runtime/policy.py) requires an authorized, scoped target: the Freefall task must have
  been submitted for the same owner and, inside a workflow run, by that run
  (`authorize_stop_target`); otherwise `stop_target_out_of_scope`. Idempotent (stopping a
  stopped task is a no-op) but never retried blindly (the policy marks it not
  retry-eligible: a retry re-checks the target first). Approval-free, as before. The
  Freefall wrapper itself (the action, its input and its scopes) is unchanged."""

from __future__ import annotations

import re
from dataclasses import replace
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


STOP_VERSION = "1.1.0"
STOP_ACTIONS = ("freefall.task.cancel",)


def _stop_spec(a: ActionSpec) -> PluginSpec:
    """The Phase 3 version of a stop action: same wrapper, `side_effect=stop`."""
    base = _spec(a)
    return replace(
        base,
        version=STOP_VERSION,
        side_effect=SideEffect.stop,
        description=(
            base.description + " Side effect class: stop (scoped to tasks the same owner, "
            "and the same run, submitted)."
        )[:2000],
        tags=frozenset({*(base.tags - {"approval_exempt_stop"}), "stop"}),
    )


def plugins() -> list[PluginSpec]:
    specs = [_spec(ACTIONS[name]) for name in sorted(ACTIONS)]
    return specs + [_stop_spec(ACTIONS[name]) for name in STOP_ACTIONS]
