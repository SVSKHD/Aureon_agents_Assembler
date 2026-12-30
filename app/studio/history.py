"""A brand's published posts with their numbers, for the performance page and the weekly report.

Two sources, never counted twice: posts that Studio published, and posts that were published
elsewhere and found by a content scan (app/studio/discovery.py). A number that no source has
stays unknown.
"""

from __future__ import annotations

import re
import uuid
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from statistics import median
from typing import Any

from sqlalchemy import Float, cast, column, func, select, values
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.studio import (
    StudioApproval,
    StudioAsset,
    StudioContentItem,
    StudioPostInsight,
    StudioProject,
    StudioPublication,
)
from app.studio.calendar import IST
from app.studio.publications import destination_of

MAX_POSTS = 2000
# How many posts a group needs before it says anything.
MIN_POSTS = 3
# Age in days: how far from it a reading may be. Reads are six-hourly, then daily, then weekly.
AGES: dict[int, tuple[float, float]] = {1: (0.75, 1.5), 3: (2.4, 3.7), 7: (6, 9), 28: (26, 35)}
MAIN_AGE = 7
TAG = re.compile(r"#\w+")
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
# What a person, or the plan of the production folder, says about a post.
LABELS = ("topic", "format", "hook")
COMPARED = (*LABELS, "time_of_day", "weekday")


@dataclass(slots=True)
class Post:
    id: uuid.UUID
    project_id: str | None
    account_id: uuid.UUID | None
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
    labels: dict[str, str] = field(default_factory=dict)
    # Only for a post found by a scan: the item it belongs to. `id` is then not a publication.
    content_id: uuid.UUID | None = None
    post_id: str | None = None
    # (when, numbers), oldest first; filled for scanned posts only.
    readings: list[tuple[datetime, dict[str, Any]]] = field(default_factory=list)

    def views(self, age: int = MAIN_AGE) -> float | None:
        return self.at.get(age, {}).get("views")


def part_of_day(at: datetime) -> str:
    h = at.astimezone(IST).hour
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
    "time_of_day": lambda p: part_of_day(p.published_at),
    "length": _length,
    "caption_length": _caption,
    "hashtags": _tags,
    "question_in_title": lambda p: "yes" if "?" in p.title else "no",
    "cover": lambda p: None if p.seconds is None else "yes" if p.cover else "no",
    "topic": lambda p: p.labels.get("topic"),
    "format": lambda p: p.labels.get("format"),
    "hook": lambda p: p.labels.get("hook"),
}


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


async def _own(
    db: AsyncSession, brand: str, since: datetime, until: datetime, platform: str | None
) -> tuple[list[Post], bool]:
    """Posts that Studio published, newest first; True when there were more than it reads."""
    p, a, j = StudioPublication, StudioApproval, StudioProject
    query = (
        select(p, a.artifact, j.labels)
        .join(a, a.id == p.approval_id)
        .join(j, (j.brand_id == p.brand_id) & (j.id == p.project_id))
        .where(
            p.brand_id == brand, p.status == "published",
            p.published_at >= since, p.published_at <= until,
        )
        .order_by(p.published_at.desc(), p.id)
        .limit(MAX_POSTS + 1)
    )  # fmt: skip
    if platform is not None:
        query = query.where(p.platform == platform)
    rows = (await db.execute(query)).all()
    sent = {x.id: _sent(x, artifact) for x, artifact, _ in rows[:MAX_POSTS]}
    lengths = await _lengths(
        db, brand, {(x.project_id, sent[x.id][1]) for x, _, _ in rows[:MAX_POSTS]}
    )
    posts: dict[uuid.UUID, Post] = {}
    for x, artifact, labels in rows[:MAX_POSTS]:
        assert x.published_at is not None
        own, video = sent[x.id]
        posts[x.id] = Post(
            x.id, x.project_id, x.account_id, x.platform, x.post_type, own.get("title") or x.title,
            x.permalink, x.published_at, own.get("caption") or "",
            lengths.get((x.project_id, video)), bool(artifact.get("cover")), labels=dict(labels),
        )  # fmt: skip
    await _readings(db, posts)
    return list(posts.values()), len(rows) > MAX_POSTS


