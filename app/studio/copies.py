"""Which files have a checked copy on another disk, from the database alone (app/studio/backup.py
makes the copies)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Select, func, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.studio import StudioAsset, StudioJob, StudioLibraryItem, StudioMediaCopy
from app.studio.settings import StudioSettings

KIND = "backup"
# A restore test counts this long.
TESTED_WITHIN = timedelta(days=92)
# Made again from the project at any time, so it is not copied.
SKIPPED_ROLES = ("proxy",)


def contents(brand: str, *, purged: bool) -> Select[Any]:
    """(sha256, bytes) of every file of the brand that belongs into the backup. `purged`: also
    those retention deleted, whose copy is now the only one."""
    a, n = StudioAsset, StudioLibraryItem
    mine = select(a.sha256, a.bytes).where(a.brand_id == brand, a.role.not_in(SKIPPED_ROLES))
    return select(
        union_all(
            mine if purged else mine.where(a.purged_at.is_(None)),
            select(n.sha256, n.bytes).where(n.brand_id == brand, n.path.is_not(None)),
        ).subquery()
    ).distinct()


async def last_test(db: AsyncSession, brand: str) -> datetime | None:
    """When a copy of one of the brand's files was last restored successfully."""
    own = contents(brand, purged=True).subquery()
    c = StudioMediaCopy
    at: datetime | None = await db.scalar(
        select(func.max(c.restored_at)).where(c.sha256.in_(select(own.c.sha256)), c.error.is_(None))
    )
    return at


async def missing_for(
    db: AsyncSession, studio: StudioSettings, brand: str, assets: Sequence[StudioAsset]
) -> str | None:
    """Why these archived files may not be deleted for good; None when they may."""
    if not studio.STUDIO_DELETE_NEEDS_BACKUP:
        return None
    if not studio.STUDIO_BACKUP_DIR:
        return "no_backup"
    want = {a.sha256 for a in assets if a.role not in SKIPPED_ROLES}
    c = StudioMediaCopy
    have = set(await db.scalars(select(c.sha256).where(c.sha256.in_(want), c.error.is_(None))))
    if want - have:
        return "no_copy"
    tested = await last_test(db, brand)
    now = await db.scalar(select(func.now()))
    assert now is not None
    return None if tested is not None and tested > now - TESTED_WITHIN else "no_restore_test"


async def status(db: AsyncSession, studio: StudioSettings, brand: str) -> dict[str, Any]:
    c, own = StudioMediaCopy, contents(brand, purged=False).subquery()
    row = (
        await db.execute(
            select(
                func.count(),
                func.coalesce(func.sum(own.c.bytes), 0),
                func.count(c.sha256).filter(c.error.is_(None)),
                func.coalesce(
                    func.sum(own.c.bytes).filter(c.sha256.is_not(None), c.error.is_(None)), 0
                ),
                func.count(c.error),
                func.min(c.checked_at),
                func.max(c.copied_at),
            ).select_from(own.outerjoin(c, c.sha256 == own.c.sha256))
        )
    ).one()  # fmt: skip
    j = StudioJob
    last = await db.scalar(
        select(j)
        .where(j.brand_id == brand, j.kind == KIND, j.finished_at.is_not(None))
        .order_by(j.finished_at.desc())
        .limit(1)
    )
    return {
        "configured": bool(studio.STUDIO_BACKUP_DIR),
        "files": row[0], "bytes": row[1], "copied_files": row[2], "copied_bytes": row[3],
        "damaged_copies": row[4], "oldest_check_at": row[5], "last_copy_at": row[6],
        "last_restore_test_at": await last_test(db, brand),
        "last_job_id": last.id if last else None,
        "last_error": last.error_code if last else None,
    }  # fmt: skip
