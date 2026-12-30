"""Leased background jobs (studio.jobs): claims, heartbeats, retries and crash recovery.

- `claim` takes one due job with FOR UPDATE SKIP LOCKED under a per-kind advisory lock, so two
  workers never get the same job and a brand never exceeds its share of one kind.
- A claim is a lease. The worker extends it with `heartbeat`; every write a worker makes checks
  its lease token, so a worker that lost its lease can change nothing any more.
- `recover` ends expired leases: safe work is queued again (up to max_attempts); paid or
  external work whose outcome is unknown goes to `needs_review` and is never repeated by itself.
- One brand's crashed or slow job holds only that brand's slot; the other brands go on.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import (
    ColumnElement,
    CursorResult,
    String,
    cast,
    exists,
    func,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.studio import StudioJob, StudioPublication
from app.studio.documents import hash_obj
from app.studio.errors import StudioError

MAX_BACKOFF_S = 3600
OPEN = ("queued", "running")
# Told the kind of every new job, once its transaction is committed.
CHANNEL = "studio_jobs"


async def _announce(db: AsyncSession, kind: str) -> None:
    """Wake the worker. It also looks by itself every few seconds, so a lost call only waits."""
    await db.execute(text("SELECT pg_notify(:c, :k)"), {"c": CHANNEL, "k": kind})


async def submit(
    db: AsyncSession,
    *,
    brand: str,
    kind: str,
    payload: dict[str, Any],
    idempotency_key: str,
    created_by: uuid.UUID | None,
    project_id: str | None = None,
    max_attempts: int = 3,
    on_lease_loss: str = "retry",
    priority: int = 0,
    max_open: int | None = None,
    run_after: datetime | None = None,
) -> tuple[StudioJob, bool]:
    """(job, created). The same key and request return the existing job; another request under
    the same key is refused. `max_open` caps the brand's unfinished jobs of this kind."""
    request_hash = hash_obj({"project": project_id, "payload": payload})
    # Serializes submissions of one brand and kind: neither the key nor the cap can race.
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('studio.submit'), hashtext(:k))"),
        {"k": f"{brand}/{kind}"},
    )
    existing = await db.scalar(
        select(StudioJob).where(
            StudioJob.brand_id == brand,
            StudioJob.kind == kind,
            StudioJob.idempotency_key == idempotency_key,
        )
    )
    if existing is not None:
        if existing.request_hash != request_hash:
            raise StudioError(409, "idempotency_conflict", "This key was used for another request.")
        return existing, False
    if max_open is not None:
        n = await db.scalar(
            select(func.count()).where(
                StudioJob.brand_id == brand, StudioJob.kind == kind, StudioJob.status.in_(OPEN)
            )
        )
        if (n or 0) >= max_open:
            raise StudioError(429, "queue_full", f"This brand already has {n} {kind} jobs waiting.")
    job = StudioJob(
        brand_id=brand,
        project_id=project_id,
        kind=kind,
        payload=payload,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        max_attempts=max_attempts,
        on_lease_loss=on_lease_loss,
        priority=priority,
        created_by=created_by,
    )
    if run_after is not None:
        job.run_after = run_after
    db.add(job)
    await db.flush()
    await db.refresh(job)
    await _announce(db, kind)
    return job, True


async def recover(db: AsyncSession, kinds: Sequence[str]) -> int:
    """End expired leases of these kinds. Returns how many."""
    expired = [
        StudioJob.kind.in_(kinds),
        StudioJob.status == "running",
        StudioJob.locked_until < func.now(),
    ]
    clear: dict[str, Any] = {
        "lease_owner": None,
        "lease_token": None,
        "locked_until": None,
        "updated_at": func.now(),
    }
    n = 0
    again = [StudioJob.on_lease_loss == "retry", StudioJob.attempts < StudioJob.max_attempts]
    for where, values in (
        (
            [StudioJob.cancel_requested, StudioJob.on_lease_loss == "retry"],
            {"status": "cancelled", "finished_at": func.now()},
        ),
        (again, {"status": "queued", "run_after": func.now(), "progress": 0}),
        (
            [StudioJob.on_lease_loss == "retry"],
            {"status": "failed", "error_code": "worker_lost", "finished_at": func.now()},
        ),
        (
            [StudioJob.on_lease_loss == "review"],
            {"status": "needs_review", "error_code": "outcome_unknown", "finished_at": func.now()},
        ),
    ):
        r = await db.execute(update(StudioJob).where(*expired, *where).values(**clear, **values))
        n += rowcount(r)
    return n


