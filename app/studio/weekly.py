"""One report per brand and week (Monday to Sunday, IST), computed from stored numbers only.

- A post's result for the week is its last reading in the week minus its last reading before it.
  Without the earlier reading the result is null, except for a post published in the week, which
  started at 0. An unknown result is counted as unknown, never as 0.
- A total is the sum of the known results, next to how many posts it leaves out. Reach is not
  added up: the same person can be reached by two posts.
- Recommendations are fixed rules with the numbers they rest on. No model writes them, and with
  too few posts there are none.
- Platforms deliver late, so the report is provisional until four days after the week.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, timedelta
from statistics import median
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import get_logger
from app.models.studio import (
    StudioAccountInsight,
    StudioBrand,
    StudioPostInsight,
    StudioPublication,
    StudioSocialAccount,
    StudioWeeklyReport,
)
from app.services.app_settings import Cipher
from app.studio import calendar
from app.studio.calendar import IST, TIMEZONE, midnight
from app.studio.errors import StudioError
from app.studio.insights import KEEP_READING, Reader, save_account
from app.studio.platforms.base import Http, PlatformError
from app.studio.settings import StudioSettings

log = get_logger("studio.weekly")
WEEK = timedelta(days=7)
FINAL_AFTER = timedelta(days=4)
# A reading this close to the end of the week covers it.
FRESH = timedelta(hours=30)
COUNTS = (
    "views", "reach", "likes", "comments", "saves", "shares", "reposts", "quotes",
    "interactions", "follows", "profile_visits", "watch_minutes", "followers_gained",
    "followers_lost",
)  # fmt: skip
SUMMED = ("views", "interactions", "watch_minutes")
# (name, unit, note). Unit None: the platform does not state one.
MEASURES = (
    ("average_view_seconds", "seconds", None),
    ("average_view_percent", "percent", None),
    ("ig_avg_watch_time", None, "As Instagram returns it; it documents no unit."),
    ("ig_total_watch_time", None, "As Instagram returns it; it documents no unit."),
    ("ig_skip_rate", None, "Share of views skipped in the first 3 seconds, an estimate."),
)
# The platforms that give no total of interactions: which counts make it.
PARTS = {
    "threads": ("likes", "comments", "reposts", "quotes", "shares"),
    "youtube": ("likes", "comments", "shares"),
}
# Recommendations: how many posts a group needs, and how much better it must do.
MIN_POSTS, MIN_RATIO = 3, 1.5
HISTORY = timedelta(days=56)
NOTES = (
    "A null or missing number was not available from the platform; it is not 0.",
    "Post results are the difference between two readings, so they can miss the last hours of a "
    "week. A negative result is a correction by the platform.",
    "Views and interactions are defined by each platform; compare them within one platform.",
    "Instagram does not state whether an account's reach over several days counts a person once.",
    "YouTube counts in days of US Pacific time.",
)


def last_week(now: datetime) -> date:
    """The Monday of the last complete week."""
    today = now.astimezone(IST).date()
    return today - timedelta(days=today.weekday() + 7)


def with_interactions(platform: str, m: dict[str, Any]) -> dict[str, Any]:
    parts = [m.get(k) for k in PARTS.get(platform, ())]
    if "interactions" in m or not parts or any(v is None for v in parts):
        return m
    return {**m, "interactions": sum(parts)}


def change(
    now: dict[str, Any], before: dict[str, Any] | None, started_at_zero: bool
) -> dict[str, int | float | None]:
    out: dict[str, int | float | None] = {}
    for k in COUNTS:
        a = now.get(k)
        b = before.get(k) if before is not None else (0 if started_at_zero else None)
        out[k] = None if a is None or b is None else round(a - b, 2)
    return out


def engagement(m: dict[str, Any]) -> dict[str, Any] | None:
    """Interactions per person reached, or per view where the platform reports no reach."""
    base = "reach" if m.get("reach") else "views"
    if m.get("interactions") is None or not m.get(base):
        return None
    return {"percent": round(100 * m["interactions"] / m[base], 2), "of": base}


def post_result(
    p: StudioPublication, start: datetime, end: datetime,
    before: StudioPostInsight | None, last: StudioPostInsight | None,
) -> dict[str, Any]:  # fmt: skip
    assert p.published_at is not None
    new = p.published_at >= start
    seen = last is not None and last.observed_at > start
    m = with_interactions(p.platform, last.metrics) if last is not None and seen else {}
    b = with_interactions(p.platform, before.metrics) if before is not None else None
    return {
        "publication_id": str(p.id),
        "project_id": p.project_id,
        "account_id": str(p.account_id),
        "platform": p.platform,
        "post_type": p.post_type,
        "title": p.title,
        "permalink": p.permalink,
        "published_at": p.published_at.isoformat(),
        "new": new,
        "observed_at": last.observed_at.isoformat() if last is not None and seen else None,
        "covers_week": last is not None and last.observed_at >= end - FRESH,
        "week": change(m, b, new),
        "engagement": engagement(m),
        "measures": [
            {"name": n, "value": m[n], "unit": unit, "note": note}
            for n, unit, note in MEASURES
            if n in m
        ],
    }


def totals(posts: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for platform in sorted({p["platform"] for p in posts}):
        own = [p for p in posts if p["platform"] == platform]
        row: dict[str, Any] = {
            "platform": platform,
            "posts": len(own),
            "new_posts": sum(p["new"] for p in own),
        }
        for k in SUMMED:
            known = [p["week"][k] for p in own if p["week"][k] is not None]
            row[k] = {
                "known": round(sum(known), 2) if known else None,
                "posts_known": len(known),
                "posts_unknown": len(own) - len(known),
            }
        out.append(row)
    return out


# --- recommendations ---------------------------------------------------------------------------


def _part_of_day(at: datetime) -> str:
    h = at.astimezone(IST).hour
    return "night" if h < 6 else "morning" if h < 12 else "afternoon" if h < 17 else "evening"


def _best(groups: dict[str, list[float]]) -> tuple[str, str, float, float] | None:
    """(best, worst, their medians) when both have enough posts and differ clearly."""
    ranked = sorted(
        ((median(v), k) for k, v in groups.items() if len(v) >= MIN_POSTS), reverse=True
    )
    if len(ranked) < 2 or ranked[-1][0] <= 0 or ranked[0][0] / ranked[-1][0] < MIN_RATIO:
        return None
    return ranked[0][1], ranked[-1][1], ranked[0][0], ranked[-1][0]


def recommend(
    history: Iterable[tuple[str, str, datetime, float]],
    posts: Sequence[dict[str, Any]],
    unsent: Sequence[StudioPublication],
    accounts: Sequence[dict[str, Any]],
    free: int,
) -> list[dict[str, Any]]:
    """`history`: (platform, post type, published, views in its first week)."""
    out: list[dict[str, Any]] = []

    def add(code: str, text: str, **evidence: Any) -> None:
        out.append({"code": code, "text": text, "evidence": evidence})

    for a in accounts:
        if a["status"] == "needs_reconnect" or a["error"] == "insights_not_allowed":
            add("reconnect", f"Reconnect {a['username']} on {a['platform']}.",
                account_id=a["account_id"], error=a["error"])  # fmt: skip
    if unsent:
        n = len(unsent)
        add("unsent", f"{n} planned post{'s' if n > 1 else ''} did not go out; check the reason.",
            publications=[{"id": str(p.id), "status": p.status, "code": p.error_code}
                          for p in unsent])  # fmt: skip
    if free:
        add("free_slots", f"{free} posting time{'s' if free > 1 else ''} of the week after this "
            "one still had no post.", free=free)  # fmt: skip
    kinds: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    times: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for platform, kind, at, views in history:
        kinds[platform][kind].append(views)
        times[platform][_part_of_day(at)].append(views)
    for platform in sorted(kinds):
        for code, groups, say in (
            ("post_type", kinds[platform], "{} posts get more views than {} posts on {}."),
            ("time_of_day", times[platform],
             "Posts in the {} get more views than in the {} on {}."),
        ):  # fmt: skip
            if (b := _best(groups)) is not None:
                add(code, say.format(b[0], b[1], platform).capitalize(), platform=platform,
                    measure="median views in the first week", better=b[0], worse=b[1],
                    better_views=b[2], worse_views=b[3],
                    posts={k: len(v) for k, v in sorted(groups.items())})  # fmt: skip
    for platform in sorted({p["platform"] for p in posts}):
        own = [p for p in posts if p["platform"] == platform and p["new"]
               and p["week"]["views"] is not None]  # fmt: skip
        if len(own) > MIN_POSTS:
            top = max(own, key=lambda p: p["week"]["views"])
            rest = median(p["week"]["views"] for p in own if p is not top)
            if rest > 0 and top["week"]["views"] / rest >= 2:
                add("follow_up", f"Make a follow-up to “{top['title']}”: it did best on "
                    f"{platform}.", publication_id=top["publication_id"],
                    views=top["week"]["views"], median_of_the_others=rest)  # fmt: skip
    return out


# --- reading the database ----------------------------------------------------------------------


async def _last(
    db: AsyncSession, ids: Sequence[uuid.UUID], until: datetime
) -> dict[uuid.UUID, StudioPostInsight]:
    i = StudioPostInsight
    rows = await db.scalars(
        select(i)
        .where(i.publication_id.in_(ids), i.observed_at <= until)
        .distinct(i.publication_id)
        .order_by(i.publication_id, i.observed_at.desc())
    )
    return {r.publication_id: r for r in rows}


async def _history(
    db: AsyncSession, brand: str, end: datetime
) -> list[tuple[str, str, datetime, float]]:
    """Views at about seven days of age, for the posts of the eight weeks before `end`."""
    p, i = StudioPublication, StudioPostInsight
    age = i.observed_at - p.published_at
    rows = await db.execute(
        select(p.platform, p.post_type, p.published_at, i.metrics["views"].as_float())
        .join(i, i.publication_id == p.id)
        .where(
            p.brand_id == brand,
            p.status == "published",
            p.published_at >= end - HISTORY,
            p.published_at < end,
            age.between(timedelta(days=6), timedelta(days=9)),
            i.metrics.has_key("views"),
        )
        .distinct(p.id)
        .order_by(p.id, func.abs(func.extract("epoch", age - WEEK)))
    )
    return [(a, b, c, d) for a, b, c, d in rows]


async def _accounts(
    db: AsyncSession, brand: str, start: date, failed: dict[uuid.UUID, str]
) -> list[dict[str, Any]]:
    """Every account's own numbers for the week, and its followers at both ends."""
    a, i = StudioSocialAccount, StudioAccountInsight
    last = start + timedelta(days=6)
    accounts = list(
        await db.scalars(
            select(a)
            .where(a.brand_id == brand, a.status != "disconnected")
            .order_by(a.platform, a.username)
        )
    )
    rows = {
        (r.account_id, r.starts_on, r.ends_on): r
        for r in await db.scalars(
            select(i).where(
                i.account_id.in_([x.id for x in accounts]), i.ends_on <= last,
                i.starts_on >= start - timedelta(days=1),
            )
        )
    }  # fmt: skip
    out = []
    for x in accounts:
        week = rows.get((x.id, start, last))
        m = dict(week.metrics) if week else {}
        before = rows.get((x.id, start - timedelta(days=1), start - timedelta(days=1)))
        after = rows.get((x.id, last, last))
        f0 = before.metrics["followers_count"] if before else None
        f1 = after.metrics["followers_count"] if after else None
        gained, lost = m.get("followers_gained"), m.get("followers_lost")
        if x.platform == "youtube":
            growth = gained - lost if gained is not None and lost is not None else None
        else:
            growth = f1 - f0 if f0 is not None and f1 is not None else None
        out.append(
            {
                "account_id": str(x.id), "platform": x.platform, "username": x.username,
                "status": x.status, "error": failed.get(x.id) or x.insights_error,
                "views": m.get("views"), "reach": m.get("reach"),
                "interactions": with_interactions(x.platform, m).get("interactions"),
                "watch_minutes": m.get("watch_minutes"),
                "followers_before": f0, "followers_after": f1, "follower_growth": growth,
                "observed_at": week.observed_at.isoformat() if week else None,
            }
        )  # fmt: skip
    return out


