"""What a brand's posts have in common when they do well, from stored numbers only.

- A post is measured at the same age as the others: its reading closest to 1, 3, 7 and 28 days.
  Without a reading near that age the number is null, never 0 and never estimated.
- It is compared only with posts of the same account and type, because every platform counts
  differently. `index` is its views at seven days divided by the median of those peers.
- A pattern needs three posts on both sides, 1.5 times the median, and the better group has to win
  three of four direct comparisons, so that one lucky post is not a pattern.
- These are fixed rules. No model is involved, and nothing here says why a post did well.
"""

from __future__ import annotations

import re
import uuid
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from statistics import median
from typing import Any

from sqlalchemy import Float, cast, column, func, select, values
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.studio import (
    StudioApproval,
    StudioAsset,
    StudioPostInsight,
    StudioPublication,
    StudioSocialAccount,
)
from app.studio.calendar import IST, TIMEZONE
from app.studio.publications import destination_of
from app.studio.weekly import MIN_POSTS, MIN_RATIO, engagement, with_interactions

MAX_POSTS = 2000
# Age in days: how far from it a reading may be. Reads are six-hourly, then daily, then weekly.
AGES: dict[int, tuple[float, float]] = {1: (0.75, 1.5), 3: (2.4, 3.7), 7: (6, 9), 28: (26, 35)}
MAIN_AGE = 7
MIN_WINS = 0.75
# A post this much above its peers is worth using on another platform.
REUSE_INDEX = 1.5
SHOWN = 5
NOTES = (
    "A null number was not available from the platform; it is not 0.",
    "Posts are compared within one account and post type only.",
    "A pattern is a coincidence of numbers, not a reason. Several are looked at, so some appear by "
    "chance; try one again before relying on it.",
    "Stories can be read for 24 hours only and are left out of patterns.",
)
TAG = re.compile(r"#\w+")
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


@dataclass(slots=True)
class Post:
    id: uuid.UUID
    project_id: str
    account_id: uuid.UUID
    platform: str
    post_type: str
    title: str
    permalink: str | None
    published_at: datetime
    # As approved for this destination. `seconds` is None for a post without a video.
    caption: str
    seconds: float | None
    cover: bool
    at: dict[int, dict[str, Any]] = field(default_factory=dict)
    index: float | None = None
    peers: int = 0

    def views(self, age: int = MAIN_AGE) -> float | None:
        return self.at.get(age, {}).get("views")


def _hour(p: Post) -> str:
    h = p.published_at.astimezone(IST).hour
    return "night" if h < 6 else "morning" if h < 12 else "afternoon" if h < 17 else "evening"


def _length(p: Post) -> str | None:
    if p.seconds is None:
        return None
    return next(
        (name for top, name in ((15, "up to 15 s"), (30, "15-30 s"), (60, "30-60 s"))
         if p.seconds <= top + 0.05), "over 60 s",
    )  # fmt: skip


def _caption(p: Post) -> str:
    n = len(TAG.sub("", p.caption).strip())
    return "none" if not n else "up to 125" if n <= 125 else "126-500" if n <= 500 else "over 500"


def _tags(p: Post) -> str:
    n = len(TAG.findall(p.caption))
    return "none" if not n else "1-5" if n <= 5 else "over 5"


# What is known for certain about every post. Nothing here is guessed from the picture.
FACETS: dict[str, Callable[[Post], str | None]] = {
    "weekday": lambda p: WEEKDAYS[p.published_at.astimezone(IST).weekday()],
    "time_of_day": _hour,
    "length": _length,
    "caption_length": _caption,
    "hashtags": _tags,
    "question_in_title": lambda p: "yes" if "?" in p.title else "no",
    "cover": lambda p: None if p.seconds is None else "yes" if p.cover else "no",
}


def rate(posts: Sequence[Post]) -> None:
    """Set every post's index against its peers: the other posts of its account and type."""
    groups: dict[tuple[uuid.UUID, str], list[Post]] = defaultdict(list)
    for p in posts:
        if p.views() is not None and p.post_type != "story":
            groups[p.account_id, p.post_type].append(p)
    for own in groups.values():
        for p in own:
            others = [v for o in own if o is not p and (v := o.views()) is not None]
            p.peers = len(others)
            if len(others) >= MIN_POSTS and (mid := median(others)) > 0:
                p.index = round((p.views() or 0) / mid, 2)