async def due(db: AsyncSession) -> list[str]:
    """The kinds of which a job can be taken now, or was left behind by a worker that is gone."""
    j = StudioJob
    waiting = (j.status == "queued") & (j.run_after <= func.now())
    left = (j.status == "running") & (j.locked_until < func.now())
    return list(await db.scalars(select(j.kind).where(or_(waiting, left)).distinct()))


async def claim(
    db: AsyncSession,
    kinds: Sequence[str],
    *,
    owner: str,
    lease_s: int,
    per_brand: int = 1,
    total: int = 1,
    platform: str | None = None,
) -> StudioJob | None:
    """Lease the next due job, or None. The caller commits; brands take turns: the one whose
    last job of these kinds started longest ago goes first. With `platform` only posts to that
    platform exist for this call: they are counted, limited and take turns by themselves."""
    mine: list[ColumnElement[bool]] = [StudioJob.kind.in_(kinds)]
    if platform is not None:
        mine.append(
            exists().where(
                cast(StudioPublication.id, String) == StudioJob.payload["publication"].astext,
                StudioPublication.platform == platform,
            )
        )
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('studio.claim'), hashtext(:k))"),
        {"k": ",".join([*sorted(kinds), *([platform] if platform else [])])},
    )
    await recover(db, kinds)
    running: dict[str, int] = {
        b: n
        for b, n in await db.execute(
            select(StudioJob.brand_id, func.count())
            .where(*mine, StudioJob.status == "running")
            .group_by(StudioJob.brand_id)
        )
    }
    if sum(running.values()) >= total:
        return None
    busy = [b for b, n in running.items() if n >= per_brand]
    turns = (
        select(StudioJob.brand_id, func.max(StudioJob.started_at).label("last"))
        .where(*mine)
        .group_by(StudioJob.brand_id)
        .subquery()
    )
    job = await db.scalar(
        select(StudioJob)
        .join(turns, turns.c.brand_id == StudioJob.brand_id)
        .where(
            *mine,
            StudioJob.status == "queued",
            StudioJob.run_after <= func.now(),
            StudioJob.brand_id.not_in(busy),
        )
        .order_by(
            StudioJob.priority.desc(),
            turns.c.last.asc().nulls_first(),
            StudioJob.run_after,
            StudioJob.id,
        )
        .limit(1)
        .with_for_update(of=StudioJob, skip_locked=True)
    )
    if job is None:
        return None
    # Database time, like every comparison with it.
    await db.execute(
        update(StudioJob)
        .where(StudioJob.id == job.id)
        .values(
            status="running",
            attempts=StudioJob.attempts + 1,
            lease_owner=owner[:80],
            lease_token=uuid.uuid4(),
            locked_until=func.now() + timedelta(seconds=lease_s),
            progress=0,
            error_code=None,
            error=None,
            started_at=func.now(),
            updated_at=func.now(),
        )
    )
    await db.refresh(job)
    return job


def rowcount(r: Any) -> int:
    assert isinstance(r, CursorResult)
    return int(r.rowcount or 0)


def _held(job_id: uuid.UUID, token: uuid.UUID) -> list[Any]:
    return [
        StudioJob.id == job_id,
        StudioJob.lease_token == token,
        StudioJob.status == "running",
    ]


async def heartbeat(
    db: AsyncSession, job_id: uuid.UUID, token: uuid.UUID, *, lease_s: int, progress: int | None
) -> str:
    """Extend the lease. "ok", "cancel" (stop, then finish as cancelled) or "lost" (stop now
    and write nothing)."""
    values: dict[str, Any] = {
        "locked_until": func.now() + timedelta(seconds=lease_s),
        "updated_at": func.now(),
    }
    if progress is not None:
        values["progress"] = func.greatest(StudioJob.progress, min(max(progress, 0), 99))
    r = await db.execute(
        update(StudioJob)
        .where(*_held(job_id, token))
        .values(**values)
        .returning(StudioJob.cancel_requested)
    )
    row = r.first()
    return "lost" if row is None else "cancel" if row[0] else "ok"


