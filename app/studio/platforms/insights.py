"""The platforms' numbers under one set of names (docs/54-studio.md, "Insights").

A number that a platform did not return is left out: unknown is never written as 0.

    views, reach, likes, comments, saves, shares, reposts, quotes, interactions, follows,
    profile_visits, accounts_engaged     counts since the post was published, or in the range
    followers_gained, followers_lost     YouTube only
    watch_minutes, average_view_seconds, average_view_percent     YouTube, units documented
    ig_avg_watch_time, ig_total_watch_time, ig_skip_rate     as Instagram returns them: its
        documentation gives no unit, so they are neither converted nor compared with YouTube's

Threads calls comments "replies", and so does Instagram for stories.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any

META = {
    "views": "views",
    "reach": "reach",
    "likes": "likes",
    "comments": "comments",
    "replies": "comments",
    "saved": "saves",
    "shares": "shares",
    "reposts": "reposts",
    "quotes": "quotes",
    "total_interactions": "interactions",
    "follows": "follows",
    "profile_visits": "profile_visits",
    "accounts_engaged": "accounts_engaged",
    "followers_count": "followers_count",
    "ig_reels_avg_watch_time": "ig_avg_watch_time",
    "ig_reels_video_view_total_time": "ig_total_watch_time",
    "reels_skip_rate": "ig_skip_rate",
}
YOUTUBE = {
    "views": "views",
    "likes": "likes",
    "comments": "comments",
    "shares": "shares",
    "estimatedMinutesWatched": "watch_minutes",
    "averageViewDuration": "average_view_seconds",
    "averageViewPercentage": "average_view_percent",
    "subscribersGained": "followers_gained",
    "subscribersLost": "followers_lost",
}


def number(v: Any) -> int | float | None:
    if isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v) or v < 0:
        return None
    return v


def count(v: Any) -> int | None:
    n = number(v)
    return n if isinstance(n, int) else None


def _value(row: dict[str, Any]) -> int | float | None:
    """A metric is a total, or a list of values: one, or one per day. A list with a gap has no
    usable sum."""
    total = row.get("total_value")
    if isinstance(total, dict):
        return number(total.get("value"))
    values = [number(v.get("value")) for v in row.get("values") or [] if isinstance(v, dict)]
    known = [v for v in values if v is not None]
    return sum(known) if known and len(known) == len(values) else None


def read_meta(doc: dict[str, Any]) -> dict[str, int | float]:
    out = {}
    for row in doc.get("data") or []:
        name = META.get(str(row.get("name"))) if isinstance(row, dict) else None
        if name and (v := _value(row)) is not None:
            out[name] = v
    return out


def read_youtube(doc: dict[str, Any]) -> dict[str, int | float]:
    """One row of totals; `rows` is missing while YouTube has no data."""
    rows = doc.get("rows") or []
    if len(rows) != 1:
        return {}
    names = [str(h.get("name")) for h in doc.get("columnHeaders") or []]
    return {
        YOUTUBE[n]: v
        for n, raw in zip(names, rows[0], strict=False)
        if n in YOUTUBE and (v := number(raw)) is not None
    }


def unix_range(start: datetime, end: datetime) -> dict[str, str]:
    """Meta includes both ends, so the last second before `end` is the last one asked for."""
    return {"since": str(int(start.timestamp())), "until": str(int(end.timestamp()) - 1)}