def scanned_posts(item: StudioContentItem) -> list[Post]:
    """The published posts of one scanned item, with the readings that were found with it."""
    out = []
    for x in item.posts:
        if x["status"] != "published" or not x["published_at"]:
            continue
        at = datetime.fromisoformat(x["published_at"])
        kind = {"instagram": "reel", "threads": "text"}.get(x["platform"], "video")
        if x["platform"] == "youtube" and "/shorts/" in (x["url"] or ""):
            kind = "short"
        if item.details.get("picture"):
            kind = "image"
        p = Post(
            uuid.uuid5(item.id, f"{x['platform']} {x['post_id']}"), None, None, x["platform"],
            kind, item.title, x["url"], at, item.caption, item.seconds,
            any(f["role"] == "cover" for f in item.files), labels=dict(item.labels),
            content_id=item.id, post_id=x["post_id"],
        )  # fmt: skip
        p.readings = sorted(
            (datetime.fromisoformat(r["observed_at"]), r["metrics"])
            for r in item.readings
            if r["platform"] == x["platform"]
        )
        for age, (low, high) in AGES.items():
            near = [
                (abs(old - age), n)
                for n, (seen, _) in enumerate(p.readings)
                if low <= (old := (seen - at).total_seconds() / 86400) <= high
            ]
            if near:
                p.at[age] = p.readings[min(near)[1]][1]
        out.append(p)
    return out


async def _scanned(
    db: AsyncSession, brand: str, since: datetime, until: datetime, platform: str | None
) -> list[Post]:
    c, p = StudioContentItem, StudioPublication
    items = await db.scalars(
        select(c).where(c.brand_id == brand, func.jsonb_array_length(c.posts) > 0).order_by(c.id)
    )
    found = [
        x
        for item in items
        for x in scanned_posts(item)
        if since <= x.published_at <= until and platform in (None, x.platform)
    ]
    known = set(
        (await db.execute(
            select(p.platform, p.post_id).where(
                p.brand_id == brand, p.post_id.in_({x.post_id for x in found})
            )
        )).tuples()
    )  # fmt: skip
    once: dict[tuple[str, str | None], Post] = {}
    for x in found:  # the same post can be described in two folders
        if (x.platform, x.post_id) not in known:
            once.setdefault((x.platform, x.post_id), x)
    return list(once.values())


async def load(
    db: AsyncSession, brand: str, since: datetime, until: datetime, *,
    platform: str | None = None, scanned: bool,
) -> tuple[list[Post], bool]:  # fmt: skip
    """(posts, newest first; whether older ones were left out)."""
    posts, cut = await _own(db, brand, since, until, platform)
    if scanned:
        posts += await _scanned(db, brand, since, until, platform)
        posts.sort(key=lambda x: x.published_at, reverse=True)
    return posts[:MAX_POSTS], cut or len(posts) > MAX_POSTS


def comparisons(posts: Sequence[Post]) -> list[dict[str, Any]]:
    """Views at seven days per topic, format, opening, time of day and weekday, for every account
    and post type. Shown also while there are too few posts, and then says so."""
    groups: dict[tuple[Any, ...], dict[str, list[float | None]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for p in posts:
        if p.post_type == "story":
            continue
        for facet in COMPARED:
            if (value := FACETS[facet](p)) is not None:
                key = (p.platform, str(p.account_id or ""), p.post_type, COMPARED.index(facet))
                groups[key][value].append(p.views())
    out: list[dict[str, Any]] = []
    for (platform, account, kind, facet_no), by in sorted(groups.items()):
        rows: list[dict[str, Any]] = []
        for value, seen in by.items():
            have = [v for v in seen if v is not None]
            rows.append(
                {"value": value, "posts": len(seen), "posts_known": len(have),
                 "median_views": median(have) if have else None, "enough": len(have) >= MIN_POSTS}
            )  # fmt: skip
        rows.sort(key=lambda r: (-(r["median_views"] or -1), str(r["value"])))
        out.append(
            {"platform": platform, "account_id": account or None, "post_type": kind,
             "facet": COMPARED[facet_no], "values": rows,
             "comparable": sum(bool(r["enough"]) for r in rows) >= 2}
        )  # fmt: skip
    return out
