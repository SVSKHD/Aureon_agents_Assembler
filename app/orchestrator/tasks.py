"""Task engine rules, free of I/O (docs/45-task-engine-design.md).

Everything here is a pure function so the rules can be tested without a database:

* the status vocabulary and which transitions are legal,
* retry delays (capped exponential backoff),
* what a failed step means (retry or final), which depends on whether the action is
  idempotent. A non-idempotent action whose outcome is unknown is never retried automatically.

v1 runs steps strictly in order. Parallel fan-out and cron recurrence are design-only (docs/45).
"""

from __future__ import annotations

from typing import Final, Literal, get_args

TaskStatus = Literal[
    "queued",  # waiting to run its next step (possibly after next_run_at)
    "running",  # a worker holds the lease and is executing one step
    "awaiting_approval",  # the current step needs an approval before it can run
    "succeeded",
    "failed",
    "cancelled",
]
StepStatus = Literal[
    "pending",
    "awaiting_approval",
    "running",
    "succeeded",
    "failed",
    "skipped",
    "cancelled",
    # Phase 3: a non-idempotent step's outcome is unknown (worker died / timed out after it
    # may have acted). Blocks its dependents until reconciled (app/orchestrator/side_effects.py).
    "uncertain",
]

TASK_STATUSES: Final[frozenset[str]] = frozenset(get_args(TaskStatus))
STEP_STATUSES: Final[frozenset[str]] = frozenset(get_args(StepStatus))
TERMINAL_TASK: Final[frozenset[str]] = frozenset({"succeeded", "failed", "cancelled"})
TERMINAL_STEP: Final[frozenset[str]] = frozenset({"succeeded", "failed", "skipped", "cancelled"})

# Legal task status moves. Anything else is a bug and raises.
_TASK_MOVES: Final[dict[str, frozenset[str]]] = {
    "queued": frozenset({"running", "cancelled", "failed"}),
    "running": frozenset({"queued", "awaiting_approval", "succeeded", "failed", "cancelled"}),
    "awaiting_approval": frozenset({"queued", "failed", "cancelled"}),
    "succeeded": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
}


class IllegalTransition(ValueError):
    """A task was moved along an edge the state machine does not have."""


def check_task_move(src: str, dst: str) -> None:
    if dst not in _TASK_MOVES.get(src, frozenset()):
        raise IllegalTransition(f"task cannot move {src} -> {dst}")


# Failure codes that mean "the call did not reach the agent" or "the outcome is not known".
# Only the first group is safe to retry for a non-idempotent action.
NOT_DELIVERED: Final[frozenset[str]] = frozenset({"unreachable", "not_configured"})
OUTCOME_UNKNOWN: Final[str] = "outcome_unknown"
TRANSIENT: Final[frozenset[str]] = NOT_DELIVERED | frozenset({"timeout", "upstream_error"})


def retry_delay_seconds(attempt: int, base: int, cap: int) -> int:
    """Delay before attempt number `attempt + 1`: base * 2^(attempt-1), capped.

    `attempt` is the number of tries already started (>= 1).
    """
    if attempt < 1:
        raise ValueError("attempt must be >= 1")
    if base <= 0:
        return 0
    # Avoid huge exponents; the cap applies anyway.
    shift = min(attempt - 1, 20)
    return min(base * (1 << shift), cap)


def should_retry(
    *,
    idempotent: bool,
    error_code: str,
    attempts_started: int,
    max_attempts: int,
) -> bool:
    """Whether a failed step is retried.

    - No more attempts left: never retry.
    - Idempotent action: retry on any transient failure.
    - Non-idempotent action: retry only when the call was never delivered. A timeout or an
      unknown outcome is final, because the agent may already have acted.
    """
    if attempts_started >= max_attempts:
        return False
    if idempotent:
        return error_code in TRANSIENT
    return error_code in NOT_DELIVERED


def classify_error(exc_code: str, *, idempotent: bool, timed_out: bool) -> str:
    """Map a failure to the code stored on the step.

    A timeout on a non-idempotent action is recorded as outcome_unknown: the agent may have
    acted after Aureon stopped waiting.
    """
    if timed_out:
        return OUTCOME_UNKNOWN if not idempotent else "timeout"
    return exc_code or "failed"


def check_task_status(status: str) -> None:
    if status not in TASK_STATUSES:
        raise ValueError(f"unknown task status {status!r}")