def wins(a: Sequence[float], b: Sequence[float]) -> float:
    """How often a value of `a` is above one of `b`; a tie is half a win."""
    return sum((x > y) + (x == y) / 2 for x in a for y in b) / (len(a) * len(b))


def patterns(posts: Sequence[Post]) -> list[dict[str, Any]]:
    """Each value of a facet against all other posts of the same account and type."""
    groups: dict[tuple[str, uuid.UUID, str], list[Post]] = defaultdict(list)
    for p in posts:
        if p.views() is not None and p.post_type != "story":
            groups[p.platform, p.account_id, p.post_type].append(p)
    out: list[dict[str, Any]] = []
    for (platform, account, kind), own in sorted(groups.items(), key=lambda g: str(g[0])):
        for facet, of in FACETS.items():
            known: dict[str, list[float]] = defaultdict(list)
            for p in own:
                if (value := of(p)) is not None and (v := p.views()) is not None:
                    known[value].append(v)
            for value, have in known.items():
                rest = [v for k, vs in known.items() if k != value for v in vs]
                if len(have) < MIN_POSTS or len(rest) < MIN_POSTS or (low := median(rest)) <= 0:
                    continue
                ratio, share = median(have) / low, wins(have, rest)
                if ratio >= MIN_RATIO and share >= MIN_WINS:
                    out.append(
                        {
                            "platform": platform, "account_id": account, "post_type": kind,
                            "facet": facet, "value": value, "ratio": round(ratio, 2),
                            "wins": round(share, 2), "posts": len(have), "other_posts": len(rest),
                            "median_views": median(have), "other_median_views": low,
                        }
                    )  # fmt: skip
    return sorted(out, key=lambda x: (-x["wins"], -x["ratio"], x["facet"], x["value"]))


def reusable(posts: Sequence[Post], used: set[tuple[str, str]], have: set[str]) -> list[Any]:
    """Good posts whose project was never planned for another platform the brand has connected.
    `used` holds (project, platform)."""
    best: dict[str, Post] = {}
    for p in posts:
        if p.index is not None and p.index >= REUSE_INDEX:
            old = best.get(p.project_id)
            if old is None or (old.index or 0) < p.index:
                best[p.project_id] = p
    out = [
        {"publication_id": p.id, "project_id": pid, "title": p.title, "platform": p.platform,
         "index": p.index, "missing_platforms": missing}
        for pid, p in best.items()
        if (missing := sorted(x for x in have if (pid, x) not in used))
    ]  # fmt: skip
    return sorted(out, key=lambda x: (-float(str(x["index"])), str(x["project_id"])))[:SHOWN]


def _out(p: Post) -> dict[str, Any]:
    main = with_interactions(p.platform, p.at.get(MAIN_AGE, {}))
    return {
        "publication_id": p.id, "project_id": p.project_id, "account_id": p.account_id,
        "platform": p.platform, "post_type": p.post_type, "title": p.title,
        "permalink": p.permalink, "published_at": p.published_at,
        "views": {str(a): p.views(a) for a in AGES},
        "engagement": engagement(main), "index": p.index, "peers": p.peers,
        "facts": {k: v for k, of in FACETS.items() if (v := of(p)) is not None},
    }  # fmt: skip


async def _readings(db: AsyncSession, posts: dict[uuid.UUID, Post]) -> None:
    """For every post and age, the reading that is closest to it."""
    i, p = StudioPostInsight, StudioPublication
    ages = values(column("age", Float), column("low", Float), column("high", Float), name="ages")
    ages = ages.data([(float(a), float(lo), float(hi)) for a, (lo, hi) in AGES.items()])
    old = cast(func.extract("epoch", i.observed_at - p.published_at), Float) / 86400
    rows = await db.execute(
        select(i.publication_id, ages.c.age, i.metrics)
        .join(p, p.id == i.publication_id)
        .join(ages, old.between(ages.c.low, ages.c.high))
        .where(i.publication_id.in_(posts))
        .distinct(i.publication_id, ages.c.age)
        .order_by(i.publication_id, ages.c.age, func.abs(old - ages.c.age))
    )
    for pid, age, metrics in rows:
        posts[pid].at[int(age)] = metrics