async def build(
    db: AsyncSession, brand: str, start_on: date, failed: dict[uuid.UUID, str] | None = None
) -> dict[str, Any]:
    p = StudioPublication
    start, end = midnight(start_on), midnight(start_on + WEEK)
    rows = list(
        await db.scalars(
            select(p)
            .where(
                p.brand_id == brand, p.status == "published", p.published_at < end,
                p.published_at >= start - KEEP_READING,
            )
            .order_by(p.published_at.desc(), p.id)
        )
    )  # fmt: skip
    unsent = list(
        await db.scalars(
            select(p)
            .where(
                p.brand_id == brand, p.publish_at >= start, p.publish_at < end,
                p.status.in_(("failed", "missed", "needs_review")),
            )
            .order_by(p.publish_at, p.id)
        )
    )  # fmt: skip
    ids = [x.id for x in rows]
    before, last = await _last(db, ids, start), await _last(db, ids, end)
    posts = [post_result(x, start, end, before.get(x.id), last.get(x.id)) for x in rows]
    accounts = await _accounts(db, brand, start_on, failed or {})
    ahead = await calendar.entries(
        db, [brand], start_on + WEEK, start_on + WEEK + timedelta(days=6)
    )
    return {
        "week_start": start_on.isoformat(),
        "week_end": (start_on + timedelta(days=6)).isoformat(),
        "timezone": TIMEZONE,
        "platforms": totals(posts),
        "accounts": accounts,
        "posts": posts,
        "recommendations": recommend(
            await _history(db, brand, end), posts, unsent, accounts, len(ahead["free_slots"])
        ),
        "notes": list(NOTES),
    }


