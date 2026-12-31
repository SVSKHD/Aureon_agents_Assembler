"""Numbers that a program outside Studio reads from the platforms (docs/54-studio.md, "Numbers
from outside").

An account that a program outside is in charge of keeps its login there. That program asks the
platforms, only reading, and leaves one small file per brand in STUDIO_NUMBERS_DIR. The worker
takes over what is new. Studio never sees the login, and a number that is missing stays unknown.

    <brand>.json   {"version": 1, "tried": time of the last attempt, "taken": time of the last
                    one that brought numbers, "full": the last one that read everything,
                    "next": time | null,
                    "errors": [{"platform", "part": posts | private | account, "text"}],
                    "accounts": [{"platform", "account_id", "username",
                                  "days": [{"day", "observed_at", "followers", "posts", "views",
                                            "of_day": {views, reach, profile_visits,
                                                       interactions}}]}],
                    "posts": [{"platform", "post_id", "taken": {platform: time},
                               platform: what the platform answered,
                               "curve": [[part of the video, watched], …], "curve_taken": time}]}
    <brand>.ask    Studio asks for a new reading; the program deletes it when the answer is there

Both programs write into the folder: it belongs to the program outside, and Studio's user may
create files in it.
"""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from app.studio.campaign import as_dict, reason
from app.studio.discovery import readings_of
from app.studio.platforms.insights import count, number

MAX_BYTES, MAX_POSTS, MAX_DAYS, MAX_READINGS = 4_000_000, 2000, 800, 400
PLATFORMS = ("instagram", "youtube", "threads")
OF_DAY = ("views", "reach", "profile_visits", "interactions")
# So long each hour keeps its reading; later each day does.
HOURLY_DAYS = 4
PARTS = ("posts", "private", "account")
# A wish that nobody took up; the program outside is not running.
ASK_LASTS = timedelta(minutes=30)
DAY = timedelta(days=1)


def _time(v: Any) -> str | None:
    try:
        at = datetime.fromisoformat(v)
    except (TypeError, ValueError):
        return None
    return at.astimezone(UTC).isoformat() if at.tzinfo else None


def _day(v: Any) -> str | None:
    try:
        return date.fromisoformat(v).isoformat()
    except (TypeError, ValueError):
        return None


def _name(v: Any) -> str | None:
    ok = isinstance(v, str) and re.fullmatch(r"[\w.@ -]{1,100}", v)
    return v if ok else None


def _account(raw: dict[str, Any]) -> dict[str, Any] | None:
    if raw.get("platform") not in PLATFORMS or (who := _name(raw.get("account_id"))) is None:
        return None
    days: dict[str, dict[str, Any]] = {}
    for x in raw["days"] if isinstance(raw.get("days"), list) else []:
        x = as_dict(x)
        if (day := _day(x.get("day"))) is None or (seen := _time(x.get("observed_at"))) is None:
            continue
        own = as_dict(x.get("of_day"))
        days[day] = {
            "day": day, "observed_at": seen,
            **{k: count(x.get(k)) for k in ("followers", "posts", "views")},
            "of_day": {k: n for k in OF_DAY if (n := count(own.get(k))) is not None},
        }  # fmt: skip
    return {
        "platform": raw["platform"], "account_id": who, "username": _name(raw.get("username")),
        "days": [days[d] for d in sorted(days)[-MAX_DAYS:]],
    }  # fmt: skip


def _curve(v: Any) -> list[list[float]]:
    """[[how far in the video, 0 to 1; how many watch there compared with all views], …]"""
    out = []
    for x in v[:200] if isinstance(v, list) else []:
        if isinstance(x, list) and len(x) == 2:
            at, part = number(x[0]), number(x[1])
            if at is not None and part is not None and at <= 1:
                out.append([round(float(at), 3), round(float(part), 4)])
    return sorted(out) if len(out) >= 10 else []


