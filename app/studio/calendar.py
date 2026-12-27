"""The posting calendar: a brand's posts, and the weekly times it still has to fill.

There is no second store to keep in step. A calendar entry *is* the publication, read when it is
asked for, so a cancelled, moved or published post is right at once. A posting slot is only a
plan: a post still needs an approval and a schedule request of its own.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.studio import StudioPostingSlot, StudioPublication, StudioSocialAccount
from app.studio.errors import StudioError

TIMEZONE = "Asia/Kolkata"
IST = ZoneInfo(TIMEZONE)
MAX_DAYS = 62
# A post this close to a slot fills it.
NEAR = timedelta(minutes=45)
# These did not fill it: nothing was posted.
EMPTY = ("cancelled", "failed", "missed")
Slot = tuple[str, int, time]


def midnight(d: date) -> datetime:
    return datetime.combine(d, time(), IST)


async def slots(db: AsyncSession, brands: Sequence[str]) -> list[StudioPostingSlot]:
    s = StudioPostingSlot
    return list(
        await db.scalars(
            select(s)
            .where(s.brand_id.in_(brands))
            .order_by(s.brand_id, s.weekday, s.local_time, s.platform)
        )
    )


async def set_slots(
    db: AsyncSession, brand: str, wanted: Iterable[Slot], actor: uuid.UUID
) -> tuple[list[Slot], list[Slot]]:
    """Replace the brand's weekly times. Returns (added, removed)."""
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('studio.slots'), hashtext(:b))"), {"b": brand}
    )
    want = set(wanted)
    have = {(s.platform, s.weekday, s.local_time) for s in await slots(db, [brand])}
    s = StudioPostingSlot
    for platform, weekday, at in have - want:
        await db.execute(
            delete(s).where(
                s.brand_id == brand, s.platform == platform, s.weekday == weekday,
                s.local_time == at,
            )
        )  # fmt: skip
    for platform, weekday, at in want - have:
        db.add(s(brand_id=brand, platform=platform, weekday=weekday, local_time=at,
                 created_by=actor))  # fmt: skip
    await db.flush()
    return sorted(want - have), sorted(have - want)


def free_slots(
    plan: Iterable[StudioPostingSlot],
    posts: Iterable[tuple[str, str, datetime]],
    first: date,
    last: date,
    now: datetime,
) -> list[dict[str, Any]]:
    """The slots from `first` to `last` that are still ahead and have no post nearby. One post
    fills one slot. `posts` are (brand, platform, time)."""
    left = list(posts)
    out = []
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    plan = list(plan)
    for day in days:
        for s in plan:
            if s.weekday != day.weekday():
                continue
            at = datetime.combine(day, s.local_time, IST)
            near = [p for p in left if p[:2] == (s.brand_id, s.platform) and abs(p[2] - at) <= NEAR]
            if near:
                left.remove(min(near, key=lambda p: abs(p[2] - at)))
            elif at > now:
                out.append({"brand_id": s.brand_id, "platform": s.platform, "at": at})
    return sorted(out, key=lambda x: (x["at"], x["brand_id"], x["platform"]))


async def entries(
    db: AsyncSession, brands: Sequence[str], first: date, last: date
) -> dict[str, Any]:
    if last < first or (last - first).days >= MAX_DAYS:
        raise StudioError(422, "bad_range", f"Ask for 1 to {MAX_DAYS} days.")
    p = StudioPublication
    start, end = midnight(first), midnight(last + timedelta(days=1))
    rows = (
        await db.execute(
            select(p, StudioSocialAccount.username)
            .join(StudioSocialAccount, StudioSocialAccount.id == p.account_id)
            .where(p.brand_id.in_(brands), p.publish_at >= start - NEAR, p.publish_at < end + NEAR)
            .order_by(p.publish_at, p.id)
        )
    ).all()
    posts = [
        {
            "id": x.id, "brand_id": x.brand_id, "project_id": x.project_id, "platform": x.platform,
            "username": username, "post_type": x.post_type, "title": x.title, "status": x.status,
            "at": x.publish_at, "published_at": x.published_at, "permalink": x.permalink,
        }
        for x, username in rows
        if start <= x.publish_at < end
    ]  # fmt: skip
    taken = [(x.brand_id, x.platform, x.publish_at) for x, _ in rows if x.status not in EMPTY]
    plan = await slots(db, brands)
    return {
        "start": first,
        "end": last,
        "timezone": TIMEZONE,
        "posts": posts,
        "free_slots": free_slots(plan, taken, first, last, datetime.now(UTC)),
    }
