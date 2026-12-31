"""Keeps schedules and production outside Studio in view (docs/54-studio.md).

The worker looks every minute at the small files a production folder keeps about its plan, its
publisher and its render queue, and writes down what changed. When a folder's files changed it asks
for a normal scan. It reads only: the folder's own programs stay in charge of what they post.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import get_logger
from app.models.studio import StudioBrand, StudioContentItem, StudioContentSource
from app.studio import campaign, discovery, jobs, numbers, sync
from app.studio.errors import StudioError
from app.studio.settings import StudioSettings

log = get_logger("studio.watch")
QUEUE, NUMBERS = ":queue", ":numbers"
SCAN_GAP, SCAN_EVERY = 600, 6 * 3600


@dataclass(slots=True)
class Look:
    available: bool = False
    said: campaign.Campaign | None = None
    sign: str = ""


def sign_of(root: Path, campaign_here: bool = True) -> str:
    """Changes when a file directly in a reel's folder, the plan or a stored
    result changed."""
    h = hashlib.sha256()

    def note(path: Path) -> None:
        with contextlib.suppress(OSError):
            st = path.stat(follow_symlinks=False)
            h.update(f"{path.name} {st.st_size} {st.st_mtime_ns}\n".encode())

    if not campaign_here:  # plain folders: which there are, and their records
        for name in campaign.names(root):
            for path in (root / name, *(root / name / m for m in discovery.MARKERS)):
                note(path)
        return h.hexdigest()
    for part in ("reels", "images"):
        for name in campaign.names(root / part):
            with contextlib.suppress(OSError), os.scandir(root / part / name) as it:
                for e in sorted(it, key=lambda e: e.name):
                    # The plan's own record of a reel is read at every look.
                    if e.name != "project.json" and e.is_file(follow_symlinks=False):
                        st = e.stat(follow_symlinks=False)
                        h.update(f"{part}/{name}/{e.name} {st.st_size} {st.st_mtime_ns}\n".encode())
    for rest in ("analytics", "plan.json"):
        note(root / rest)
    return h.hexdigest()


def look(root: Path, brand: str) -> Look:
    if root.is_symlink() or not root.is_dir():
        return Look()
    try:
        said = campaign.read(root, brand)
    except campaign.Unreadable as exc:
        log.info("studio_watch_unreadable", brand=brand, file=str(exc))
        return Look()
    return Look(True, said, sign_of(root, said is not None))


@dataclass(slots=True)
class Watcher:
    studio: StudioSettings
    maker: async_sessionmaker[AsyncSession]
    # What the last scan that was asked for should have seen, and when it was asked.
    scanned: dict[str, tuple[dict[str, str], float]] = field(default_factory=dict)

    async def once(self) -> None:
        """Look at every brand. A brand that fails does not hold up another one."""
        roots = self.studio.STUDIO_CONTENT_ROOTS
        shop = self.studio.STUDIO_RENDER_QUEUE_DIR
        queues = await asyncio.to_thread(campaign.names, Path(shop, "queues")) if shop else []
        where = self.studio.STUDIO_NUMBERS_DIR
        files = await asyncio.to_thread(_number_files, Path(where)) if where else []
        for brand in sorted({b for b in (*roots, *queues, *files) if "aqua" not in b.lower()}):
            try:
                await self.brand(brand, roots.get(brand, {}))
            except Exception as exc:
                log.warning("studio_watch_failed", brand=brand, error=type(exc).__name__)

    async def brand(self, brand: str, roots: dict[str, str]) -> None:
        where = self.studio.STUDIO_NUMBERS_DIR

        def read() -> tuple[dict[str, Look], dict[str, Any] | None, Any]:
            shop = self.studio.STUDIO_RENDER_QUEUE_DIR
            queue = campaign.queue(Path(shop), brand) if shop else None
            told = numbers.read(Path(where), brand) if where else None
            return {name: look(Path(path), brand) for name, path in roots.items()}, queue, told

        seen, queue, told = await asyncio.to_thread(read)
        async with self.maker() as db, db.begin():
            if not await db.scalar(select(StudioBrand.enabled).where(StudioBrand.id == brand)):
                return
            await discovery.lock(db, brand)
            for name, one in seen.items():
                try:
                    async with db.begin_nested():
                        status = one.said.status if one.said else {}
                        await _source(db, brand, name, one.available, status)
                        if one.said:
                            await _records(db, brand, name, one.said)
                except SQLAlchemyError as exc:  # another folder is not held up by it
                    log.warning("studio_watch_failed", brand=brand, source=name,
                                error=type(exc).__name__)  # fmt: skip
            if self.studio.STUDIO_RENDER_QUEUE_DIR:
                await _source(db, brand, QUEUE, queue is not None, queue or {})
            if told:
                try:
                    async with db.begin_nested():
                        await _numbers(db, brand, *told)
                except SQLAlchemyError as exc:
                    log.warning("studio_watch_failed", brand=brand, source=NUMBERS,
                                error=type(exc).__name__)  # fmt: skip
        if seen:
            await self._scan(brand, seen)
            async with self.maker() as db, db.begin():  # videos that a scan has read
                await sync.queue(db, self.studio, brand)

    async def _scan(self, brand: str, seen: dict[str, Look]) -> None:
        signs, now = {n: s.sign for n, s in seen.items() if s.available}, time.monotonic()
        before, asked = self.scanned.get(brand, ({}, None))
        if asked is not None and now - asked < (SCAN_GAP if signs != before else SCAN_EVERY):
            return
        # A folder that is away would fail the whole scan.
        if len(signs) < len(seen):
            return
        try:
            async with self.maker() as db, db.begin():
                await jobs.submit(
                    db, brand=brand, kind="discover", payload={}, created_by=None, max_open=1,
                    idempotency_key=f"watch-{time.time_ns()}",
                )  # fmt: skip
        except StudioError:  # one is waiting or running; ask again at the next look
            return
        self.scanned[brand] = (signs, now)

    async def run(self, stopping: asyncio.Event) -> None:
        every = self.studio.STUDIO_CONTENT_WATCH_SECONDS
        s = self.studio
        asked = s.STUDIO_CONTENT_ROOTS or s.STUDIO_RENDER_QUEUE_DIR or s.STUDIO_NUMBERS_DIR
        while every and asked and not stopping.is_set():
            await self.once()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stopping.wait(), every)


def _number_files(folder: Path) -> list[str]:
    try:
        found = sorted(p.stem for p in folder.glob("*.json"))
    except OSError:
        return []
    return [b for b in found if re.fullmatch(r"[a-z][a-z0-9]{1,39}", b)][:100]


async def _numbers(
    db: AsyncSession, brand: str, status: dict[str, Any], new: dict[tuple[str, str], Any]
) -> None:
    s, i = StudioContentSource, StudioContentItem
    row = await db.get(s, (brand, NUMBERS))
    # Read before, or an older file that came back.
    if row and status["tried"] <= (row.status.get("tried") or row.status.get("taken") or ""):
        return
    await _source(db, brand, NUMBERS, True, status)
    for item in await db.scalars(
        select(i).where(i.brand_id == brand, func.jsonb_array_length(i.posts) > 0)
    ):
        if (more := numbers.merged(item.readings, item.posts, new)) is not item.readings:
            item.readings = more
        if curve := numbers.retention(item.posts, new, item.details.get("retention")):
            item.details = {**item.details, "retention": curve}


async def _source(
    db: AsyncSession, brand: str, name: str, available: bool, status: dict[str, Any]
) -> None:
    row = insert(StudioContentSource).values(
        brand_id=brand, name=name, available=available, status=status
    )
    # What was known of a folder that is away now stays, with the time it was last read.
    new: dict[str, Any] = {"available": available}
    if available:
        new |= {"status": row.excluded.status, "seen_at": func.now()}
    await db.execute(row.on_conflict_do_update(index_elements=["brand_id", "name"], set_=new))


async def _records(db: AsyncSession, brand: str, name: str, said: campaign.Campaign) -> None:
    i = StudioContentItem
    keys = {f"{name}:{path}": rec for path, rec in said.records.items()}
    rows = {
        r.source_key: r
        for r in await db.scalars(select(i).where(i.brand_id == brand, i.source_key.in_(keys)))
    }
    for key, rec in keys.items():
        if (row := rows.get(key)) is None:
            db.add(
                i(brand_id=brand, source_key=key, title=rec.title, stage=rec.stage,
                  scheduled_at=rec.at, schedule=rec.posts, details=rec.details,
                  posts=discovery.posts_of(rec.said))
            )  # fmt: skip
            continue
        new = {
            "stage": rec.stage, "scheduled_at": rec.at,
            "schedule": discovery.merge_schedule(row.schedule, rec.posts),
            "details": discovery.merge_details(row.details, rec.details),
            "posts": discovery.merge_posts(row.posts, discovery.posts_of(rec.said)),
        }  # fmt: skip
        for k, v in new.items():
            if getattr(row, k) != v:
                setattr(row, k, v)
