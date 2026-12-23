"""Task engine rules, catalogue and runner (docs/45). No database needed."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from app.orchestrator import tasks as rules
from app.orchestrator.actions import ACTIONS, validate_input
from app.orchestrator.freefall.client import FreefallError
from app.orchestrator.scopes import ADMIN_SCOPES, USER_SCOPES
from app.orchestrator.task_runner import run_action
from app.orchestrator.task_store import Claim, StepIn, TaskIn

# --- state machine ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("src", "dst"),
    [
        ("queued", "running"),
        ("running", "queued"),
        ("running", "awaiting_approval"),
        ("awaiting_approval", "queued"),
        ("running", "succeeded"),
        ("queued", "cancelled"),
    ],
)
def test_legal_task_moves(src: str, dst: str) -> None:
    rules.check_task_move(src, dst)


@pytest.mark.parametrize(
    ("src", "dst"),
    [
        ("succeeded", "queued"),
        ("failed", "running"),
        ("cancelled", "queued"),
        ("queued", "succeeded"),  # a step must run first
        ("awaiting_approval", "running"),  # approval moves it to queued, never straight to running
    ],
)
def test_illegal_task_moves_are_refused(src: str, dst: str) -> None:
    with pytest.raises(rules.IllegalTransition):
        rules.check_task_move(src, dst)


def test_terminal_states_have_no_exits() -> None:
    for state in rules.TERMINAL_TASK:
        for dst in rules.TASK_STATUSES:
            with pytest.raises(rules.IllegalTransition):
                rules.check_task_move(state, dst)


def test_status_vocabulary_matches_the_database_check() -> None:
    assert rules.TASK_STATUSES == {
        "queued", "running", "awaiting_approval", "succeeded", "failed", "cancelled",
    }  # fmt: skip
    assert rules.STEP_STATUSES == {
        "pending", "awaiting_approval", "running", "succeeded", "failed", "skipped", "cancelled",
        "uncertain",
    }  # fmt: skip


# --- retries ----------------------------------------------------------------------------------


def test_backoff_doubles_and_is_capped() -> None:
    assert [rules.retry_delay_seconds(a, 30, 3600) for a in (1, 2, 3, 4)] == [30, 60, 120, 240]
    assert rules.retry_delay_seconds(30, 30, 3600) == 3600
    assert rules.retry_delay_seconds(1, 0, 3600) == 0


def test_backoff_rejects_zero_attempts() -> None:
    with pytest.raises(ValueError):
        rules.retry_delay_seconds(0, 30, 3600)


def test_idempotent_step_retries_transient_errors_only() -> None:
    assert rules.should_retry(
        idempotent=True, error_code="timeout", attempts_started=1, max_attempts=3
    )
    assert rules.should_retry(
        idempotent=True, error_code="unreachable", attempts_started=1, max_attempts=3
    )
    assert not rules.should_retry(
        idempotent=True, error_code="not_found", attempts_started=1, max_attempts=3
    )


def test_no_retry_once_attempts_are_used_up() -> None:
    assert not rules.should_retry(
        idempotent=True, error_code="unreachable", attempts_started=3, max_attempts=3
    )


def test_non_idempotent_step_only_retries_when_not_delivered() -> None:
    assert rules.should_retry(
        idempotent=False, error_code="unreachable", attempts_started=1, max_attempts=3
    )
    assert not rules.should_retry(
        idempotent=False, error_code="timeout", attempts_started=1, max_attempts=3
    )
    assert not rules.should_retry(
        idempotent=False, error_code="outcome_unknown", attempts_started=1, max_attempts=3
    )


def test_timeout_on_non_idempotent_is_outcome_unknown() -> None:
    assert rules.classify_error("timeout", idempotent=False, timed_out=True) == "outcome_unknown"
    assert rules.classify_error("timeout", idempotent=True, timed_out=True) == "timeout"
    assert rules.classify_error("not_found", idempotent=False, timed_out=False) == "not_found"
    assert rules.classify_error("", idempotent=True, timed_out=False) == "failed"


# --- catalogue --------------------------------------------------------------------------------


def test_catalogue_has_no_live_trading_or_unknown_agents() -> None:
    for name, spec in ACTIONS.items():
        assert name.startswith("freefall."), name
        assert spec.agent_id == "freefall"


def test_only_submit_needs_approval() -> None:
    needs = {n for n, s in ACTIONS.items() if s.approval_required}
    assert needs == {"freefall.task.submit"}


def test_catalogue_scopes_are_real_scopes() -> None:
    for spec in ACTIONS.values():
        assert spec.scopes <= ADMIN_SCOPES, spec.name
    # A user's token cannot run any Freefall action.
    for spec in ACTIONS.values():
        assert not spec.scopes <= USER_SCOPES, spec.name


def test_validate_input_rejects_unknown_fields_and_blank_instructions() -> None:
    submit = ACTIONS["freefall.task.submit"]
    ok = validate_input(submit, {"session_id": "s", "instruction": "hi"})
    assert ok == {"session_id": "s", "instruction": "hi", "background": False}
    with pytest.raises(ValidationError):
        validate_input(submit, {"session_id": "s", "instruction": "hi", "url": "x"})
    with pytest.raises(ValidationError):
        validate_input(submit, {"session_id": "s", "instruction": ""})
    with pytest.raises(ValidationError):
        validate_input(ACTIONS["freefall.capabilities"], {"extra": 1})


# --- request models ---------------------------------------------------------------------------


def _step(**kw: object) -> StepIn:
    base: dict[str, object] = {
        "name": "s",
        "agent_id": "freefall",
        "action": "freefall.capabilities",
    }
    base.update(kw)
    return StepIn.model_validate(base)


def test_step_bounds_are_enforced() -> None:
    with pytest.raises(ValidationError):
        _step(max_attempts=6)
    with pytest.raises(ValidationError):
        _step(timeout_seconds=0)
    with pytest.raises(ValidationError):
        _step(retry_backoff_seconds=-1)


def test_run_at_must_match_the_trigger() -> None:
    when = datetime.now(UTC) + timedelta(hours=1)
    with pytest.raises(ValidationError):
        TaskIn(title="x", trigger="at", steps=[_step()])
    with pytest.raises(ValidationError):
        TaskIn(title="x", trigger="now", run_at=when, steps=[_step()])
    TaskIn(title="x", trigger="at", run_at=when, steps=[_step()])


def test_task_requires_at_least_one_step_and_rejects_extra_fields() -> None:
    with pytest.raises(ValidationError):
        TaskIn(title="x", steps=[])
    with pytest.raises(ValidationError):
        TaskIn.model_validate(
            {
                "title": "x",
                "steps": [{"name": "s", "agent_id": "a", "action": "b"}],
                "cron": "* * * * *",
            }
        )


# --- runner -----------------------------------------------------------------------------------


def _claim(action: str = "freefall.capabilities", timeout: int = 1) -> Claim:
    return Claim(
        task_id=uuid.uuid4(),
        owner_user_id=uuid.uuid4(),
        step_id=uuid.uuid4(),
        ordinal=1,
        worker_id="w",
        action=action,
        agent_id="freefall",
        input={},
        idempotent=True,
        attempt=1,
        max_attempts=1,
        timeout_seconds=timeout,
        retry_backoff_seconds=0,
    )


class _Slow:
    async def capabilities(self, *, on_behalf_of: str | None = None) -> dict[str, object]:
        await asyncio.sleep(5)
        return {}


class _Refuses:
    async def capabilities(self, *, on_behalf_of: str | None = None) -> dict[str, object]:
        raise FreefallError("device_locked_locally", 423, "locked")


async def test_missing_freefall_client_is_not_configured() -> None:
    out = await run_action(_claim(), freefall=None)
    assert (out.ok, out.error_code) == (False, "not_configured")


async def test_a_step_is_bounded_by_its_timeout() -> None:
    out = await run_action(_claim(timeout=1), freefall=_Slow())  # type: ignore[arg-type]
    assert out.ok is False and out.timed_out is True and out.error_code == "timeout"


async def test_upstream_codes_pass_through_without_the_message() -> None:
    out = await run_action(_claim(), freefall=_Refuses())  # type: ignore[arg-type]
    assert (out.ok, out.error_code) == (False, "device_locked_locally")


async def test_unknown_action_is_refused_by_the_runner() -> None:
    claim = _claim(action="freefall.delete_everything")
    out = await run_action(claim, freefall=_Refuses())  # type: ignore[arg-type]
    assert out.error_code == "unknown_action"
