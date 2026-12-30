"""What the operational alerts (app/services/alerts.py) say about Studio publishing."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.studio import StudioJob, StudioPublication, StudioSocialAccount
from app.studio.copies import KIND as BACKUP
from app.studio.health import WAITS_TOO_LONG, worker_state
from app.studio.settings import studio_settings

PATH = "/dev/studio"
SEVERITY = {"needs_review": "error", "missed": "warning", "failed": "warning"}


async def _backups(
    maker: async_sessionmaker[AsyncSession],
) -> list[tuple[str, str, str, str, str]]:
    async with maker() as db:
        failed = await db.scalars(
            select(StudioJob)
            .where(
                StudioJob.kind == BACKUP, StudioJob.status == "failed",
                StudioJob.finished_at > func.now() - timedelta(days=1),
            )
            .order_by(StudioJob.finished_at.desc())
            .limit(20)
        )  # fmt: skip
        return [
            (
                "studio_backup",
                f"{j.brand_id}:{j.error_code}",
                "error",
                f"Studio media backup: {j.brand_id}",
                f"{j.error or j.error_code or ''} (job {j.id})",
            )
            for j in failed
        ]


async def _not_running(
    maker: async_sessionmaker[AsyncSession],
) -> list[tuple[str, str, str, str, str]]:
    """Work waits and the worker gives no sign of life. A pause by an administrator is no alert."""
    j = StudioJob
    async with maker() as db:
        waiting = await db.scalar(
            select(func.count()).where(
                j.status == "queued", j.run_after < func.now() - WAITS_TOO_LONG
            )
        )
        if not waiting:
            return []
        state, seen = await worker_state(db)
    if state in ("idle", "busy", "paused"):  # it works through a queue
        return []
    since = f"since {seen:%d %b %H:%M} UTC" if seen else "and never did on this server"
    return [
        (
            "studio_worker", "not_running", "error", "Studio worker is not running",
            f"{waiting} jobs wait; the worker gives no sign of life {since}.",
        )
    ]  # fmt: skip


async def collect(
    maker: async_sessionmaker[AsyncSession],
) -> list[tuple[str, str, str, str, str]]:
    """(kind, key, severity, title, detail). Nothing is read for what is switched off."""
    studio = studio_settings()
    out: list[tuple[str, str, str, str, str]] = await _not_running(maker)
    if studio.STUDIO_BACKUP_DIR:
        out += await _backups(maker)
    if not studio.STUDIO_PUBLISHING_ENABLED:
        return out
    async with maker() as db:
        posts = await db.scalars(
            select(StudioPublication)
            .where(
                or_(
                    StudioPublication.status == "needs_review",
                    and_(
                        StudioPublication.status.in_(("missed", "failed")),
                        StudioPublication.updated_at > func.now() - timedelta(days=1),
                    ),
                )
            )
            .order_by(StudioPublication.updated_at.desc())
            .limit(50)
        )
        accounts = await db.scalars(
            select(StudioSocialAccount).where(StudioSocialAccount.status == "needs_reconnect")
        )
        out += [
            (
                "studio_post",
                f"{p.id}:{p.status}:{p.attempts}",
                SEVERITY[p.status],
                f"Studio post {p.status.replace('_', ' ')}: {p.brand_id} on {p.platform}",
                f"{p.title}: {p.error or p.error_code or ''}",
            )
            for p in posts
        ]
        out += [
            (
                "studio_account",
                f"{a.id}:{a.last_error_code}",
                "error",
                f"Reconnect {a.platform} account {a.username} ({a.brand_id})",
                f"The platform refused its login ({a.last_error_code}); posts to it will fail.",
            )
            for a in accounts
        ]
    return out
