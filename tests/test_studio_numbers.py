"""Numbers that a program outside Studio read (app/studio/numbers.py)."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.studio import numbers as n
from tests.test_studio_discovery import write

T0 = datetime(2026, 12, 28, 9, 0, tzinfo=UTC)
CURVE = [[i / 20, 1.5 - i / 20] for i in range(1, 21)]
POSTS = [{"platform": "instagram", "post_id": "181"}, {"platform": "youtube", "post_id": "qw_-b"}]


def told(at: datetime = T0, views: Any = 148, **more: Any) -> dict[str, Any]:
    return {
        "version": 1, "taken": at.isoformat(), "next": None,
        "errors": [{"platform": "youtube", "text": "HTTP 403 at /home/x/token.json"}, {"a": 1}],
        "accounts": [{
            "platform": "instagram", "account_id": "1789", "username": "lift_x",
            "days": [{"day": "2026-12-28", "observed_at": at.isoformat(), "followers": 4,
                      "posts": "many", "of_day": {"reach": 130, "views": -1, "odd": 3}},
                     {"day": "yesterday"}],
        }, {"platform": "x", "account_id": "1"}, {"platform": "youtube", "account_id": "a/../b"}],
        "posts": [
            {"platform": "instagram", "post_id": "181", "taken": {"instagram": at.isoformat()},
             "instagram": {"views": views, "saved": 0, "reach": "unavailable: x", "reposts": 2}},
            {"platform": "youtube", "post_id": "qw_-b", "taken": {"youtube": at.isoformat()},
             "youtube": {"public": {"viewCount": "390"}, "private": [[309, 30, 110.16, 0, 0, 60]]},
             "curve": CURVE},
        ],
        **more,
    }  # fmt: skip


def test_what_is_missing_stays_unknown(tmp_path: Path) -> None:
    write(tmp_path / "svskhd.json", told())
    said = n.read(tmp_path, "svskhd")
    assert said is not None
    status, posts = said
    (a,) = status["accounts"]
    assert a["days"] == [{"day": "2026-12-28", "observed_at": T0.isoformat(), "followers": 4,
                          "posts": None, "views": None, "of_day": {"reach": 130}}]  # fmt: skip
    (e,) = status["errors"]
    assert "token" not in e["text"] and "403" in e["text"]
    assert posts["instagram", "181"]["metrics"] == {"views": 148, "saves": 0, "reposts": 2}
    assert posts["youtube", "qw_-b"]["metrics"] == {
        "views": 390, "average_view_seconds": 30, "average_view_percent": 110.16, "shares": 0,
        "followers_gained": 0, "watch_minutes": 60,
    }  # fmt: skip
    curve = n.retention(POSTS, posts)
    assert curve is not None and curve["platform"] == "youtube" and len(curve["points"]) == 20
    assert e["part"] == "posts" and status["tried"] == status["taken"] and status["full"] is None


@pytest.mark.parametrize(
    "raw", [b"[[[", b"[]", b'{"version": 2}', json.dumps({**told(), "taken": "soon"}).encode()]
)
def test_a_file_that_is_not_understood_says_nothing(tmp_path: Path, raw: bytes) -> None:
    write(tmp_path / "svskhd.json", raw)
    assert n.read(tmp_path, "svskhd") is None
    (tmp_path / "other.json").symlink_to(tmp_path / "svskhd.json")
    assert n.read(tmp_path, "other") is None and n.read(tmp_path, "nobody") is None


def test_readings_grow_by_the_hour_and_later_by_the_day(tmp_path: Path) -> None:
    kept: list[dict[str, Any]] = []
    for minutes in range(0, 8 * 24 * 60, 30):
        write(tmp_path / "svskhd.json", told(T0 + timedelta(minutes=minutes), views=minutes))
        said = n.read(tmp_path, "svskhd")
        assert said is not None
        kept = n.merged(kept, POSTS[:1], said[1])
        assert n.merged(kept, POSTS[:1], said[1]) is kept  # the same file adds nothing
    hours = [r for r in kept if datetime.fromisoformat(r["observed_at"]) < T0 + timedelta(days=4)]
    assert len(hours) == 96 and len(kept) - len(hours) in (5, 6)
    assert kept[-1]["metrics"]["views"] == 8 * 24 * 60 - 30
    r = n.result(kept, "instagram")
    assert r["observed_at"] == kept[-1]["observed_at"] and r["older"] == {}
    gap = datetime.fromisoformat(r["observed_at"]) - datetime.fromisoformat(r["earlier_at"])
    assert timedelta(hours=12) <= gap < timedelta(hours=36)
    assert r["metrics"]["views"] - r["earlier"]["views"] == gap.total_seconds() / 60
    none = n.result(kept, "youtube")
    assert (none["observed_at"], none["metrics"], none["readings"]) == (None, {}, 0)


def _r(hours: float, **metrics: Any) -> dict[str, Any]:
    at = (T0 + timedelta(hours=hours)).isoformat()
    return {"platform": "youtube", "observed_at": at, "metrics": metrics}


def test_a_known_number_stays_known_with_its_own_time() -> None:
    r = n.result([_r(0, views=5, watch_minutes=2), _r(26, views=9)], "youtube")
    assert r["metrics"] == {"views": 9, "watch_minutes": 2}
    assert r["older"] == {"watch_minutes": T0.isoformat()}
    assert r["earlier"] == {"views": 5}  # the minutes were not read again: no change is claimed
    assert n.result([_r(0, views=5), _r(3, views=9)], "youtube")["earlier_at"] is None
    # nearest to a day, not the oldest and not the first that is older
    every = [_r(h, views=h) for h in (0, 30, 36, 60)]
    assert n.result(every, "youtube")["earlier"] == {"views": 36}


def test_a_later_reading_of_the_same_hour_takes_nothing_away() -> None:
    new = {("youtube", "a"): {**_r(0.5, views=9), "curve": []}}
    (one,) = n.merged([_r(0, views=5, watch_minutes=2)],
                      [{"platform": "youtube", "post_id": "a"}], new)  # fmt: skip
    assert one["metrics"] == {"views": 9, "watch_minutes": 2}
    r = n.result([one], "youtube")
    assert r["older"] == {"watch_minutes": T0.isoformat()}  # not as new as the views
    third = {("youtube", "a"): {**_r(0.8, views=10), "curve": []}}
    (one,) = n.merged([one], [{"platform": "youtube", "post_id": "a"}], third)
    assert one["older"] == {"watch_minutes": T0.isoformat()}
    late = n.result([one, _r(25, views=20, watch_minutes=5)], "youtube")
    assert late["earlier"] == {"views": 10}  # the minutes are older than the time that is named


def test_a_change_never_claims_a_shorter_time_than_it_took() -> None:
    r = n.result([_r(0, views=100), _r(96, likes=4), _r(120, views=600, likes=5)], "youtube")
    assert r["earlier"] == {"likes": 4}


def test_a_curve_keeps_its_time_and_only_a_newer_one_replaces_it(tmp_path: Path) -> None:
    doc = told(T0 + timedelta(hours=5))
    doc["posts"][1]["curve_taken"] = T0.isoformat()
    write(tmp_path / "svskhd.json", doc)
    said = n.read(tmp_path, "svskhd")
    assert said is not None
    curve = n.retention(POSTS, said[1])
    assert curve is not None and curve["observed_at"] == T0.isoformat()
    assert n.retention(POSTS, said[1], curve) is None


def test_an_older_file_changes_nothing(tmp_path: Path) -> None:
    write(tmp_path / "svskhd.json", told(T0 - timedelta(days=1), views=1))
    said = n.read(tmp_path, "svskhd")
    assert said is not None
    have = [{"platform": "instagram", "observed_at": T0.isoformat(), "metrics": {"views": 148}}]
    assert n.merged(have, POSTS[:1], said[1]) is have


def test_asking(tmp_path: Path) -> None:
    assert n.asked(tmp_path, "svskhd") is None
    n.ask(tmp_path, "svskhd")
    n.ask(tmp_path, "svskhd")
    assert n.asked(tmp_path, "svskhd") is not None and n.can_ask(tmp_path)
    # Nobody took it up: it does not wait for ever, and can be left again.
    old = (datetime.now(UTC) - timedelta(hours=1)).timestamp()
    os.utime(tmp_path / "svskhd.ask", (old, old))
    assert n.asked(tmp_path, "svskhd") is None
    n.ask(tmp_path, "svskhd")
    assert n.asked(tmp_path, "svskhd") is not None and not n.can_ask(tmp_path / "gone")
    (tmp_path / "other.ask").symlink_to(tmp_path / "victim")
    with pytest.raises(OSError):
        n.ask(tmp_path, "other")
    assert not (tmp_path / "victim").exists()
