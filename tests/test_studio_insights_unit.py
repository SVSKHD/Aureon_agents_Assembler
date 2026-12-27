"""Studio insights without a database: what is read, what stays unknown, and the fixed rules."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import pytest

from app.models.studio import StudioPostingSlot, StudioPostInsight, StudioPublication
from app.studio import calendar, insights, weekly
from app.studio.credentials import Tokens
from app.studio.platforms import insights as names
from app.studio.platforms import platform_for
from app.studio.platforms.base import AuthExpired, Http, Rejected
from app.workers.scheduler import default_jobs
from tests.studio_platforms import FakePlatforms, meta_error
from tests.test_studio_publishing_unit import STUDIO

T = Tokens("tok", "g-refresh")
G = Tokens("g-access", "g-refresh")
WHEN = datetime(2026, 12, 1, tzinfo=UTC)
START, END = calendar.midnight(date(2026, 12, 14)), calendar.midnight(date(2026, 12, 21))
CORE = {"views": 900, "reach": 700, "likes": 50, "comments": 4, "saved": 3, "shares": 2,
        "total_interactions": 59}  # fmt: skip


async def test_instagram_numbers_are_stored_as_reported() -> None:
    fake = FakePlatforms()
    fake.numbers = {**CORE, "reels_skip_rate": 31.5}
    ig = platform_for("instagram", STUDIO, Http(fake.transport))
    m = await ig.post_insights("p1", "reel", WHEN, T)
    assert m == {"views": 900, "reach": 700, "likes": 50, "comments": 4, "saves": 3, "shares": 2,
                 "interactions": 59, "ig_skip_rate": 31.5}  # fmt: skip
    # The refused watch times are missing, not 0, and did not spoil the others.
    fake.numbers = {k: v for k, v in CORE.items() if k != "views"}
    with pytest.raises(Rejected):
        await ig.post_insights("p1", "reel", WHEN, T)
    fake.numbers = dict.fromkeys(CORE)
    assert await ig.post_insights("p1", "reel", WHEN, T) == {}
    assert await ig.followers("178400001", T) == 100
    fake.account_numbers = {"reach": 5000, "views": 9000, "total_interactions": 300}
    week = await ig.account_insights("178400001", START, END, T)
    assert week == {"reach": 5000, "views": 9000, "interactions": 300}
    q = next(a for a in fake.asked if "since" in a)
    assert int(q["until"]) - int(q["since"]) == 7 * 86400 - 1 and q["metric_type"] == "total_value"
    fake.fault("GET", "insights", meta_error(190))
    with pytest.raises(AuthExpired):
        await ig.post_insights("p1", "reel", WHEN, T)


async def test_threads_and_youtube_numbers() -> None:
    fake = FakePlatforms()
    fake.numbers = {"views": 10, "likes": 1, "replies": 2, "reposts": 0, "quotes": 0, "shares": 1}
    th = platform_for("threads", STUDIO, Http(fake.transport))
    assert await th.post_insights("t1", "text", WHEN, T) == {
        "views": 10, "likes": 1, "comments": 2, "reposts": 0, "quotes": 0, "shares": 1
    }  # fmt: skip
    assert await th.followers("555", T) == 100
    yt = platform_for("youtube", STUDIO, Http(fake.transport))
    fake.numbers = {"views": 40, "estimatedMinutesWatched": 12, "averageViewPercentage": 61.2}
    m = await yt.post_insights("v1", "short", WHEN, G)
    assert m == {"views": 40, "watch_minutes": 12, "average_view_percent": 61.2}
    assert (fake.asked[-1]["filters"], fake.asked[-1]["startDate"]) == ("video==v1", "2026-11-30")
    assert await yt.account_insights("UC1", START, END, G) == {}  # no rows yet
    assert (fake.asked[-1]["startDate"], fake.asked[-1]["endDate"]) == ("2026-12-14", "2026-12-20")
    assert await yt.followers("UC1", G) is None


def test_only_real_numbers_are_read() -> None:
    def one(**row: Any) -> dict[str, Any]:
        return names.read_meta({"data": [{"name": "views", **row}]})

    assert one(values=[{"value": 3}, {"value": 4}]) == {"views": 7}
    for bad in ({}, {"values": []}, {"values": [{"value": 3}, {}]}, {"total_value": {}},
                {"total_value": {"value": "7"}}, {"values": [{"value": True}]},
                {"values": [{"value": -1}]}, {"values": [{"value": float("nan")}]}):  # fmt: skip
        assert one(**bad) == {}, bad
    assert one(values=[{"value": 0}]) == {"views": 0}


def test_reading_slows_down_with_age_and_failures() -> None:
    now = datetime(2026, 12, 14, 6, tzinfo=UTC)
    after = lambda **kw: insights.next_read(now, now - timedelta(**kw)) - now  # noqa: E731
    assert after(hours=2) == timedelta(hours=6)
    tonight = datetime(2026, 12, 14, 22, 10, tzinfo=calendar.IST)
    assert insights.next_read(now, now - timedelta(days=3)) == tonight
    assert insights.next_read(tonight, None) == tonight + timedelta(days=1)
    assert after(days=40) > timedelta(days=6)
    waits = [insights.backoff(n, False, None) for n in (1, 2, 3, 50)]
    assert waits == [timedelta(hours=6), timedelta(hours=12), timedelta(days=1), timedelta(days=7)]
    assert insights.backoff(1, True, None) == timedelta(hours=1)
    assert insights.backoff(1, True, 7200) == timedelta(hours=2)


# --- calendar --------------------------------------------------------------------------------


def test_free_slots_are_ist_times_without_a_post() -> None:
    def slot(brand: str, platform: str, day: int, at: str) -> StudioPostingSlot:
        return StudioPostingSlot(
            brand_id=brand, platform=platform, weekday=day, local_time=time.fromisoformat(at)
        )

    ist = lambda d, h, m=0: datetime(2026, 12, d, h, m, tzinfo=calendar.IST)  # noqa: E731
    plan = [slot("svskhd", "instagram", 0, "19:00"), slot("svskhd", "instagram", 0, "19:30"),
            slot("motiondozze", "instagram", 0, "19:00")]  # fmt: skip
    posts = [("svskhd", "instagram", ist(14, 19, 10)), ("svskhd", "threads", ist(14, 19, 30))]
    args = (date(2026, 12, 14), date(2026, 12, 21))
    got = calendar.free_slots(plan, posts, *args, ist(14, 0))
    assert [(s["brand_id"], s["at"]) for s in got] == [
        ("motiondozze", ist(14, 19)), ("svskhd", ist(14, 19, 30)),
        ("motiondozze", ist(21, 19)), ("svskhd", ist(21, 19)), ("svskhd", ist(21, 19, 30)),
    ]  # fmt: skip
    assert len(calendar.free_slots(plan, posts, *args, ist(15, 0))) == 3  # the past is not free


# --- weekly report ---------------------------------------------------------------------------


def _pub(published: datetime, platform: str = "instagram") -> StudioPublication:
    return StudioPublication(
        id=uuid.uuid4(), project_id="p", account_id=uuid.uuid4(), platform=platform,
        post_type="reel", title="T", published_at=published,
    )  # fmt: skip


def _seen(at: datetime, **m: Any) -> StudioPostInsight:
    return StudioPostInsight(observed_at=at, metrics=m)


def test_a_result_needs_a_reading_on_both_sides() -> None:
    old, new = _pub(START - timedelta(days=9)), _pub(START + timedelta(days=1))
    late = END - timedelta(hours=2)

    def week(p: StudioPublication, before: Any, last: Any) -> dict[str, Any]:
        return weekly.post_result(p, START, END, before, last)

    r = week(old, _seen(START, views=100, likes=5), _seen(late, views=160, reach=90))
    assert (r["week"]["views"], r["week"]["likes"], r["week"]["reach"]) == (60, None, None)
    assert r["covers_week"] and not r["new"]
    assert week(old, None, _seen(late, views=160))["week"]["views"] is None
    assert week(new, None, _seen(late, views=160))["week"]["views"] == 160
    # Nothing read in the week: unknown, not unchanged.
    stale = _seen(START - timedelta(hours=1), views=100)
    r = week(old, stale, stale)
    assert r["week"]["views"] is None and r["observed_at"] is None and not r["covers_week"]
    t = _pub(START + timedelta(days=1), "threads")
    full = {"likes": 5, "comments": 1, "reposts": 0, "quotes": 0, "shares": 2, "views": 100}
    r = week(t, None, _seen(late, **full))
    assert r["week"]["interactions"] == 8 and r["engagement"] == {"percent": 8.0, "of": "views"}
    full.pop("quotes")
    r = week(t, None, _seen(late, **full))
    assert r["week"]["interactions"] is None and r["engagement"] is None
    (row,) = weekly.totals([week(new, None, _seen(late, views=160)), week(old, None, None)])
    assert row["views"] == {"known": 160, "posts_known": 1, "posts_unknown": 1}
    assert row["interactions"]["known"] is None


def test_recommendations_rest_on_enough_posts() -> None:
    def codes(history: Any, posts: Any = ()) -> list[str]:
        return [r["code"] for r in weekly.recommend(history, posts, [], [], 0)]

    noon = datetime(2026, 12, 1, 8, tzinfo=UTC)  # 13:30 IST
    evening = noon + timedelta(hours=6)
    h = [("instagram", "reel", noon, v) for v in (300.0, 330.0, 310.0)]
    h += [("instagram", "image", noon, v) for v in (100.0, 90.0)]
    assert codes(h) == []
    h.append(("instagram", "image", noon, 110.0))
    assert codes(h) == ["post_type"]
    assert codes([*h, ("threads", "text", noon, 1.0)]) == ["post_type"]  # never across platforms
    h = [("youtube", "short", at, v) for at, v in
         ((noon, 10.0), (noon, 11.0), (noon, 12.0), (evening, 30.0), (evening, 31.0),
          (evening, 32.0))]  # fmt: skip
    (r,) = weekly.recommend(h, [], [], [], 0)
    assert (r["code"], r["evidence"]["better"], r["evidence"]["worse_views"]) == (
        "time_of_day", "evening", 11.0
    )  # fmt: skip


def test_weeks_begin_on_monday_in_india() -> None:
    assert weekly.last_week(datetime(2026, 12, 27, 18, 0, tzinfo=UTC)) == date(2026, 12, 14)
    assert weekly.last_week(datetime(2026, 12, 27, 19, 0, tzinfo=UTC)) == date(2026, 12, 21)


def test_tasks_run_only_when_switched_on(settings: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.studio.settings import set_studio_settings

    def names_with(**kw: Any) -> set[str]:
        set_studio_settings(STUDIO.model_copy(update=kw))
        return {t for _, t, _ in default_jobs(settings) if t.startswith("studio_")}

    try:
        both = {"studio_insights_pull", "studio_weekly_report"}
        assert not both & names_with(STUDIO_PUBLISHING_ENABLED=True)
        assert names_with(STUDIO_INSIGHTS_ENABLED=True) == set()
        assert both < names_with(STUDIO_PUBLISHING_ENABLED=True, STUDIO_INSIGHTS_ENABLED=True)
        assert names_with(STUDIO_AUTOMATION_ENABLED=True) == set()
        assert names_with(STUDIO_BACKUP_DIR="/backup") == {"studio_backup"}
        assert names_with(STUDIO_AUTOMATION_ENABLED=True, STUDIO_CREATIVE_ENABLED=True) == {
            "studio_content_rules"
        }
    finally:
        set_studio_settings(None)