def _sent(p: StudioPublication, artifact: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """(the approved destination, the id of the video it shows)."""
    own: dict[str, Any] = destination_of(artifact, p.account_id) or {}
    if p.post_type not in ("reel", "video", "short", "story"):
        return own, None  # a carousel, image or text post does not show the project's video
    video = (own.get("media") or [None])[0] or artifact.get("video") or {}
    return own, video.get("assetId")


async def _lengths(
    db: AsyncSession, brand: str, videos: set[tuple[str, str | None]]
) -> dict[tuple[str, str | None], float]:
    a = StudioAsset
    rows = await db.execute(
        select(a.project_id, a.id, a.meta).where(
            a.brand_id == brand, a.project_id.in_({p for p, _ in videos}),
            a.id.in_({v for _, v in videos if v}),
        )
    )  # fmt: skip
    return {
        (pid, aid): float(facts["seconds"])
        for pid, aid, meta in rows
        if (facts := (meta or {}).get("media") or {}).get("kind") == "video"
        and facts.get("seconds")
    }


async def build(
    db: AsyncSession, brand: str, now: datetime, days: int, platform: str | None = None
) -> dict[str, Any]:
    p, a = StudioPublication, StudioApproval
    query = (
        select(p, a.artifact)
        .join(a, a.id == p.approval_id)
        .where(
            p.brand_id == brand, p.status == "published",
            p.published_at >= now - timedelta(days=days), p.published_at <= now,
        )
        .order_by(p.published_at.desc(), p.id)
        .limit(MAX_POSTS + 1)
    )  # fmt: skip
    if platform is not None:
        query = query.where(p.platform == platform)
    rows = (await db.execute(query)).all()
    sent = {x.id: _sent(x, artifact) for x, artifact in rows[:MAX_POSTS]}
    lengths = await _lengths(
        db, brand, {(x.project_id, sent[x.id][1]) for x, _ in rows[:MAX_POSTS]}
    )
    posts: dict[uuid.UUID, Post] = {}
    for x, artifact in rows[:MAX_POSTS]:
        assert x.published_at is not None
        own, video = sent[x.id]
        seconds = lengths.get((x.project_id, video))
        posts[x.id] = Post(
            x.id, x.project_id, x.account_id, x.platform, x.post_type, own.get("title") or x.title,
            x.permalink, x.published_at, own.get("caption") or "", seconds,
            bool(artifact.get("cover")),
        )  # fmt: skip
    await _readings(db, posts)
    every = list(posts.values())
    rate(every)
    s = StudioSocialAccount
    have = set(
        await db.scalars(select(s.platform).where(s.brand_id == brand, s.status == "connected"))
    )
    used = {
        (pid, name)
        for pid, name in await db.execute(
            select(p.project_id, p.platform).where(
                p.brand_id == brand, p.status != "cancelled",
                p.project_id.in_({x.project_id for x in every}),
            )
        )
    }  # fmt: skip
    ripe = [x for x in every if now - x.published_at >= timedelta(days=AGES[MAIN_AGE][0])]
    ranked = sorted((x for x in every if x.index is not None), key=lambda x: -(x.index or 0))
    return {
        "days": days,
        "timezone": TIMEZONE,
        "truncated": len(rows) > MAX_POSTS,
        "posts_total": len(every),
        "posts_too_young": len(every) - len(ripe),
        "posts_known": sum(x.views() is not None for x in every),
        "posts_unknown": sum(x.views() is None for x in ripe),
        "posts_rated": len(ranked),
        "best": [_out(x) for x in ranked[:SHOWN]],
        # Never the same post in both lists.
        "weakest": [_out(x) for x in ranked[SHOWN:][-SHOWN:][::-1]],
        "patterns": patterns(every),
        "reuse": reusable(every, used, have),
        "notes": list(NOTES),
    }
