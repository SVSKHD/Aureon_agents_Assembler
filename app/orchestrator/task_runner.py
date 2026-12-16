"""Runs one claimed step by calling its agent (docs/45 section 4).

The runner knows the catalogue in app/orchestrator/actions.py and nothing else. It returns an
Outcome (ok/output or an error code). It never writes task rows; the worker passes the result
to task_store.finish_step.

Error codes are the ones tasks.py understands: `not_configured` and `unreachable` mean the call
never reached the agent; `timeout` and `upstream_error` are transient; anything else is final.
"""

from __future__ import annotations

import asyncio
from typing import Any

from app.orchestrator.freefall.client import FreefallClient, FreefallError
from app.orchestrator.task_store import Claim, Outcome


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


async def run_action(claim: Claim, *, freefall: FreefallClient | None) -> Outcome:
    """Run the step, bounded by its own timeout. Never raises: every failure is an Outcome."""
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
