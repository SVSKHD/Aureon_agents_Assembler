"""Persistent task engine against the database (docs/45).

Store and worker behaviour: creation and idempotency, claiming with leases and the owner cap,
step results, retries, approval gates (approve, deny), cancel and pause, lease recovery.
Freefall is a stub here: the real client is covered by test_freefall_contract.py.
"""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.models.approvals import ApprovalRequest
from app.models.auth import User
from app.models.orch import OrchEvent, OrchStep, OrchTask
from app.orchestrator import task_store
from app.orchestrator.freefall.client import FreefallError
from app.orchestrator.scopes import scopes_for_role
from app.orchestrator.task_store import StepIn, TaskError, TaskIn
from app.services.approvals import ApprovalGate
from app.services.audit import ClientInfo
from app.workers.orchestrator import run_once

pytestmark = pytest.mark.db

PASSWORD = "correct horse battery staple"
# Real time at import: the store writes its own timestamps from the clock, and the worker
# is asked to run "now", so the two must agree.
NOW = datetime.now(UTC).replace(microsecond=0)


class StubFreefall:
    """Records calls; behaves as the scripted errors say."""

    def __init__(self, *, error: str | None = None, timeout: bool = False) -> None:
        self.error = error
        self.timeout = timeout
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def capabilities(self, *, on_behalf_of: str | None = None) -> dict[str, Any]:
        self.calls.append(("capabilities", {"on_behalf_of": on_behalf_of}))
        if self.error:
            raise FreefallError(self.error)
        return {"capabilities": ["screen.control"]}

    async def submit_task(
        self,
        session_id: str,
        *,
        instruction: str,
        background: bool,
        idempotency_key: str,
        on_behalf_of: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append(("submit_task", {"session_id": session_id, "key": idempotency_key}))
        if self.error:
            raise FreefallError(self.error)
        return {"id": "ff-task-1", "status": "queued"}

    async def cancel_task(self, task_id: str, *, on_behalf_of: str | None = None) -> dict[str, Any]:
        self.calls.append(("cancel_task", {"task_id": task_id}))
        return {"id": task_id, "status": "cancelled"}


@dataclass
class Ctx:
    maker: async_sessionmaker[AsyncSession]
    settings: Settings
    admin_id: uuid.UUID
    user_id: uuid.UUID


@pytest.fixture
async def ctx(db_clean: str, settings: Settings) -> AsyncIterator[Ctx]:
    from app.auth.security import hash_password

    engine = create_async_engine(db_clean)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db, db.begin():
        admin = User(email="admin@test.local", password_hash=hash_password(PASSWORD), role_id=1)
        user = User(email="user@test.local", password_hash=hash_password(PASSWORD), role_id=2)
        db.add_all([admin, user])
        await db.flush()
        ids = (admin.id, user.id)
    tuned = settings.model_copy(
        update={
            "ORCH_TASK_LEASE_SECONDS": 120,
            "ORCH_TASK_WORKER_CONCURRENCY": 4,
            "ORCH_TASK_MAX_RUNNING_PER_USER": 2,
            "ORCH_TASK_MAX_STEPS": 10,
            "ORCH_TASK_RETRY_CAP_SECONDS": 3600,
        }
    )
    yield Ctx(maker=maker, settings=tuned, admin_id=ids[0], user_id=ids[1])
    await engine.dispose()


def _step(
    action: str = "freefall.capabilities",
    agent: str = "freefall",
    *,
    input_: dict[str, Any] | None = None,
    max_attempts: int = 1,
    backoff: int = 0,
    timeout: int = 60,
) -> StepIn:
    return StepIn(
        name=action.split(".")[-1],
        agent_id=agent,
        action=action,
        input=input_ or {},
        max_attempts=max_attempts,
        retry_backoff_seconds=backoff,
        timeout_seconds=timeout,
    )


def _submit_step() -> StepIn:
    return _step(
        "freefall.task.submit",
        input_={"session_id": "s-1", "instruction": "open the file", "background": False},
    )


async def _create(ctx: Ctx, owner: uuid.UUID, body: TaskIn, key: str = "key-0001-aaaa") -> OrchTask:
    async with ctx.maker() as db:
        task, created = await task_store.create_task(
            db,
            owner_user_id=owner,
            actor=f"user:{owner}",
            body=body,
            idempotency_key=key,
            scopes=scopes_for_role("admin" if owner == ctx.admin_id else "user"),
            settings=ctx.settings,
            now=NOW,
        )
        await db.commit()
        assert created
        return task


async def _get(ctx: Ctx, task_id: uuid.UUID) -> OrchTask:
    async with ctx.maker() as db:
        task = await task_store.get_task(db, task_id)
        assert task is not None
        return task


async def _steps(ctx: Ctx, task_id: uuid.UUID) -> list[OrchStep]:
    async with ctx.maker() as db:
        rows = await task_store.list_steps(db, task_id)
        for r in rows:
            db.expunge(r)
        return rows


async def _run(ctx: Ctx, freefall: StubFreefall | None, *, now: datetime | None = None) -> int:
    # Real clock unless a test asks for a specific time, like the approval hook does.
    return await run_once(
        ctx.maker,
        ctx.settings,
        worker_id="w1",
        freefall=freefall,  # type: ignore[arg-type]
        now=now,
    )


# --- creation and idempotency -----------------------------------------------------------------


async def test_create_persists_task_steps_and_event(ctx: Ctx) -> None:
    task = await _create(ctx, ctx.admin_id, TaskIn(title="check", steps=[_step()]))
    assert task.status == "queued"
    assert task.trigger == "now"
    steps = await _steps(ctx, task.id)
    assert [(s.ordinal, s.action, s.status) for s in steps] == [
        (1, "freefall.capabilities", "pending")
    ]
    assert steps[0].idempotent is True and steps[0].approval_required is False
    async with ctx.maker() as db:
        events = (await db.scalars(select(OrchEvent).where(OrchEvent.task_id == task.id))).all()
        assert [e.event for e in events] == ["created"]


async def test_replay_with_same_key_returns_the_same_task(ctx: Ctx) -> None:
    body = TaskIn(title="check", steps=[_step()])
    first = await _create(ctx, ctx.admin_id, body)
    async with ctx.maker() as db:
        again, created = await task_store.create_task(
            db,
            owner_user_id=ctx.admin_id,
            actor="user:x",
            body=body,
            idempotency_key="key-0001-aaaa",
            scopes=scopes_for_role("admin"),
            settings=ctx.settings,
            now=NOW,
        )
        assert created is False
        assert again.id == first.id


async def test_same_key_with_a_different_body_is_a_conflict(ctx: Ctx) -> None:
    await _create(ctx, ctx.admin_id, TaskIn(title="one", steps=[_step()]))
    async with ctx.maker() as db:
        with pytest.raises(TaskError) as info:
            await task_store.create_task(
                db,
                owner_user_id=ctx.admin_id,
                actor="user:x",
                body=TaskIn(title="two", steps=[_step()]),
                idempotency_key="key-0001-aaaa",
                scopes=scopes_for_role("admin"),
                settings=ctx.settings,
                now=NOW,
            )
        assert info.value.status == 409


@pytest.mark.parametrize(
    ("body", "code", "owner"),
    [
        (TaskIn(title="x", steps=[_step("freefall.nope")]), "unknown_action", "admin"),
        (TaskIn(title="x", steps=[_step(agent="coding")]), "agent_mismatch", "admin"),
        (TaskIn(title="x", steps=[_step(timeout=200)]), "timeout_exceeds_lease", "admin"),
        (
            TaskIn(title="x", steps=[_step(input_={"bogus": 1})]),
            "invalid_step_input",
            "admin",
        ),
        (TaskIn(title="x", steps=[_step()]), "scope_not_allowed", "user"),
    ],
)
async def test_create_refuses_bad_requests(ctx: Ctx, body: TaskIn, code: str, owner: str) -> None:
    owner_id = ctx.admin_id if owner == "admin" else ctx.user_id
    # A user's token has only agents:read, so a Freefall step is refused for them.
    if owner == "user":
        body = TaskIn(title="x", steps=[_step("freefall.task.cancel", input_={"task_id": "t"})])
    async with ctx.maker() as db:
        with pytest.raises(TaskError) as info:
            await task_store.create_task(
                db,
                owner_user_id=owner_id,
                actor="user:x",
                body=body,
                idempotency_key="key-0002-bbbb",
                scopes=scopes_for_role(owner),
                settings=ctx.settings,
                now=NOW,
            )
    assert info.value.code == code


async def test_run_at_in_the_past_is_refused(ctx: Ctx) -> None:
    body = TaskIn(title="x", trigger="at", run_at=NOW - timedelta(minutes=1), steps=[_step()])
    async with ctx.maker() as db:
        with pytest.raises(TaskError) as info:
            await task_store.create_task(
                db,
                owner_user_id=ctx.admin_id,
                actor="user:x",
                body=body,
                idempotency_key="key-0003-cccc",
                scopes=scopes_for_role("admin"),
                settings=ctx.settings,
                now=NOW,
            )
    assert info.value.code == "run_at_in_past"


async def test_too_many_steps_is_refused(ctx: Ctx) -> None:
    tight = ctx.settings.model_copy(update={"ORCH_TASK_MAX_STEPS": 1})
    async with ctx.maker() as db:
        with pytest.raises(TaskError) as info:
            await task_store.create_task(
                db,
                owner_user_id=ctx.admin_id,
                actor="user:x",
                body=TaskIn(title="x", steps=[_step(), _step()]),
                idempotency_key="key-0004-dddd",
                scopes=scopes_for_role("admin"),
                settings=tight,
                now=NOW,
            )
    assert info.value.code == "too_many_steps"


# --- running -----------------------------------------------------------------------------------


async def test_a_queued_step_runs_and_the_task_succeeds(ctx: Ctx) -> None:
    task = await _create(ctx, ctx.admin_id, TaskIn(title="check", steps=[_step()]))
    ff = StubFreefall()
    assert await _run(ctx, ff) == 1
    assert ff.calls == [("capabilities", {"on_behalf_of": str(ctx.admin_id)})]
    assert (await _get(ctx, task.id)).status == "succeeded"
    steps = await _steps(ctx, task.id)
    assert steps[0].status == "succeeded"
    assert steps[0].output == {"capabilities": ["screen.control"]}
    assert steps[0].attempt == 1


async def test_steps_run_in_order_and_later_steps_wait(ctx: Ctx) -> None:
    task = await _create(
        ctx, ctx.admin_id, TaskIn(title="two", steps=[_step(), _step("freefall.capabilities")])
    )
    ff = StubFreefall()
    await _run(ctx, ff)
    mid = await _steps(ctx, task.id)
    assert [s.status for s in mid] == ["succeeded", "pending"]
    assert (await _get(ctx, task.id)).status == "queued"
    await _run(ctx, ff)
    assert (await _get(ctx, task.id)).status == "succeeded"


async def test_transient_error_on_an_idempotent_step_is_retried_then_fails(ctx: Ctx) -> None:
    task = await _create(
        ctx, ctx.admin_id, TaskIn(title="x", steps=[_step(max_attempts=2, backoff=0)])
    )
    ff = StubFreefall(error="unreachable")
    await _run(ctx, ff)
    assert (await _get(ctx, task.id)).status == "queued"
    assert (await _steps(ctx, task.id))[0].status == "pending"
    await _run(ctx, ff)
    final = await _get(ctx, task.id)
    assert final.status == "failed"
    step = (await _steps(ctx, task.id))[0]
    assert (step.status, step.attempt, step.error_code) == ("failed", 2, "unreachable")


async def test_failed_step_skips_the_rest(ctx: Ctx) -> None:
    task = await _create(ctx, ctx.admin_id, TaskIn(title="x", steps=[_step(), _step()]))
    await _run(ctx, StubFreefall(error="not_found"))
    assert (await _get(ctx, task.id)).status == "failed"
    assert [s.status for s in await _steps(ctx, task.id)] == ["failed", "skipped"]


async def test_timeout_on_a_non_idempotent_step_is_outcome_unknown(ctx: Ctx) -> None:
    """No catalogue action is non-idempotent yet, so this drives the store directly."""
    task = await _create(ctx, ctx.admin_id, TaskIn(title="x", steps=[_step(max_attempts=3)]))
    async with ctx.maker() as db:
        step = (await db.scalars(select(OrchStep).where(OrchStep.task_id == task.id))).one()
        step.idempotent = False
        await db.commit()
    async with ctx.maker() as db:
        [claim] = await task_store.claim_due(
            db, worker_id="w1", settings=ctx.settings, gate=ApprovalGate(ctx.maker, ctx.settings),
            now=NOW,
        )  # fmt: skip
        await db.commit()
    async with ctx.maker() as db:
        await task_store.finish_step(
            db, claim, task_store.Outcome(ok=False, error_code="timeout", timed_out=True),
            settings=ctx.settings, now=NOW,
        )  # fmt: skip
        await db.commit()
    assert (await _get(ctx, task.id)).status == "failed"
    assert (await _steps(ctx, task.id))[0].error_code == "outcome_unknown"


async def test_a_lost_lease_is_not_written_over(ctx: Ctx) -> None:
    task = await _create(ctx, ctx.admin_id, TaskIn(title="x", steps=[_step()]))
    gate = ApprovalGate(ctx.maker, ctx.settings)
    async with ctx.maker() as db:
        [claim] = await task_store.claim_due(
            db, worker_id="w1", settings=ctx.settings, gate=gate, now=NOW
        )
        await db.commit()
    async with ctx.maker() as db:
        wrote = await task_store.finish_step(
            db, dataclasses.replace(claim, worker_id="someone-else"),
            task_store.Outcome(ok=True, output={}), settings=ctx.settings, now=NOW,
        )  # fmt: skip
        await db.commit()
    assert wrote is False
    assert (await _get(ctx, task.id)).status == "running"


# --- claiming ----------------------------------------------------------------------------------


async def test_owner_cap_limits_concurrent_running_tasks(ctx: Ctx) -> None:
    for n in range(3):
        await _create(ctx, ctx.admin_id, TaskIn(title=f"t{n}", steps=[_step()]), f"key-cap-{n:04d}")
    gate = ApprovalGate(ctx.maker, ctx.settings)
    async with ctx.maker() as db:
        claims = await task_store.claim_due(
            db, worker_id="w1", settings=ctx.settings, gate=gate, now=NOW
        )
        await db.commit()
    assert len(claims) == 2  # ORCH_TASK_MAX_RUNNING_PER_USER


async def test_a_task_is_not_claimed_twice(ctx: Ctx) -> None:
    await _create(ctx, ctx.admin_id, TaskIn(title="x", steps=[_step()]))
    gate = ApprovalGate(ctx.maker, ctx.settings)
    async with ctx.maker() as db:
        first = await task_store.claim_due(
            db, worker_id="w1", settings=ctx.settings, gate=gate, now=NOW
        )
        await db.commit()
    async with ctx.maker() as db:
        second = await task_store.claim_due(
            db, worker_id="w2", settings=ctx.settings, gate=gate, now=NOW
        )
        await db.commit()
    assert len(first) == 1 and second == []


async def test_scheduled_task_waits_for_its_time(ctx: Ctx) -> None:
    later = NOW + timedelta(hours=1)
    async with ctx.maker() as db:
        await task_store.create_task(
            db,
            owner_user_id=ctx.admin_id,
            actor="user:x",
            body=TaskIn(title="later", trigger="at", run_at=later, steps=[_step()]),
            idempotency_key="key-later-0001",
            scopes=scopes_for_role("admin"),
            settings=ctx.settings,
            now=NOW,
        )
        await db.commit()
    ff = StubFreefall()
    assert await _run(ctx, ff, now=NOW) == 0
    assert await _run(ctx, ff, now=later) == 1


# --- approvals ---------------------------------------------------------------------------------


async def _admin(ctx: Ctx) -> User:
    async with ctx.maker() as db:
        admin = await db.get(User, ctx.admin_id)
        assert admin is not None
        return admin


async def _submit_task(ctx: Ctx) -> OrchTask:
    return await _create(
        ctx, ctx.admin_id, TaskIn(title="send", steps=[_submit_step()]), "key-submit-0001"
    )


async def test_approval_gate_holds_the_step_until_approved(ctx: Ctx) -> None:
    task = await _submit_task(ctx)
    ff = StubFreefall()
    assert await _run(ctx, ff) == 0  # the approval is filed, nothing runs
    assert ff.calls == []
    waiting = await _get(ctx, task.id)
    assert waiting.status == "awaiting_approval"
    [step] = await _steps(ctx, task.id)
    assert step.status == "awaiting_approval" and step.approval_request_id is not None

    gate = ApprovalGate(ctx.maker, ctx.settings)
    await gate.approve(
        step.approval_request_id, await _admin(ctx), PASSWORD, deps={}, client=ClientInfo()
    )
    assert (await _get(ctx, task.id)).status == "queued"

    assert await _run(ctx, ff) == 1
    [done] = await _steps(ctx, task.id)
    assert done.status == "succeeded"
    # The idempotency key is derived from the step, so a retried submit cannot create two tasks.
    assert ff.calls[0][0] == "submit_task"
    assert ff.calls[0][1]["key"] == f"orch-{step.id}"
    assert (await _get(ctx, task.id)).status == "succeeded"


async def test_denied_approval_fails_the_task_without_running_it(ctx: Ctx) -> None:
    task = await _submit_task(ctx)
    await _run(ctx, StubFreefall())
    [step] = await _steps(ctx, task.id)
    gate = ApprovalGate(ctx.maker, ctx.settings)
    await gate.deny(step.approval_request_id, await _admin(ctx), client=ClientInfo(), reason="no")
    ff = StubFreefall()
    await _run(ctx, ff)
    assert ff.calls == []
    assert (await _get(ctx, task.id)).status == "failed"
    [denied] = await _steps(ctx, task.id)
    assert denied.error_code == "approval_denied"


async def test_approval_on_a_cancelled_task_does_nothing(ctx: Ctx) -> None:
    task = await _submit_task(ctx)
    await _run(ctx, StubFreefall())
    [step] = await _steps(ctx, task.id)
    async with ctx.maker() as db:
        await task_store.cancel_task(db, task.id, actor="user:x", now=NOW)
        await db.commit()
    gate = ApprovalGate(ctx.maker, ctx.settings)
    await gate.approve(
        step.approval_request_id, await _admin(ctx), PASSWORD, deps={}, client=ClientInfo()
    )
    final = await _get(ctx, task.id)
    assert final.status == "cancelled"
    async with ctx.maker() as db:
        req = await db.get(ApprovalRequest, step.approval_request_id)
        assert req is not None and req.status == "executed"


# --- cancel, pause, recovery -------------------------------------------------------------------


async def test_cancel_queued_task_cancels_its_steps(ctx: Ctx) -> None:
    task = await _create(ctx, ctx.admin_id, TaskIn(title="x", steps=[_step(), _step()]))
    async with ctx.maker() as db:
        out = await task_store.cancel_task(db, task.id, actor="user:x", now=NOW)
        await db.commit()
    assert out.status == "cancelled"
    assert [s.status for s in await _steps(ctx, task.id)] == ["cancelled", "cancelled"]


async def test_cancel_while_running_ends_the_task_when_the_step_returns(ctx: Ctx) -> None:
    task = await _create(ctx, ctx.admin_id, TaskIn(title="x", steps=[_step(), _step()]))
    gate = ApprovalGate(ctx.maker, ctx.settings)
    async with ctx.maker() as db:
        [claim] = await task_store.claim_due(
            db, worker_id="w1", settings=ctx.settings, gate=gate, now=NOW
        )
        await db.commit()
    async with ctx.maker() as db:
        await task_store.cancel_task(db, task.id, actor="user:x", now=NOW)
        await db.commit()
    assert (await _get(ctx, task.id)).cancel_requested is True
    async with ctx.maker() as db:
        await task_store.finish_step(
            db, claim, task_store.Outcome(ok=True, output={}), settings=ctx.settings, now=NOW
        )
        await db.commit()
    assert (await _get(ctx, task.id)).status == "cancelled"
    assert [s.status for s in await _steps(ctx, task.id)] == ["succeeded", "cancelled"]


async def test_pause_stops_claims_and_resume_restarts_them(ctx: Ctx) -> None:
    task = await _create(ctx, ctx.admin_id, TaskIn(title="x", steps=[_step()]))
    async with ctx.maker() as db:
        await task_store.pause_task(db, task.id, actor="user:x", now=NOW)
        await db.commit()
    ff = StubFreefall()
    assert await _run(ctx, ff) == 0 and ff.calls == []
    async with ctx.maker() as db:
        await task_store.resume_task(db, task.id, actor="user:x", now=NOW)
        await db.commit()
    assert await _run(ctx, ff) == 1


async def test_finished_task_cannot_be_paused(ctx: Ctx) -> None:
    task = await _create(ctx, ctx.admin_id, TaskIn(title="x", steps=[_step()]))
    await _run(ctx, StubFreefall())
    async with ctx.maker() as db:
        with pytest.raises(TaskError) as info:
            await task_store.pause_task(db, task.id, actor="user:x", now=NOW)
    assert info.value.status == 409


async def test_expired_lease_is_recovered_and_the_idempotent_step_retried(ctx: Ctx) -> None:
    task = await _create(ctx, ctx.admin_id, TaskIn(title="x", steps=[_step(max_attempts=2)]))
    gate = ApprovalGate(ctx.maker, ctx.settings)
    async with ctx.maker() as db:  # a worker claims, then dies before finishing
        await task_store.claim_due(db, worker_id="dead", settings=ctx.settings, gate=gate, now=NOW)
        await db.commit()
    later = NOW + timedelta(minutes=10)
    async with ctx.maker() as db:
        assert await task_store.recover_expired(db, settings=ctx.settings, now=later) == 1
        await db.commit()
    assert (await _get(ctx, task.id)).status == "queued"
    assert (await _steps(ctx, task.id))[0].status == "pending"
    ff = StubFreefall()
    assert await _run(ctx, ff, now=later) == 1
    assert (await _get(ctx, task.id)).status == "succeeded"


async def test_expired_lease_on_last_attempt_fails_the_task(ctx: Ctx) -> None:
    task = await _create(ctx, ctx.admin_id, TaskIn(title="x", steps=[_step(max_attempts=1)]))
    gate = ApprovalGate(ctx.maker, ctx.settings)
    async with ctx.maker() as db:
        await task_store.claim_due(db, worker_id="dead", settings=ctx.settings, gate=gate, now=NOW)
        await db.commit()
    async with ctx.maker() as db:
        await task_store.recover_expired(db, settings=ctx.settings, now=NOW + timedelta(minutes=10))
        await db.commit()
    assert (await _get(ctx, task.id)).status == "failed"
    assert (await _steps(ctx, task.id))[0].error_code == "timeout"
