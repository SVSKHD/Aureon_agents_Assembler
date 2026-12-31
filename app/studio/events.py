"""GET /api/v1/studio/brands/{brand}/events: Server-Sent Events of a brand's jobs and projects
(docs/54-studio.md). Same pattern as app/services/approval_stream.py.

- `hello` once, then `job` for every open job and for each that changes, `project` when a
  project got a new revision, `task` when an AI agent's task moved on, and `context` when a
  section of a project has a new version (docs/59). `: ping` while idle, `bye` at the end.
- `hello` says whether this stream goes on where the last one ended (`resumed`). If not, the page
  reads its lists after it: whatever ends later is told here, and what just ended is told twice.
- An event is the current state, never a difference: a repeated one changes nothing, and a missed
  one is made good by the next. A reconnecting EventSource goes on from its `Last-Event-ID`.
- The worker writes progress to the database every 15 seconds (it is on a slow disk). In between
  it is in Redis for a moment, and only there.

Read-only. No database connection is held between two looks, and the session and the brand's grant
are checked with every look.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import any_, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.auth import User, UserSession
from app.models.studio import (
    StudioAgentTask,
    StudioBrand,
    StudioBrandGrant,
    StudioJob,
    StudioProject,
    StudioProjectContext,
)
from app.schemas.studio import StudioJobOut
from app.schemas.studio_context import StudioTaskOut
from app.services.trading_stream import PING, sse
from app.studio import context
from app.studio.jobs import OPEN
from app.studio.run import JobRun

POLL_S, PING_S, LONGEST_S = 1.0, 15.0, 1800.0
# A row's time is the start of its transaction, so one that ends late is still found.
OVERLAP = timedelta(seconds=60)
# A page that was away for longer is told to read its lists again.
OLDEST = timedelta(minutes=10)
MOST = 500
TELL_S = 1.0


def _key(job_id: uuid.UUID) -> str:
    return f"aureon:studio:progress:{job_id}"


async def tell(redis: Redis, run: JobRun) -> None:
    """While a job runs: its progress, for whoever is watching."""
    last = -1
    while True:
        if run.progress != last:
            last = run.progress
            with contextlib.suppress(RedisError, OSError):
                await redis.set(_key(run.job.id), f"{run.job.attempts}:{last}", ex=60)
        await asyncio.sleep(TELL_S)


async def _live(redis: Redis, rows: list[StudioJob]) -> dict[uuid.UUID, int]:
    running = [j for j in rows if j.status == "running"]
    if not running:
        return {}
    try:
        said = await redis.mget([_key(j.id) for j in running])
    except (RedisError, OSError):
        return {}
    out = {}
    for j, raw in zip(running, said, strict=True):
        with contextlib.suppress(ValueError, TypeError):
            attempt, _, progress = (raw.decode() if isinstance(raw, bytes) else str(raw)).partition(
                ":"
            )
            if int(attempt) == j.attempts:
                out[j.id] = max(j.progress, min(99, int(progress)))
    return out


async def _allowed(db: AsyncSession, brand: str, session_id: uuid.UUID, user_id: uuid.UUID) -> bool:
    found = await db.scalar(
        select(UserSession.id)
        .join(User, User.id == UserSession.user_id)
        .join(StudioBrandGrant, StudioBrandGrant.user_id == User.id)
        .join(StudioBrand, StudioBrand.id == StudioBrandGrant.brand_id)
        .where(
            UserSession.id == session_id, User.id == user_id, UserSession.revoked_at.is_(None),
            UserSession.expires_at > func.now(), User.is_active.is_(True),
            StudioBrand.id == brand, StudioBrand.enabled,
            literal("view") == any_(StudioBrandGrant.capabilities),
        )
    )  # fmt: skip
    return found is not None


def parse(raw: str | None) -> datetime | None:
    try:
        at = datetime.fromisoformat((raw or "").strip())
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


async def events(
    maker: async_sessionmaker[AsyncSession], redis: Redis, brand: str, session_id: uuid.UUID,
    user_id: uuid.UUID, *, last_event_id: str | None = None, poll_s: float | None = None,
    longest_s: float | None = None,
) -> AsyncIterator[str]:  # fmt: skip
    poll_s = POLL_S if poll_s is None else poll_s
    longest_s = LONGEST_S if longest_s is None else longest_s
    loop = asyncio.get_running_loop()
    started = quiet = loop.time()
    since = parse(last_event_id)
    async with maker() as db:
        now = await db.scalar(select(func.now()))
    assert now is not None
    resumed = since is not None and now - since <= OLDEST
    if since is None or not resumed:
        since = now
    # What was sent of the rows that one look finds; a row that is not found any more is forgotten.
    jobs: dict[uuid.UUID, tuple[Any, ...]] = {}
    seen: dict[str, tuple[int, datetime]] = {}
    known: dict[Any, datetime] = {}  # tasks and versions of sections, by their time
    yield "retry: 3000\n\n"
    hello = {"server_time": now, "poll_seconds": poll_s, "resumed": resumed}
    yield sse("hello", hello, since.isoformat())
    while True:
        async with maker() as db:
            if not await _allowed(db, brand, session_id, user_id):
                yield sse("bye", {"reason": "session_ended"})
                return
            now = await db.scalar(select(func.now()))
            assert now is not None
            after = min(since, now) - OVERLAP
            # Whatever was open is looked at until it is seen to have ended, however late that is.
            open_before = [k for k, mark in jobs.items() if mark[0] in OPEN]
            rows = list(
                await db.scalars(
                    select(StudioJob)
                    .where(
                        StudioJob.brand_id == brand,
                        or_(
                            StudioJob.status.in_(OPEN),
                            StudioJob.updated_at > after,
                            StudioJob.id.in_(open_before),
                        ),
                    )
                    .order_by(StudioJob.updated_at.desc(), StudioJob.id)
                    .limit(MOST)
                )
            )
            changed = (
                await db.execute(
                    select(
                        StudioProject.id, StudioProject.current_revision, StudioProject.updated_at
                    )
                    .where(StudioProject.brand_id == brand, StudioProject.updated_at > after)
                    .order_by(StudioProject.updated_at.desc())
                    .limit(MOST)
                )
            ).all()
            tasks = list(
                await db.scalars(
                    select(StudioAgentTask)
                    .where(StudioAgentTask.brand_id == brand, StudioAgentTask.updated_at > after)
                    .order_by(StudioAgentTask.updated_at.desc())
                    .limit(MOST)
                )
            )
            c = StudioProjectContext
            parts = (
                await db.execute(
                    select(c.project_id, c.section, c.version, c.created_at)
                    .where(c.brand_id == brand, c.created_at > after)
                    .order_by(c.created_at.desc())
                    .limit(MOST)
                )
            ).all()
            db.expunge_all()
        live = await _live(redis, rows)
        out: list[tuple[str, dict[str, Any]]] = []
        was, jobs = jobs, {}
        for j in reversed(rows):
            progress = live.get(j.id, j.progress)
            # The times tell a second run from the first; a heartbeat changes none of them.
            jobs[j.id] = mark = (
                j.status, j.attempts, j.cancel_requested, progress, j.started_at, j.finished_at,
                j.error_code,
            )  # fmt: skip
            if was.get(j.id) == mark:
                continue
            item = StudioJobOut.model_validate(j).model_copy(update={"progress": progress})
            out.append(("job", item.model_dump(mode="json")))
        old, seen = seen, {}
        for p in reversed(changed):
            seen[p.id] = (p.current_revision, p.updated_at)
            if old.get(p.id) != seen[p.id]:
                out.append(
                    ("project", {"id": p.id, "current_revision": p.current_revision,
                                 "updated_at": p.updated_at})
                )  # fmt: skip
        before, known = known, {}
        for t in reversed(tasks):
            known[t.id] = t.updated_at
            if before.get(t.id) != t.updated_at:
                said = StudioTaskOut.model_validate(context.told(t))
                out.append(("task", said.model_dump(mode="json")))
        for pid, section, version, at in reversed(parts):
            known[pid, section, version] = at
            if (pid, section, version) not in before:
                out.append(("context", {"project_id": pid, "section": section, "version": version}))
        since = now
        # Only the last one moves the client on: a connection lost in between misses nothing.
        for n, (name, data) in enumerate(out, 1):
            yield sse(name, data, now.isoformat() if n == len(out) else None)
        if out:
            quiet = loop.time()
        elif loop.time() - quiet >= PING_S:
            yield PING
            quiet = loop.time()
        if loop.time() - started >= longest_s:
            yield sse("bye", {"reason": "max_duration"}, now.isoformat())
            return
        await asyncio.sleep(poll_s)
