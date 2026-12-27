"""What the operational alerts (app/services/alerts.py) say about Studio publishing."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.studio import StudioPublication, StudioSocialAccount
from app.studio.settings import studio_settings

PATH = "/dev/studio"
SEVERITY = {"needs_review": "error", "missed": "warning", "failed": "warning"}


async def collect(
    maker: async_sessionmaker[AsyncSession],
) -> list[tuple[str, str, str, str, str]]:
    """(kind, key, severity, title, detail). Nothing is read while publishing is off."""
    if not studio_settings().STUDIO_PUBLISHING_ENABLED:
        return []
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
        out = [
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