def read(folder: Path, brand: str) -> tuple[dict[str, Any], dict[tuple[str, str], Any]] | None:
    """(what is kept about the accounts, the newest reading by platform and post), or None when
    there is no file that can be understood."""
    try:
        fd = os.open(folder / f"{brand}.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with open(fd, "rb") as f:
            raw = f.read(MAX_BYTES + 1)
        doc = json.loads(raw) if len(raw) <= MAX_BYTES else None
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(doc, dict) or doc.get("version") != 1 or not (at := _time(doc.get("taken"))):
        return None

    def rows(name: str) -> list[dict[str, Any]]:
        v = doc.get(name)
        return [as_dict(x) for x in v[:MAX_POSTS]] if isinstance(v, list) else []

    errors = [{"platform": e["platform"],
               "part": e["part"] if e.get("part") in PARTS else "posts",
               "text": reason(e.get("text")) or "It gave no reason."}
              for e in rows("errors") if e.get("platform") in PLATFORMS]  # fmt: skip
    status = {"tried": max(at, _time(doc.get("tried")) or at), "taken": at,
              "full": _time(doc.get("full")), "next": _time(doc.get("next")),
              "errors": errors[:20],
              "accounts": [a for x in rows("accounts") if (a := _account(x))][:20]}  # fmt: skip
    posts = {}
    for x in rows("posts"):
        platform, post = x.get("platform"), x.get("post_id")
        if platform in PLATFORMS and isinstance(post, str):
            for r in readings_of(x):
                if r["platform"] == platform:
                    posts[platform, post] = {
                        **r, "curve": _curve(x.get("curve")),
                        "curve_taken": _time(x.get("curve_taken")) or r["observed_at"],
                    }  # fmt: skip
    return status, posts


def _slot(first: datetime, at: str) -> str:
    """Readings of the same hour, later of the same day, are one."""
    when = datetime.fromisoformat(at)
    return at[:13] if (when - first).total_seconds() < HOURLY_DAYS * 86400 else at[:10]


def _joined(had: dict[str, Any], r: dict[str, Any]) -> dict[str, Any]:
    """The later of two readings of an hour or a day, with what only the earlier one knew. Those
    numbers keep the time they were read, in `older`."""
    older = {k: as_dict(had.get("older")).get(k, had["observed_at"])
             for k in had["metrics"] if k not in r["metrics"]}  # fmt: skip
    if not older:
        return r
    return {**r, "metrics": {**had["metrics"], **r["metrics"]},
            "older": {**older, **as_dict(r.get("older"))}}  # fmt: skip


def merged(
    readings: list[dict[str, Any]], posts: list[dict[str, Any]],
    new: dict[tuple[str, str], dict[str, Any]],
) -> list[dict[str, Any]]:  # fmt: skip
    """The readings of one item with those of its posts; the same list when none is new."""
    known = {(r["platform"], r["observed_at"]) for r in readings}
    last = {p: max((at for k, at in known if k == p), default="") for p in PLATFORMS}
    add = [{k: r[k] for k in ("platform", "observed_at", "metrics")}
           for p in posts if (r := new.get((p["platform"], p["post_id"])))
           and r["observed_at"] > last[r["platform"]]]  # fmt: skip
    if not add:
        return readings
    every = sorted([*readings, *add], key=lambda r: (r["platform"], r["observed_at"]))
    kept: dict[tuple[str, str], dict[str, Any]] = {}
    first: dict[str, datetime] = {}
    for r in every:
        start = first.setdefault(r["platform"], datetime.fromisoformat(r["observed_at"]))
        key = r["platform"], _slot(start, r["observed_at"])
        had = kept.pop(key, None)
        kept[key] = _joined(had, r) if had else r
    return list(kept.values())[-MAX_READINGS:]


def retention(
    posts: list[dict[str, Any]], new: dict[tuple[str, str], Any], had: Any = None
) -> dict[str, Any] | None:
    """The curve of one of these posts, or None when there is none newer than the one kept."""
    since = as_dict(had).get("observed_at") or ""
    for p in posts:
        r = new.get((p["platform"], p["post_id"]))
        if r and r["curve"] and r["curve_taken"] > since:
            return {
                "platform": r["platform"],
                "observed_at": r["curve_taken"],
                "points": r["curve"],
            }
    return None


def can_ask(folder: Path) -> bool:
    return os.access(folder, os.W_OK | os.X_OK)


def ask(folder: Path, brand: str) -> None:
    """Leaves the wish for a new reading. Asking twice is asking once."""
    fd = os.open(folder / f"{brand}.ask", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                 0o664)  # fmt: skip
    try:
        os.utime(fd)  # one that was never taken up begins anew
    finally:
        os.close(fd)


def asked(folder: Path, brand: str) -> datetime | None:
    try:
        at = datetime.fromtimestamp((folder / f"{brand}.ask").lstat().st_mtime, UTC)
    except OSError:
        return None
    return at if datetime.now(UTC) - at < ASK_LASTS else None


def newest(own: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, str]]:
    """Every number that is known with its newest value, and when it was read, from readings in
    the order of time."""
    values: dict[str, Any] = {}
    when: dict[str, str] = {}
    for r in own:
        values |= r["metrics"]
        when |= {k: as_dict(r.get("older")).get(k, r["observed_at"]) for k in r["metrics"]}
    return values, when


def result(readings: list[dict[str, Any]], platform: str) -> dict[str, Any]:
    """What is known of a post on a platform now, and what was known about a day before."""
    own = sorted((r for r in readings if r["platform"] == platform), key=lambda r: r["observed_at"])
    if not own:
        return {"observed_at": None, "metrics": {}, "older": {}, "earlier_at": None, "earlier": {},
                "readings": 0}  # fmt: skip
    last = own[-1]["observed_at"]
    now = datetime.fromisoformat(last)
    values, when = newest(own)

    def off(r: dict[str, Any]) -> timedelta:
        return abs(now - datetime.fromisoformat(r["observed_at"]) - DAY)

    # Nearest to a day; two readings of the same half day say little.
    old = [r for r in own if now - datetime.fromisoformat(r["observed_at"]) >= DAY / 2]
    then = min(old, key=off)["observed_at"] if old else None
    return {
        "observed_at": last, "metrics": values,
        "older": {k: t for k, t in when.items() if t != last}, "earlier_at": then,
        # Only what was read at that very time, and again since: every change has the same span.
        "earlier": {k: v for r in own if r["observed_at"] == then for k, v in r["metrics"].items()
                    if k not in as_dict(r.get("older")) and when[k] > then},
        "readings": len(own),
    }  # fmt: skip
