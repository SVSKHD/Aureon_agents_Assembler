"""Reading what the platforms report about published posts and connected accounts.

The existing scheduler calls `pull` every hour. Each run reads a limited number of posts, taking
the brands in turn. A post that fails is tried later and later, so posts that always fail (deleted
ones, for example) can never use up every run (D2 of the PR #111 review).

A row is stored only when the platform returned numbers. No row = not known.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from functools import partial
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import get_logger
from app.models.studio import (
    StudioAccountInsight,
    StudioPostInsight,
    StudioPublication,
    StudioSocialAccount,
)
from app.services.app_settings import Cipher
from app.studio.calendar import IST
from app.studio.credentials import Tokens, unseal
from app.studio.errors import StudioError
from app.studio.platforms import platform_for
from app.studio.platforms.base import AuthExpired, Http, Metrics, Platform, PlatformError, Temporary
from app.studio.settings import StudioSettings

log = get_logger("studio.insights")
Row = StudioPublication | StudioSocialAccount
Store = Callable[[AsyncSession], Awaitable[None]]
POSTS_PER_RUN = 60
FIRST_READ = timedelta(hours=1)
KEEP_READING = timedelta(days=90)
STORY_LIFE = timedelta(hours=24)
# Daily reads happen late in the IST day, so that a week's last read is close to its end.
DAILY_AT = time(22, 10)
MAX_BACKOFF = timedelta(days=7)
# The permission each platform needs, as this server asks for it when an account is connected.
SCOPES = {
    "instagram": "instagram_business_manage_insights",
    "threads": "threads_manage_insights",
    "youtube": "https://www.googleapis.com/auth/yt-analytics.readonly",
}


def next_read(now: datetime, published_at: datetime | None, story: bool = False) -> datetime:
    """When to read again after a success. None = an account, read daily."""
    if story:
        return now + timedelta(hours=4)
    age = now - published_at if published_at else timedelta(days=1)
    if age < timedelta(days=1):
        return now + timedelta(hours=6)
    local = now.astimezone(IST)
    at = datetime.combine(local.date(), DAILY_AT, IST)
    if at <= local:
        at += timedelta(days=1)
    return at + timedelta(days=6 if age >= timedelta(days=35) else 0)


def backoff(failures: int, temporary: bool, retry_after: int | None) -> timedelta:
    """`failures` includes this one."""
    base = timedelta(hours=1 if temporary else 6)
    return max(
        min(base * 2 ** min(failures - 1, 10), MAX_BACKOFF), timedelta(seconds=retry_after or 0)
    )


@dataclass(slots=True)
class Login:
    account: StudioSocialAccount
    platform: Platform
    tokens: Tokens


@dataclass(slots=True)
class Reader:
    maker: async_sessionmaker[AsyncSession]
    studio: StudioSettings
    cipher: Cipher | None
    http: Http
    count: dict[str, int] = field(
        default_factory=lambda: {"posts": 0, "accounts": 0, "no_data": 0, "failed": 0}
    )

    async def login(self, a: StudioSocialAccount) -> Login:
        # Threads does not list what was granted, and an empty list says nothing either.
        if a.scopes and SCOPES[a.platform] not in a.scopes:
            raise StudioError(
                409, "insights_not_allowed", "Reconnect the account and allow insights."
            )
        platform = platform_for(a.platform, self.studio, self.http)
        tokens = unseal(self.cipher, a)
        if a.platform == "youtube":  # its access token lives for an hour
            tokens, _ = await platform.refresh(tokens)
        return Login(a, platform, tokens)

    async def _done(
        self, row: Row,
        store: Store | None, again: datetime,
    ) -> None:  # fmt: skip
        async with self.maker() as db, db.begin():
            current: Row | None = await db.get(type(row), row.id, with_for_update=True)
            if current is None:
                return
            if store is not None:
                await store(db)
                self.count["posts" if isinstance(row, StudioPublication) else "accounts"] += 1
            else:
                self.count["no_data"] += 1
            current.insights_failures = 0
            current.insights_error = None if store is not None else "no_data_yet"
            current.insights_next_at = again

    async def failed(self, row: Row, now: datetime, exc: Exception) -> None:
        code = getattr(exc, "code", "invalid_answer")
        self.count["failed"] += 1
        async with self.maker() as db, db.begin():
            current: Row | None = await db.get(type(row), row.id, with_for_update=True)
            if current is None:
                return
            current.insights_failures = min(current.insights_failures + 1, 1000)
            current.insights_error = str(code)[:64]
            current.insights_next_at = now + backoff(
                current.insights_failures, isinstance(exc, Temporary),
                getattr(exc, "retry_after", None),
            )  # fmt: skip
        log.warning("studio_insights_failed", id=str(row.id), code=str(code)[:64])

    async def read(
        self,
        row: Row,
        ask: Callable[[], Awaitable[Store | None]],
        again: datetime,
        now: datetime,
    ) -> bool:
        """One platform read and its result. False = leave this account alone for this run."""
        try:
            store = await ask()
        except (PlatformError, StudioError) as exc:
            await self.failed(row, now, exc)
            return not isinstance(exc, Temporary | AuthExpired | StudioError)
        except (KeyError, ValueError, TypeError, AttributeError, IndexError) as exc:
            await self.failed(row, now, exc)
            return True
        await self._done(row, store, again)
        return True


async def _due(
    db: AsyncSession, limit: int
) -> tuple[list[StudioSocialAccount], list[StudioPublication]]:
    a, p = StudioSocialAccount, StudioPublication
    when = func.coalesce(p.insights_next_at, p.published_at + FIRST_READ)
    age = func.now() - p.published_at
    ranked = (
        select(
            p.id,
            func.row_number().over(partition_by=p.brand_id, order_by=(when, p.id)).label("turn"),
            when.label("due"),
        )
        .join(a, a.id == p.account_id)
        .where(
            p.status == "published",
            p.post_id.is_not(None),
            a.status == "connected",
            when <= func.now(),
            or_(and_(p.post_type == "story", age < STORY_LIFE),
                and_(p.post_type != "story", age < KEEP_READING)),
        )
        .subquery()
    )  # fmt: skip
    posts = await db.scalars(
        select(p)
        .join(ranked, ranked.c.id == p.id)
        .order_by(ranked.c.turn, ranked.c.due, p.id)
        .limit(limit)
    )
    accounts = await db.scalars(
        select(a).where(
            a.status == "connected",
            a.platform != "youtube",
            or_(a.insights_next_at.is_(None), a.insights_next_at <= func.now()),
        )
    )
    return list(accounts), list(posts)


def _post_row(pub: uuid.UUID, at: datetime, m: Metrics) -> Store:
    async def store(db: AsyncSession) -> None:
        db.add(StudioPostInsight(publication_id=pub, observed_at=at, metrics=m))

    return store


async def save_account(
    db: AsyncSession, account: uuid.UUID, first: date, last: date, metrics: dict[str, Any]
) -> None:
    row = insert(StudioAccountInsight).values(
        account_id=account, starts_on=first, ends_on=last, metrics=metrics
    )
    await db.execute(
        row.on_conflict_do_update(
            index_elements=["account_id", "starts_on", "ends_on"],
            set_={"metrics": row.excluded.metrics, "observed_at": func.now()},
        )
    )


async def pull(
    maker: async_sessionmaker[AsyncSession], studio: StudioSettings, cipher: Cipher | None,
    http: Http, limit: int = POSTS_PER_RUN,
) -> dict[str, int]:  # fmt: skip
    """Read the posts and follower counts that are due."""
    reader = Reader(maker, studio, cipher, http)
    async with maker() as db:
        accounts, posts = await _due(db, limit)
        ids = {p.account_id for p in posts} - {a.id for a in accounts}
        more = await db.scalars(select(StudioSocialAccount).where(StudioSocialAccount.id.in_(ids)))
        every = [*accounts, *more]
    due = {a.id for a in accounts}
    for a in every:
        now = datetime.now(UTC)
        own = [p for p in posts if p.account_id == a.id]
        try:
            login = await reader.login(a)
        except (PlatformError, StudioError, KeyError, ValueError, TypeError) as exc:
            for row in [*([a] if a.id in due else []), *own]:
                await reader.failed(row, now, exc)
            continue
        if a.id in due:
            day = now.astimezone(IST).date()

            async def followers(x: Login = login, day: date = day) -> Store | None:
                n = await x.platform.followers(x.account.external_id, x.tokens)
                if n is None:
                    return None
                return partial(
                    save_account, account=x.account.id, first=day, last=day,
                    metrics={"followers_count": n},
                )  # fmt: skip

            if not await reader.read(a, followers, next_read(now, None), now):
                continue
        for p in own:
            now = datetime.now(UTC)
            assert p.published_at is not None and p.post_id is not None

            async def numbers(
                x: Login = login, p: StudioPublication = p, now: datetime = now
            ) -> Store | None:
                assert p.published_at is not None and p.post_id is not None
                m = await x.platform.post_insights(p.post_id, p.post_type, p.published_at, x.tokens)
                return _post_row(p.id, now, m) if m else None

            again = next_read(now, p.published_at, p.post_type == "story")
            if not await reader.read(p, numbers, again, now):
                break
    return reader.count