async def finish(
    db: AsyncSession,
    job_id: uuid.UUID,
    token: uuid.UUID,
    status: str,
    *,
    result: dict[str, Any] | None = None,
    error_code: str | None = None,
    error: str | None = None,
) -> bool:
    """End a leased job. False when the lease was lost: the caller must roll back."""
    r = await db.execute(
        update(StudioJob)
        .where(*_held(job_id, token))
        .values(
            status=status,
            result=result,
            error_code=error_code,
            error=error[:500] if error else None,
            progress=100 if status == "succeeded" else StudioJob.progress,
            lease_owner=None,
            lease_token=None,
            locked_until=None,
            finished_at=func.now(),
            updated_at=func.now(),
        )
    )
    return rowcount(r) == 1


async def retry_later(
    db: AsyncSession, job: StudioJob, error_code: str, error: str, *, delay_s: int | None = None
) -> bool:
    """Queue a leased job again with exponential backoff, or fail it when attempts ran out."""
    assert job.lease_token is not None
    if job.attempts >= job.max_attempts:
        return await finish(
            db, job.id, job.lease_token, "failed", error_code=error_code, error=error
        )
    delay = delay_s if delay_s is not None else min(30 * 2 ** (job.attempts - 1), MAX_BACKOFF_S)
    r = await db.execute(
        update(StudioJob)
        .where(*_held(job.id, job.lease_token))
        .values(
            status="queued",
            run_after=func.now() + timedelta(seconds=delay),
            error_code=error_code,
            error=error[:500],
            lease_owner=None,
            lease_token=None,
            locked_until=None,
            updated_at=func.now(),
        )
    )
    return rowcount(r) == 1


async def again(db: AsyncSession, job: StudioJob) -> StudioJob:
    """Queue an ended job once more, for work that is identified by its own content."""
    await db.execute(
        update(StudioJob)
        .where(StudioJob.id == job.id, StudioJob.status.in_(("succeeded", "failed", "cancelled")))
        .values(
            status="queued",
            attempts=0,
            progress=0,
            cancel_requested=False,
            run_after=func.now(),
            result=None,
            error_code=None,
            error=None,
            finished_at=None,
            updated_at=func.now(),
        )
    )
    await _announce(db, job.kind)
    await db.refresh(job)
    return job


async def get(db: AsyncSession, brand: str, job_id: uuid.UUID) -> StudioJob:
    job: StudioJob | None = await db.scalar(
        select(StudioJob).where(StudioJob.brand_id == brand, StudioJob.id == job_id)
    )
    if job is None:
        raise StudioError(404, "job_not_found", "Job not found.")
    return job


async def cancel(db: AsyncSession, brand: str, job_id: uuid.UUID) -> StudioJob:
    job = await db.scalar(
        select(StudioJob)
        .where(StudioJob.brand_id == brand, StudioJob.id == job_id)
        .with_for_update()
    )
    if job is None:
        raise StudioError(404, "job_not_found", "Job not found.")
    if job.kind == "publish":  # another permission, and a post may already be on its way
        raise StudioError(409, "not_cancellable", "Cancel the publication, not its job.")
    if job.status == "queued":
        await db.execute(
            update(StudioJob)
            .where(StudioJob.id == job.id)
            .values(status="cancelled", finished_at=func.now(), updated_at=func.now())
        )
    elif job.status == "running":
        job.cancel_requested = True
    elif job.status != "cancelled":
        raise StudioError(409, "not_cancellable", f"The job already ended ({job.status}).")
    await db.flush()
    await db.refresh(job)
    return job


async def list_jobs(
    db: AsyncSession, brand: str, *, kind: str | None, open_only: bool, limit: int
) -> list[StudioJob]:
    q = select(StudioJob).where(StudioJob.brand_id == brand)
    if kind:
        q = q.where(StudioJob.kind == kind)
    if open_only:
        q = q.where(or_(StudioJob.status.in_(OPEN), StudioJob.status == "needs_review"))
    rows = await db.scalars(q.order_by(StudioJob.created_at.desc(), StudioJob.id).limit(limit))
    return list(rows)