async def _read_week(
    reader: Reader, accounts: Sequence[StudioSocialAccount], start_on: date
) -> dict[uuid.UUID, str]:
    """Ask each account for its week. Returns the error code of those that did not answer."""
    failed: dict[uuid.UUID, str] = {}
    for a in accounts:
        try:
            x = await reader.login(a)
            m = await x.platform.account_insights(
                a.external_id, midnight(start_on), midnight(start_on + WEEK), x.tokens
            )
        except (PlatformError, StudioError) as exc:
            failed[a.id] = exc.code
            continue
        except (KeyError, ValueError, TypeError, AttributeError, IndexError):
            failed[a.id] = "invalid_answer"
            continue
        if m:
            async with reader.maker() as db, db.begin():
                await save_account(db, a.id, start_on, start_on + timedelta(days=6), dict(m))
    return failed


async def run(
    maker: async_sessionmaker[AsyncSession], studio: StudioSettings, cipher: Cipher | None,
    http: Http, now: datetime | None = None,
) -> dict[str, int]:  # fmt: skip
    """Write the reports of the last two weeks that are not final yet. Run daily: a day on which
    the server was off is made up for on the next one."""
    now = now or datetime.now(UTC)
    reader = Reader(maker, studio, cipher, http)
    r, count = StudioWeeklyReport, {"provisional": 0, "final": 0}
    newest = last_week(now)
    for start_on in (newest - WEEK, newest):
        async with maker() as db:
            done = select(r.brand_id).where(r.week_start == start_on, r.final)
            brands = list(
                await db.scalars(
                    select(StudioBrand.id)
                    .where(StudioBrand.enabled, StudioBrand.id.not_in(done))
                    .order_by(StudioBrand.id)
                )
            )
        for brand in brands:
            async with maker() as db:
                accounts = list(
                    await db.scalars(
                        select(StudioSocialAccount).where(
                            StudioSocialAccount.brand_id == brand,
                            StudioSocialAccount.status == "connected",
                            StudioSocialAccount.connected_at < midnight(start_on + WEEK),
                        )
                    )
                )
            failed = await _read_week(reader, accounts, start_on)
            final = now >= midnight(start_on + WEEK) + FINAL_AFTER
            async with maker() as db, db.begin():
                report = await build(db, brand, start_on, failed)
                if not report["posts"] and not report["accounts"]:
                    continue
                row = insert(r).values(
                    brand_id=brand, week_start=start_on, report=report, final=final
                )
                await db.execute(
                    row.on_conflict_do_update(
                        index_elements=["brand_id", "week_start"],
                        set_={"report": row.excluded.report, "final": row.excluded.final,
                              "updated_at": func.now()},
                        where=r.final.is_(False),
                    )
                )  # fmt: skip
            count["final" if final else "provisional"] += 1
            log.info("studio_weekly_report", brand=brand, week=str(start_on), final=final)
    return count
