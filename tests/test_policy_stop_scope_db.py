"""Freefall cancellation as a scoped `stop` (P2-D5): orch.freefall.task.cancel@1.1.0 declares
side_effect=stop, and `registry.authorize_stop_target` decides whether an owner (and a run)
may stop a given Freefall task. No Freefall call is made: the records are inserted directly."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.auth.security import hash_password
from app.models.auth import AuditEvent, User
from app.models.orch import OrchSideEffect, OrchStep, OrchTask
from app.plugins import registry
from app.plugins.adapters import orch_actions
from app.plugins.contract import PermissionContext, SideEffect
from app.runtime.policy import DefaultPolicySettings, resolve_policy

pytestmark = pytest.mark.db


@pytest.fixture
async def maker(db_clean: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(db_clean)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def _user(db: AsyncSession, who: str) -> uuid.UUID:
    u = User(email=f"{who}@spasta.online", password_hash=hash_password("x" * 20), role_id=2)
    db.add(u)
    await db.flush()
    return u.id


async def _run(db: AsyncSession, owner: uuid.UUID) -> uuid.UUID:
    t = OrchTask(
        owner_user_id=owner, created_by=owner, title="run", status="running", trigger="now",
        idempotency_key=uuid.uuid4().hex, request_digest=hashlib.sha256(b"x").hexdigest(),
    )  # fmt: skip
    db.add(t)
    await db.flush()
    return t.id


async def _submitted_step(db: AsyncSession, run: uuid.UUID, task_id: str, n: int = 0) -> None:
    db.add(
        OrchStep(
            task_id=run,
            ordinal=n,
            name="submit",
            agent_id="freefall",
            action="freefall.task.submit",
            idempotent=True,
            approval_required=False,
            status="succeeded",
            timeout_seconds=30,
            output={"task_id": task_id, "status": "q"},
        )
    )
    await db.flush()


def test_the_cancel_wrapper_is_a_stop_and_never_retried_blindly() -> None:
    specs = {s.ref: s for s in orch_actions.plugins()}
    old = specs["orch.freefall.task.cancel@1.0.0"]
    new = specs["orch.freefall.task.cancel@1.1.0"]
    assert old.side_effect is SideEffect.none and "approval_exempt_stop" in old.tags  # immutable
    assert new.side_effect is SideEffect.stop and "stop" in new.tags
    # same Freefall wrapper contract: input, scopes, idempotency, approval
    assert new.schemas() == old.schemas() and new.security == old.security
    assert new.idempotent and not new.security.approval_required
    row = type("Row", (), {})()
    for k, val in {
        "plugin_id": new.plugin_id, "version": new.version, "lifecycle": "active",
        "execution_mode": new.execution_mode.value, "trust": "builtin",
        "creation_method": "builtin", "permissions": list(new.security.permissions),
        "approval_required": False, "side_effect": "stop", "network": "none",
        "filesystem": "none", "secret_refs": [], "timeout_seconds": 30, "limits": {},
        "policy": {}, "determinism": "nondeterministic", "ai_usage": "none",
        "idempotent": True, "retry_eligible": True,
    }.items():  # fmt: skip
        setattr(row, k, val)
    perm = PermissionContext(user_id=uuid.uuid4(), scopes=frozenset(new.security.permissions))
    s = DefaultPolicySettings()
    out = resolve_policy(row, perm, settings=s, worker_available=True)
    assert out.refusals == ("stop_target_out_of_scope",)
    ok = resolve_policy(row, perm, settings=s, worker_available=True, stop_target_in_scope=True)
    assert ok.allowed and ok.policy is not None
    assert ok.policy.retry_eligible is False and ok.policy.stop_scope_required
    anon = PermissionContext(user_id=None, scopes=perm.scopes)
    no_owner = resolve_policy(row, anon, settings=s, worker_available=True,
                              stop_target_in_scope=True)  # fmt: skip
    assert "permission_denied" in no_owner.refusals


async def test_stop_targets_are_scoped_to_owner_and_run(maker: Any) -> None:
    async with maker() as db, db.begin():
        alice, bob = await _user(db, "alice"), await _user(db, "bob")
        run1, run2 = await _run(db, alice), await _run(db, alice)
        bob_run = await _run(db, bob)
        await _submitted_step(db, run1, "ff-run1")
        await _submitted_step(db, bob_run, "ff-bob")
        db.add(
            OrchSideEffect(
                idempotency_key="freefall-submit-ledger-1",
                task_id=run2,
                plugin_id="orch.freefall.task.submit",
                plugin_version="1.0.0",
                kind="external_write",
                target="",
                status="committed",
                result={"task_id": "ff-ledger"},
            )
        )
        db.add(
            OrchSideEffect(
                idempotency_key="freefall-submit-ledger-2",
                task_id=run2,
                plugin_id="orch.freefall.task.submit",
                plugin_version="1.0.0",
                kind="external_write",
                target="",
                status="uncertain",
                result={"task_id": "ff-uncertain"},
            )
        )
        db.add(AuditEvent(event_type="freefall_task_submitted", actor_user_id=alice,
                          details={"task_id": "ff-api"}))  # fmt: skip

    async def check(owner: Any, target: str, run: Any = None) -> str:
        async with maker() as db:
            got = await registry.authorize_stop_target(
                db, owner_user_id=owner, target_task_id=target, run_id=run
            )
            assert got.allowed == got.reason.startswith("submitted")
            return got.reason

    # inside a workflow run: only what that run submitted (step output or committed ledger)
    assert await check(alice, "ff-run1", run1) == "submitted_by_run"
    assert await check(alice, "ff-ledger", run2) == "submitted_by_run"
    assert await check(alice, "ff-run1", run2) == "out_of_scope"  # another run of the owner
    assert await check(alice, "ff-api", run1) == "out_of_scope"  # not submitted by the run
    assert await check(alice, "ff-uncertain", run2) == "out_of_scope"  # unknown outcome
    # outside a run: anything the same owner submitted, through any path
    for target in ("ff-run1", "ff-ledger", "ff-api"):
        assert await check(alice, target) == "submitted_by_owner"
    # another owner's task is never in scope, inside or outside a run
    assert await check(alice, "ff-bob") == "out_of_scope"
    assert await check(bob, "ff-run1") == "out_of_scope"
    assert await check(bob, "ff-run1", run1) == "out_of_scope"
    # malformed requests
    assert await check(None, "ff-run1") == "invalid_target"
    assert await check(alice, "") == "invalid_target"
    assert await check(alice, "x" * 200) == "invalid_target"
    assert await check(alice, "ff-nope") == "out_of_scope"
