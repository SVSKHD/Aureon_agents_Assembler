"""Content performance rules without a database (app/studio/performance.py)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from app.studio import performance as perf

NOON = datetime(2026, 12, 1, 8, tzinfo=UTC)  # a Tuesday, 13:30 IST
ACCOUNT = uuid.UUID(int=1)


def post(views: float | None, **kw: Any) -> perf.Post:
    base: dict[str, Any] = {
        "id": uuid.uuid4(), "project_id": kw.pop("project", uuid.uuid4().hex),
        "account_id": ACCOUNT, "platform": "instagram", "post_type": "reel", "title": "A title",
        "permalink": None, "published_at": NOON, "caption": "", "seconds": 20.0, "cover": True,
    }  # fmt: skip
    p = perf.Post(**{**base, **kw})
    if views is not None:
        p.at[7] = {"views": views}
    return p


def test_a_post_is_rated_against_its_own_kind_only() -> None:
    own = [post(v) for v in (100, 110, 90, 300)]
    unknown, other = post(None), post(5000, post_type="image")
    away = post(9000, account_id=uuid.UUID(int=2))
    perf.rate([*own, unknown, other, away])
    assert [p.index for p in own] == [0.91, 1.1, 0.82, 3.0]
    assert (unknown.index, other.index, away.index) == (None, None, None)
    few = [post(v) for v in (1, 2, 3)]
    perf.rate(few)
    assert [(p.index, p.peers) for p in few] == [(None, 2)] * 3
    nothing = [post(0) for _ in range(5)]
    perf.rate(nothing)  # a median of nothing cannot be divided by
    assert {p.index for p in nothing} == {None}


def test_a_pattern_needs_posts_on_both_sides_a_margin_and_wins() -> None:
    evening = NOON + timedelta(hours=6)
    weak = [post(v) for v in (100, 110, 120)]
    good = [post(v, published_at=evening) for v in (200, 210, 220)]
    found = perf.patterns([*weak, *good])
    assert [(x["facet"], x["value"], x["ratio"], x["wins"]) for x in found] == [
        ("time_of_day", "evening", 1.91, 1.0)
    ]
    assert perf.patterns([*weak, *good[:2]]) == []
    # One very good post lifts nothing: the group has to win most comparisons.
    lucky = [post(v, published_at=evening) for v in (90, 95, 9000)]
    assert perf.patterns([*weak, *lucky]) == []
    split = [post(v, published_at=evening) for v in (20, 170, 175)]
    assert perf.patterns([*weak, *split]) == []
    # Never across post types or accounts, and never for stories.
    moved = [post(p.views(), published_at=evening, post_type="image") for p in good]
    assert perf.patterns([*weak, *moved]) == []
    stories = [post(p.views(), published_at=p.published_at, post_type="story")
               for p in (*weak, *good)]  # fmt: skip
    assert perf.patterns(stories) == []


def test_facts_come_from_the_approved_post() -> None:
    p = post(1, title="Ready?", caption="Hello #one #two", seconds=30.04, cover=False)
    assert {k: of(p) for k, of in perf.FACETS.items()} == {
        "weekday": "Tuesday", "time_of_day": "afternoon", "length": "15-30 s",
        "caption_length": "up to 125", "hashtags": "1-5", "question_in_title": "yes", "cover": "no",
        "topic": None, "format": None, "hook": None,
    }  # fmt: skip
    text = post(1, seconds=None)
    assert perf.FACETS["length"](text) is None and perf.FACETS["cover"](text) is None


def test_a_good_post_is_offered_where_it_was_never_used() -> None:
    good, plain = post(1, project="p1"), post(1, project="p2")
    good.index, plain.index = 2.0, 1.1
    have = {"instagram", "threads", "youtube"}
    used = {("p1", "instagram"), ("p1", "threads"), ("p2", "instagram")}
    (r,) = perf.reusable([good, plain], used, have)
    assert (r["project_id"], r["missing_platforms"]) == ("p1", ["youtube"])
    assert perf.reusable([good], used | {("p1", "youtube")}, have) == []


def test_a_comparison_says_when_there_is_too_little_to_compare() -> None:
    legs = [post(v, labels={"topic": "Legs"}) for v in (10, 20, 30)]
    arms = [post(v, labels={"topic": "Arms"}) for v in (5, None)]
    (topic,) = [c for c in perf.comparisons([*legs, *arms, post(9)]) if c["facet"] == "topic"]
    assert not topic["comparable"]
    assert topic["values"] == [
        {"value": "Legs", "posts": 3, "posts_known": 3, "median_views": 20, "enough": True},
        {"value": "Arms", "posts": 2, "posts_known": 1, "median_views": 5, "enough": False},
    ]
