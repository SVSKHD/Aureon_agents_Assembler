"""The side-effect idempotency ledger on `orch.side_effects` (PHASE_3_CONTRACTS.md 2, 6.2).

One row per idempotency key. The protocol, per side effect:

1. `begin(key, kind, target, fence)` before acting. It answers:
   - `proceed`: act now (a new row, or a row this fence may take over);
   - `reuse`: the effect is already `committed` (or reconciled as done): use the recorded
     result and do NOT act again;
   - `blocked`: the effect may or may not have happened (`uncertain`): nothing may act until
     an operator reconciles it.
2. `commit(key, fence, result)` right after the effect succeeded (fenced: a stale attempt
   whose lease was taken over cannot commit), or `abort(key, fence)` when it surely did not
   happen.

A `pending` row left by an older fence means an attempt began the effect and died before
committing or aborting. Whether the effect happened is unknown, so `begin` marks the row
`uncertain` and blocks, unless the caller declares `takeover=True`: the effect is atomic with
something durable the caller can check (e.g. the executor persists artifacts in the same
transaction that finishes the execution row), so a missing commit proves it did not happen.

`reconcile(key, done|not_done)` is the operator's decision on an uncertain row:
`reconciled_done` behaves like `committed` (reuse), `reconciled_not_done` lets the next
attempt act again. Rows are never deleted (the app role has no DELETE grant).

Functions take an open session and leave committing to the caller, like task_store.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.orch import OrchSideEffect
from app.plugins.redact import bounded_preview

KINDS = frozenset({"artifact", "internal_write", "external_write", "stop"})
DONE = frozenset({"committed", "reconciled_done"})
MAX_RESULT_BYTES = 4096

Decision = Literal["proceed", "reuse", "blocked"]


class LedgerError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


@dataclass(frozen=True, slots=True)
class Begin:
    decision: Decision
    key: str
    status: str
    result: dict[str, Any]
    fence: int | None


def _now() -> datetime:
    return datetime.now(UTC)


async def lookup(db: AsyncSession, key: str, *, lock: bool = False) -> OrchSideEffect | None:
    stmt = select(OrchSideEffect).where(OrchSideEffect.idempotency_key == key)
    if lock:
        stmt = stmt.with_for_update()
    row: OrchSideEffect | None = await db.scalar(stmt.execution_options(populate_existing=True))
    return row


async def begin(
    db: AsyncSession,
    key: str,
    *,
    kind: str,
    target: str = "",
    fence: int,
    task_id: uuid.UUID | None = None,
    step_id: uuid.UUID | None = None,
    execution_id: uuid.UUID | None = None,
    plugin_id: str | None = None,
    plugin_version: str | None = None,
    takeover: bool = False,
    now: datetime | None = None,
) -> Begin:
    if kind not in KINDS:
        raise LedgerError("invalid_kind", f"side effect kind must be one of {sorted(KINDS)}")
    if not 1 <= len(key) <= 200:
        raise LedgerError("invalid_key", "idempotency keys are 1..200 characters")
    now = now or _now()
    inserted = (
        await db.execute(
            pg_insert(OrchSideEffect)
            .values(
                idempotency_key=key,
                task_id=task_id,
                step_id=step_id,
                execution_id=execution_id,
                plugin_id=plugin_id,
                plugin_version=plugin_version,
                kind=kind,
                target=target[:300],
                status="pending",
                fence=fence,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(constraint="uq_side_effects_idempotency_key")
            .returning(OrchSideEffect.id)
        )
    ).first()
    if inserted is not None:
        return Begin("proceed", key, "pending", {}, fence)
    row = await lookup(db, key, lock=True)
    assert row is not None
    if row.status in DONE:
        return Begin("reuse", key, row.status, dict(row.result or {}), row.fence)
    if row.status == "uncertain":
        return Begin("blocked", key, row.status, {}, row.fence)
    if row.status == "pending" and row.fence is not None and row.fence >= fence:
        # Same attempt re-entering (or a newer fence already owns it: fence < row.fence means
        # we are the stale one, and must not act).
        if row.fence == fence:
            return Begin("proceed", key, row.status, {}, fence)
        return Begin("blocked", key, row.status, {}, row.fence)
    if row.status == "pending" and not takeover:
        row.status = "uncertain"
        row.updated_at = now
        await db.flush()
        return Begin("blocked", key, "uncertain", {}, row.fence)
    # aborted, reconciled_not_done, or a provably-not-done pending row: this fence acts.
    row.status = "pending"
    row.fence = fence
    row.execution_id = execution_id or row.execution_id
    row.step_id = step_id or row.step_id
    row.updated_at = now
    await db.flush()
    return Begin("proceed", key, "pending", {}, fence)


async def commit(
    db: AsyncSession,
    key: str,
    *,
    fence: int,
    result: dict[str, Any] | None = None,
    execution_id: uuid.UUID | None = None,
    now: datetime | None = None,
) -> bool:
    """Record the effect as done. False when this fence no longer owns the row."""
    row = await lookup(db, key, lock=True)
    if row is None or row.status != "pending" or row.fence != fence:
        return False
    row.status = "committed"
    row.result = bounded_preview(result or {}, MAX_RESULT_BYTES)
    if execution_id is not None:
        row.execution_id = execution_id
    row.updated_at = now or _now()
    await db.flush()
    return True


async def abort(db: AsyncSession, key: str, *, fence: int, now: datetime | None = None) -> bool:
    """The effect surely did not happen: the next attempt may act."""
    row = await lookup(db, key, lock=True)
    if row is None or row.status != "pending" or row.fence != fence:
        return False
    row.status = "aborted"
    row.updated_at = now or _now()
    await db.flush()
    return True


async def mark_uncertain(
    db: AsyncSession, key: str, *, fence: int | None = None, now: datetime | None = None
) -> bool:
    row = await lookup(db, key, lock=True)
    if row is None or row.status != "pending":
        return False
    if fence is not None and row.fence != fence:
        return False
    row.status = "uncertain"
    row.updated_at = now or _now()
    await db.flush()
    return True


async def reconcile(
    db: AsyncSession,
    key: str,
    *,
    decision: Literal["done", "not_done"],
    result: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> OrchSideEffect:
    """An operator's decision on an uncertain (or stuck pending) effect."""
    row = await lookup(db, key, lock=True)
    if row is None:
        raise LedgerError("not_found", "no such side effect")
    if row.status not in ("uncertain", "pending"):
        raise LedgerError("not_uncertain", f"side effect is {row.status}")
    row.status = "reconciled_done" if decision == "done" else "reconciled_not_done"
    if result:
        row.result = bounded_preview(result, MAX_RESULT_BYTES)
    row.updated_at = now or _now()
    await db.flush()
    return row


