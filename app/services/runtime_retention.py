"""Retention of execution history (Phase 3 workstream F): old `plugins.executions` rows and
old finished orch runs (`orch.tasks` with their steps, events and control requests, by FK
CASCADE).

Run by the scheduler task `runtime_retention` (app/workers/scheduler.py). The job is
registered only when `RETENTION_CLEANUP_ENABLED` is true (default false), and the task itself
does nothing while the flag is off.

What is deleted:

- an execution that finished more than `PLUGINS_EXECUTION_RETENTION_DAYS` ago;
- a run that finished more than `ORCH_TASK_RETENTION_DAYS` ago, once none of its executions
  is left (executions are deleted first and are never orphaned by this job).

What is never deleted (protection rules):

- anything still running: a `running` execution, an unfinished execution, a non-terminal
  run;
- an execution whose run is not terminal (a recovering engine reads it);
- an execution or run referenced by a `pending` or `uncertain` side-effect ledger row (an
  operator still has to reconcile it);
- audit records: `orch.side_effects`, `audit.*`, the approvals tables and `ai.usage` are out
  of scope (ledger rows keep their step and execution ids; their `task_id` is not touched
  because a run with any ledger row is kept, see below);
- a run that has any ledger row at all, so the ledger's `task_id` never turns NULL.

Deletes are batched (`batch_size` rows per statement, each batch its own transaction, with
`FOR UPDATE SKIP LOCKED` so a live worker is never blocked) and bounded per run
(`max_batches` per table). Counts are logged and returned.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.logging import get_logger
from app.models.orch import OrchSideEffect, OrchTask
from app.models.plugins import PluginExecution

log = get_logger("runtime.retention")

TERMINAL = ("succeeded", "failed", "cancelled")
OPEN_LEDGER = ("pending", "uncertain")
BATCH_SIZE = 500
MAX_BATCHES = 20


@dataclass
class RetentionResult:
    enabled: bool
    executions_deleted: int = 0
    runs_deleted: int = 0
    execution_batches: int = 0
    run_batches: int = 0
    executions_cutoff: str | None = None
    runs_cutoff: str | None = None
    more_pending: bool = False  # a bound was hit: the next run continues


def _exec_candidates(cutoff: datetime, limit: int, run_cutoff: datetime) -> Any:
    open_ledger = exists().where(
        OrchSideEffect.execution_id == PluginExecution.id,
        OrchSideEffect.status.in_(OPEN_LEDGER),
    )
    open_run = exists().where(
        OrchTask.id == PluginExecution.run_id, OrchTask.status.not_in(TERMINAL)
    )
    # A failed or cancelled run can still be retried, and a retry reads its succeeded
    # steps' outputs (exec refs): those executions live as long as the run (SR-07).
    retryable_run = exists().where(
        OrchTask.id == PluginExecution.run_id,
        OrchTask.status.in_(("failed", "cancelled")),
        or_(OrchTask.finished_at.is_(None), OrchTask.finished_at >= run_cutoff),
    )
    open_run_ledger = exists().where(
        OrchSideEffect.task_id == PluginExecution.run_id,
        OrchSideEffect.status.in_(OPEN_LEDGER),
    )
    return (
        select(PluginExecution.id)
        .where(
            PluginExecution.finished_at.is_not(None),
            PluginExecution.finished_at < cutoff,
            PluginExecution.status != "running",
            ~open_ledger,
            ~open_run,
            ~retryable_run,
            ~open_run_ledger,
        )
        .order_by(PluginExecution.finished_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )


def _run_candidates(cutoff: datetime, limit: int) -> Any:
    any_exec = exists().where(PluginExecution.run_id == OrchTask.id)
    any_ledger = exists().where(OrchSideEffect.task_id == OrchTask.id)
    return (
        select(OrchTask.id)
        .where(
            OrchTask.status.in_(TERMINAL),
            OrchTask.finished_at.is_not(None),
            OrchTask.finished_at < cutoff,
            ~any_exec,
            ~any_ledger,
        )
        .order_by(OrchTask.finished_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )


async def _batches(
    maker: async_sessionmaker[AsyncSession],
    model: Any,
    candidates: Any,
    max_batches: int,
    batch_size: int,
) -> tuple[int, int, bool]:
    deleted = batches = 0
    for _ in range(max_batches):
        async with maker() as db, db.begin():
            ids = list(await db.scalars(candidates))
            if not ids:
                return deleted, batches, False
            res = await db.execute(delete(model).where(model.id.in_(ids)))
            deleted += int(res.rowcount or 0)  # type: ignore[attr-defined]
            batches += 1
        if len(ids) < batch_size:
            return deleted, batches, False
    return deleted, batches, True


async def purge_history(
    maker: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    now: datetime | None = None,
    batch_size: int = BATCH_SIZE,
    max_batches: int = MAX_BATCHES,
    force: bool = False,
) -> RetentionResult:
    """One bounded retention pass. Does nothing unless RETENTION_CLEANUP_ENABLED (or
    `force`, for tests and a manual operator run)."""
    if not (settings.RETENTION_CLEANUP_ENABLED or force):
        return RetentionResult(enabled=False)
    now = now or datetime.now(UTC)
    exec_cutoff = now - timedelta(days=settings.PLUGINS_EXECUTION_RETENTION_DAYS)
    run_cutoff = now - timedelta(days=settings.ORCH_TASK_RETENTION_DAYS)
    out = RetentionResult(
        enabled=True,
        executions_cutoff=exec_cutoff.isoformat(),
        runs_cutoff=run_cutoff.isoformat(),
    )
    out.executions_deleted, out.execution_batches, more_x = await _batches(
        maker, PluginExecution, _exec_candidates(exec_cutoff, batch_size, run_cutoff), max_batches,
        batch_size,
    )  # fmt: skip
    out.runs_deleted, out.run_batches, more_r = await _batches(
        maker, OrchTask, _run_candidates(run_cutoff, batch_size), max_batches, batch_size
    )
    out.more_pending = more_x or more_r
    log.info("runtime_retention", **asdict(out))
    return out


__all__ = ["RetentionResult", "purge_history"]
