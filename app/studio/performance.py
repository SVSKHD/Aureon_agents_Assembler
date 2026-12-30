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

import uuid
from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime, timedelta
from statistics import median
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.studio import StudioPublication, StudioSocialAccount
from app.studio.calendar import TIMEZONE
from app.studio.history import AGES, FACETS, MAIN_AGE, MIN_POSTS, Post, comparisons, load
from app.studio.weekly import MIN_RATIO, engagement, with_interactions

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


def rate(posts: Sequence[Post]) -> None:
    """Set every post's index against its peers: the other posts of its account and type."""
    groups: dict[tuple[str, uuid.UUID | None, str], list[Post]] = defaultdict(list)
    for p in posts:
        if p.views() is not None and p.post_type != "story":
            groups[p.platform, p.account_id, p.post_type].append(p)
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
    groups: dict[tuple[str, uuid.UUID | None, str], list[Post]] = defaultdict(list)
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
        if p.project_id is not None and p.index is not None and p.index >= REUSE_INDEX:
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
        "publication_id": None if p.content_id else p.id, "content_id": p.content_id,
        "project_id": p.project_id, "account_id": p.account_id, "platform": p.platform,
        "post_type": p.post_type, "title": p.title,
        "permalink": p.permalink, "published_at": p.published_at,
        "views": {str(a): p.views(a) for a in AGES},
        "engagement": engagement(main), "index": p.index, "peers": p.peers,
        "facts": {k: v for k, of in FACETS.items() if (v := of(p)) is not None},
    }  # fmt: skip


async def build(
    db: AsyncSession, brand: str, now: datetime, days: int, platform: str | None = None,
    scanned: bool = False,
) -> dict[str, Any]:  # fmt: skip
    p = StudioPublication
    every, truncated = await load(
        db, brand, now - timedelta(days=days), now, platform=platform, scanned=scanned
    )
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
                p.project_id.in_({x.project_id for x in every if x.project_id}),
            )
        )
    }  # fmt: skip
    ripe = [x for x in every if now - x.published_at >= timedelta(days=AGES[MAIN_AGE][0])]
    ranked = sorted((x for x in every if x.index is not None), key=lambda x: -(x.index or 0))
    return {
        "days": days,
        "timezone": TIMEZONE,
        "truncated": truncated,
        "posts_total": len(every),
        "posts_too_young": len(every) - len(ripe),
        "posts_known": sum(x.views() is not None for x in every),
        "posts_unknown": sum(x.views() is None for x in ripe),
        "posts_rated": len(ranked),
        "best": [_out(x) for x in ranked[:SHOWN]],
        # Never the same post in both lists.
        "weakest": [_out(x) for x in ranked[SHOWN:][-SHOWN:][::-1]],
        "patterns": patterns(every),
        "comparisons": comparisons(every),
        "reuse": reusable(every, used, have),
        "notes": list(NOTES),
    }