async def for_step(db: AsyncSession, step_id: uuid.UUID) -> list[OrchSideEffect]:
    rows = await db.scalars(
        select(OrchSideEffect)
        .where(OrchSideEffect.step_id == step_id)
        .order_by(OrchSideEffect.id)
        .execution_options(populate_existing=True)
    )
    return list(rows)


async def for_task(db: AsyncSession, task_id: uuid.UUID) -> list[OrchSideEffect]:
    rows = await db.scalars(
        select(OrchSideEffect)
        .where(OrchSideEffect.task_id == task_id)
        .order_by(OrchSideEffect.id)
        .execution_options(populate_existing=True)
    )
    return list(rows)


MAX_KEY_CHARS = 200  # orch.side_effects.idempotency_key is String(200)


def step_key(task_id: uuid.UUID, step_key_: str, name: str) -> str:
    """The ledger key of a side effect a step performs (stable across attempts).

    Keys that fit are unchanged. A longer key is never truncated (two effects sharing a long
    prefix would collide and the second would silently `reuse` the first, SR-11): it keeps a
    readable prefix and ends with the sha256 of the whole key."""
    full = f"orch:{task_id}:{step_key_}:{name}"
    if len(full) <= MAX_KEY_CHARS:
        return full
    tail = ":h:" + hashlib.sha256(full.encode()).hexdigest()
    return full[: MAX_KEY_CHARS - len(tail)] + tail


__all__ = [
    "DONE",
    "KINDS",
    "Begin",
    "LedgerError",
    "abort",
    "begin",
    "commit",
    "for_step",
    "for_task",
    "lookup",
    "mark_uncertain",
    "reconcile",
    "step_key",
]
