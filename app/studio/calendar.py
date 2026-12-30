"""The posting calendar: a brand's posts, and the weekly times it still has to fill.

There is no second store to keep in step. A calendar entry *is* the publication, read when it is
asked for, so a cancelled, moved or published post is right at once. A posting slot is only a
plan: a post still needs an approval and a schedule request of its own.
"""

from __future__ import annotations

import uuid
from collections.abc import Container, Iterable, Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.studio import (
    StudioContentItem,
    StudioPostingSlot,
    StudioPublication,
    StudioSocialAccount,
)
from app.studio.errors import StudioError

TIMEZONE = "Asia/Kolkata"
IST = ZoneInfo(TIMEZONE)
MAX_DAYS = 62
# A post this close to a slot fills it.
NEAR = timedelta(minutes=45)
# These did not fill it: nothing was posted.
EMPTY = ("cancelled", "failed", "missed")
Slot = tuple[str, int, time]
Sources = Mapping[str, Container[str]]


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


def file_path(item: StudioContentItem, role: str) -> str | None:
    """The first file of this role that is still there."""
    return next((f["path"] for f in item.files if f["role"] == role and f["available"]), None)


async def external(
    db: AsyncSession, brands: Sequence[str], start: datetime, end: datetime, sources: Sources
) -> list[dict[str, Any]]:
    """Posts from `start` to `end` that production folders outside Studio plan or have sent."""
    # One platform's post can be moved, within its campaign.
    i, away = StudioContentItem, timedelta(days=60)
    rows = await db.scalars(
        select(i).where(
            i.brand_id.in_(brands), i.scheduled_at >= start - away, i.scheduled_at < end + away
        )
    )
    out = []
    for x in rows:
        known = x.source_key.partition(":")[0] in sources.get(x.brand_id, ())
        for p in x.schedule:
            # After a hand-over the folder is not read any more; only what was posted stays.
            if not known and p["state"] != "published":
                continue
            at = datetime.fromisoformat(p["at"]) if p["at"] else x.scheduled_at
            if at is None or not start <= at < end:
                continue
            out.append(
                {"content_id": x.id, "brand_id": x.brand_id,
                 "source": x.source_key.partition(":")[0], "platform": p["platform"],
                 "title": x.title, "state": p["state"], "stage": x.stage, "at": at,
                 "published_at": p["published_at"], "permalink": p["url"], "note": p["note"],
                 "cover_path": file_path(x, "cover") or file_path(x, "image"),
                 "video_path": file_path(x, "video")}
            )  # fmt: skip
    return sorted(out, key=lambda x: (x["at"], x["brand_id"], x["title"], x["platform"]))


async def entries(
    db: AsyncSession, brands: Sequence[str], first: date, last: date, sources: Sources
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
    others = await external(db, brands, start - NEAR, end + NEAR, sources)
    taken += [
        (x["brand_id"], x["platform"], x["at"]) for x in others
        if x["state"] not in ("failed", "missed")
    ]  # fmt: skip
    # Studio may have posted one of them itself; it counts once.
    own = {x["permalink"] for x in posts if x["permalink"]}
    plan = await slots(db, brands)
    return {
        "start": first,
        "end": last,
        "timezone": TIMEZONE,
        "posts": posts,
        "external": [x for x in others if start <= x["at"] < end and x["permalink"] not in own],
        "free_slots": free_slots(plan, taken, first, last, datetime.now(UTC)),
    }
