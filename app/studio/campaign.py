"""Reads what a production folder outside Studio says about its schedule and its work.

The folder's own programs plan, render and post. Studio only shows what they wrote down
(docs/54-studio.md, "Schedules and production"), and never writes there. Any brand can use the same
layout:

    plan.json                {"timezone", "slots": {"2027-01-02-0600": {topic, kind, arm, series,
                             part, parts, angle, note}}}
    reels/<name>/            the reel; until it is finished `project.json` can hold title, status,
                             scheduled_at, platforms, series and note
    images/<slot>/           one picture for Instagram
    state/<slot>.json        what the publisher did: {"instagram": {"state", "url", ...}, "youtube"}
    state/images/<slot>.json the same for a picture, for Instagram alone
    state/times.json         {"<slot>": {"youtube": {"at": "2027-01-02T07:30"}}} for other times
    state/production.json    {"at", "buffer_hours", ..., "reels": {"<name>": "rendering"}}
    state/backup-used.json   {"<slot>": "backup-1"}: this reel is posted in that slot's place;
                             {"<slot>": "old-<slot>"}: the reel is drawn again, and this finished
                             version of it is posted unless the new one is ready in time
    state/PAUSED             nothing new is posted while this file is there

A render queue is `<dir>/queues/<brand>/{active,pending,done,failed}/<time>-<id>.json` with the
sign of life `<dir>/run/<brand>.json`. Only names, times and states leave this module: no command,
no path and no address other than a public post's.
"""

from __future__ import annotations

import json
import os
import re
import stat
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.studio.platforms.insights import number

STAGES = (
    "planned", "approved", "queued", "rendering", "retry", "completed", "scheduled", "published",
    "replaced",
)  # fmt: skip
# waiting: the publisher has not begun. sending: it has, and the outcome is open.
# uploaded: the platform has it, without a time. scheduled: the platform posts it by itself.
# confirming: sent, not seen online yet.
POST_STATES = (
    "waiting", "sending", "uploaded", "scheduled", "confirming", "published", "failed", "missed",
    "unverified",
)  # fmt: skip
SLOT = re.compile(r"^(20\d\d-\d\d-\d\d)-(\d\d)(\d\d)$")
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_IN_JOB = re.compile(r"(?:^|/)reels/([A-Za-z0-9][A-Za-z0-9._-]{0,99})(?:/|$|\s)")
_JOB_FILE = re.compile(r"^(\d{9,11}(?:\.\d+)?)-([A-Za-z0-9][A-Za-z0-9._-]{0,99})\.json$")
# Texts are written for people, but may hold a path, an address or a key.
_PRIVATE = re.compile(
    r"[a-z][a-z0-9+.-]*://\S+"
    r"|(?<![\w./])/[^\s,;)]+"
    r"|\b[\w-]*(?:token|secret|password|passwd|api_?key)\b[\"']?\s*[=:]\s*\S+"
    r"|\b(?:AIza|IGQ|IGAA|EAA|ya29|GOCSPX|sk-|ghp_)[\w.-]{8,}"
    r"|\b[\w-]{32,}\b",
    re.I,
)
_STATUS_PREFIX = re.compile(r"^\[[A-Za-z0-9 -]{1,40}\]\s*")
DEFAULT_PLATFORMS = ("instagram", "youtube")
LATE = timedelta(minutes=45)
SILENT_AFTER = 300  # seconds without a sign of life
MAX_NAMES, MAX_JOBS, JSON_BYTES = 1000, 100, 1024 * 1024


class Unreadable(Exception):
    """A file is there but cannot be read or understood, perhaps because it is being written."""


@dataclass(slots=True)
class Record:
    """What a campaign says about one reel or picture."""

    path: str
    title: str = ""
    stage: str | None = None
    at: datetime | None = None
    # [{platform, at, state, url, published_at, note}]
    posts: list[dict[str, Any]] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)
    # The publisher's own words by platform.
    said: dict[str, Any] = field(default_factory=dict)
    # Whose posts and numbers are this reel's: its own time, or the one it stands in for.
    slot: str | None = None


@dataclass(slots=True)
class Campaign:
    records: dict[str, Record] = field(default_factory=dict)  # by path below the folder
    # Paths left out because their state could not be read: what was known of them stays.
    unread: set[str] = field(default_factory=set)
    status: dict[str, Any] = field(default_factory=dict)


def open_file(path: Path) -> int:
    """A descriptor of a regular file; a link, a pipe or a device is refused."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError("not a regular file")
    return fd


def _clean(v: Any) -> Any:
    """JSON can spell characters that PostgreSQL refuses."""
    if isinstance(v, str):
        return v.replace("\x00", "").encode("utf-8", "replace").decode()
    if isinstance(v, dict):
        return {_clean(k): _clean(x) for k, x in v.items()}
    return [_clean(x) for x in v] if isinstance(v, list) else v


def read_text(path: Path, limit: int) -> str | None:
    try:
        fd = open_file(path)
        with os.fdopen(fd, "rb") as f:
            raw = f.read(limit + 1)
    except OSError:
        return None
    return None if len(raw) > limit else raw.decode("utf-8", "replace").replace("\x00", "")


def read_dict(path: Path) -> dict[str, Any]:
    """What a small file says; nothing when it is not there or makes no sense."""
    try:
        return read_record(path)
    except Unreadable:
        return {}


def read_record(path: Path) -> dict[str, Any]:
    """As `read_dict`, for a file whose silence must not be taken for an answer."""
    if not os.path.lexists(path):
        return {}
    try:
        doc = json.loads(read_text(path, JSON_BYTES) or "")
        if isinstance(doc, dict):
            return {_clean(k): _clean(v) for k, v in doc.items()}
    except (ValueError, RecursionError):
        pass
    raise Unreadable(path.name)


def brand_named(*docs: dict[str, Any]) -> str | None:
    for d in docs:
        for k in ("brand_id", "brandId", "brand"):
            if isinstance(d.get(k), str) and d[k]:
                return re.sub(r"[^a-z0-9]", "", d[k].lower())
    return None


def as_dict(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def words(v: Any, limit: int) -> str:
    return " ".join(v.split())[:limit] if isinstance(v, str) else ""


def reason(v: Any, limit: int = 300) -> str | None:
    return _PRIVATE.sub("…", words(v, limit)) or None


def title(v: Any) -> str:
    return _STATUS_PREFIX.sub("", words(v, 300))


def moment(v: Any, zone: ZoneInfo | None = None) -> datetime | None:
    """A time in UTC. Without a zone of its own it needs `zone`; otherwise it could be hours off."""
    try:
        at = datetime.fromisoformat(v)
        if at.tzinfo is None:
            if zone is None:
                return None
            at = at.replace(tzinfo=zone)
        return at.astimezone(UTC)
    except (TypeError, ValueError, OverflowError):
        return None


def _iso(at: datetime | None) -> str | None:
    return at.isoformat() if at else None


def _zone(name: Any) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (TypeError, ValueError, OSError, KeyError):
        return ZoneInfo("Asia/Kolkata")


def slot_time(name: str, zone: ZoneInfo) -> datetime | None:
    m = SLOT.match(name)
    return moment(f"{m[1]}T{m[2]}:{m[3]}", zone) if m else None


def _https(v: Any) -> str | None:
    return v[:500] if isinstance(v, str) and v.startswith("https://") else None


def post(platform: str, said: dict[str, Any], at: datetime | None) -> dict[str, Any]:
    """The state of one platform, in Studio's words."""
    raw, seen = said.get("state"), moment(said.get("published_at"))
    own = moment(said.get("scheduled"))
    state = "waiting"
    if raw == "verified":
        state = "published" if seen else "unverified"
    elif raw == "published" or (said.get("publish_sent") and raw in ("pending", "ready")):
        state = "confirming"
    elif raw == "ready" or (
        raw == "pending" and (said.get("upload_sent") or said.get("container"))
    ):
        state = "sending"
    elif raw == "uploaded":
        state = "scheduled" if own else "uploaded"
    elif raw in ("failed", "missed", "unverified"):
        state = raw
    due = own or at or seen
    # Sent late: it belongs to the day on which it was seen.
    if state == "published" and seen and due and abs(seen - due) > LATE:
        due = seen
    note = said.get("blocked") if state == "waiting" else said.get("error")
    return {
        "platform": platform, "state": state, "at": _iso(due),
        "url": _https(said.get("url")),
        "published_at": _iso(seen) if state == "published" else None,
        "note": None if state in ("published", "scheduled") else reason(note),
    }  # fmt: skip


def from_project(doc: dict[str, Any], rec: Record) -> None:
    """What the reel's own planning record adds; the plan and the publisher come first."""
    status = words(doc.get("status"), 20).lower()
    rec.title = rec.title or title(doc.get("title") or doc.get("topic"))
    if rec.stage is None and status in STAGES:
        rec.stage = status
    if rec.at is None:
        rec.at = moment(doc.get("scheduled_at"))
    if not rec.posts and rec.at is not None and isinstance(doc.get("platforms"), list):
        names = [p for p in ("instagram", "youtube", "threads") if p in doc["platforms"]]
        rec.posts = [post(p, {}, rec.at) for p in names]
    s = as_dict(doc.get("series"))
    if "series" not in rec.details and (name := words(s.get("name"), 120)):
        rec.details["series"] = {
            "name": name, "part": _part(s.get("part")), "of": _part(s.get("of")),
        }  # fmt: skip


def _part(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 < v < 1000 else None


def names(folder: Path) -> list[str]:
    try:
        with os.scandir(folder) as it:
            found = [e.name for e in it if e.is_dir(follow_symlinks=False) and NAME.match(e.name)]
    except OSError:
        return []
    return sorted(found)[:MAX_NAMES]


def _made(posts: list[dict[str, Any]]) -> str:
    """The stage of a finished video that is posted in a slot, from what became of its posts."""
    states = {p["state"] for p in posts}
    if states == {"published"}:
        return "published"
    return "scheduled" if states & {"published", "scheduled", "uploaded"} else "completed"


def read(root: Path, brand: str) -> Campaign | None:
    """Everything a campaign folder says, or None when this folder is not one. Small files only.
    Raises Unreadable when it cannot be told."""
    plan_file = root / "plan.json"
    plan, made = read_record(plan_file), read_record(root / "state" / "production.json")
    slots, stages = as_dict(plan.get("slots")), as_dict(made.get("reels"))
    if not slots and not stages:
        return None
    zone = _zone(plan.get("timezone"))
    times = read_record(root / "state" / "times.json")
    used = read_record(root / "state" / "backup-used.json")
    # A reel that is drawn again is still the reel of its slot: time, posts and video stay.
    again = {s for s, b in used.items() if b == f"old-{s}"}
    swapped = {s: b for s, b in used.items() if s not in again}
    stands_for = {b: s for s, b in swapped.items() if isinstance(b, str)}
    out = Campaign()
    for name in sorted({*slots, *stages})[:MAX_NAMES]:
        if not NAME.match(name) or "aqua" in name.lower():
            continue
        p, stage = as_dict(slots.get(name)), stages.get(name)
        folder = root / "reels" / name
        own_plan = read_dict(folder / "project.json")
        named = brand_named(own_plan, read_dict(folder / "manifest.json"))
        if named is not None and named != brand:
            continue
        rec = Record(f"reels/{name}", title(p.get("topic")), stage if stage in STAGES else None)
        rec.at, replaced = slot_time(name, zone), name in swapped
        rec.slot = None if replaced else stands_for.get(name, name)
        if series := words(p.get("series"), 120):
            rec.details["series"] = {
                "name": series, "part": _part(p.get("part")), "of": _part(p.get("parts")),
            }  # fmt: skip
        for key, own in (("brief", "angle"), ("note", "note")):
            if text := reason(p.get(own), 1000):
                rec.details[key] = text
        if name in again:
            rec.details["redrawn"] = True
        if replaced:
            rec.stage = "replaced"
        elif rec.slot and (rec.at or name in stands_for):
            rec.at = slot_time(rec.slot, zone)
            try:
                rec.said = read_record(root / "state" / f"{rec.slot}.json")
            except Unreadable:
                out.unread.add(rec.path)
                continue
            moved = as_dict(times.get(rec.slot))
            for k in DEFAULT_PLATFORMS:
                at = moment(as_dict(moved.get(k)).get("at"), zone) or rec.at
                rec.posts.append(post(k, as_dict(rec.said.get(k)), at))
            if name in stands_for or name in again:
                rec.stage = _made(rec.posts)
        else:
            rec.details["backup"] = name.startswith("backup")
        # A reel that was replaced, or a backup, has no time of its own.
        timeless = replaced or rec.at is None
        from_project({**own_plan, "scheduled_at": None} if timeless else own_plan, rec)
        work = read_dict(root / "state" / "production" / f"{name}.json")
        if step := words(work.get("stage"), 40):
            fails = number(work.get("fails"))
            rec.details["work"] = {
                "step": step, "at": _iso(moment(work.get("at"))),
                "error": reason(work.get("error")), "failures": int(fails) if fails else 0,
            }  # fmt: skip
        rec.title = rec.title or name.replace("-", " ").capitalize()
        out.records[rec.path] = rec
    for name in names(root / "images"):
        if (day := slot_time(name, zone)) is None:
            continue
        try:
            said = read_record(root / "state" / "images" / f"{name}.json")
        except Unreadable:
            out.unread.add(f"images/{name}")
            continue
        one = post("instagram", said, day)
        stage = "published" if one["state"] == "published" else None
        if stage is None and one["state"] not in ("failed", "missed", "unverified"):
            stage = "completed" if (root / "images" / name / "image.jpg").is_file() else "planned"
        label = f"Picture for {day.astimezone(zone):%d %b %Y}"
        rec = Record(f"images/{name}", label, stage, day, [one], {"picture": True},
                     {"instagram": said}, name)  # fmt: skip
        out.records[rec.path] = rec
    hours, goal = number(made.get("buffer_hours")), number(made.get("buffer_target"))
    gap = made.get("first_gap")
    try:
        # A single file that is mounted keeps showing the old text after it was replaced.
        outdated = plan_file.stat().st_nlink == 0
    except OSError:
        outdated = False
    out.status = {
        "updated_at": _iso(moment(made.get("at"))), "paused": (root / "state" / "PAUSED").exists(),
        "plan_outdated": outdated, "buffer_hours": hours, "buffer_target": goal,
        "first_gap": gap if isinstance(gap, str) and NAME.match(gap) else None,
        "timezone": zone.key,
    }  # fmt: skip
    return out


def quality(folder: Path) -> dict[str, Any] | None:
    """The review that was stored next to a reel."""
    doc = read_dict(folder / "qa" / "qa.json")
    if not doc:
        doc = as_dict(read_dict(folder / "manifest.json").get("qa"))
    review = read_dict(folder / "qa" / "review.json")
    checks = {k[:60]: v for k, v in as_dict(doc.get("checks")).items() if isinstance(v, bool)}
    scores = as_dict(doc.get("scores")) or as_dict(review.get("scores"))
    marks = {k[:60]: n for k, v in scores.items() if (n := number(v)) is not None}
    score = number(doc.get("score"))
    if score is None and not checks and not marks:
        return None
    notes = doc.get("notes") or review.get("notes")
    passed = doc.get("passed")
    if not isinstance(passed, bool):
        passed = all(checks.values()) if checks else None
    return {"score": score, "passed": passed, "checks": checks, "scores": marks,
            "notes": reason(notes, 3000)}  # fmt: skip


# --- the render queue ----------------------------------------------------------------------------


def _jobs(folder: Path) -> list[tuple[float, str, Path]]:
    found = []
    try:
        with os.scandir(folder) as it:
            for e in it:
                if (m := _JOB_FILE.match(e.name)) and e.is_file(follow_symlinks=False):
                    found.append((float(m[1]), m[2], folder / e.name))
    except OSError:
        return []
    return sorted(found)


def _job(asked: float, name: str, file: Path) -> dict[str, Any]:
    doc, reel = read_dict(file), None
    args: Any = doc.get("argv")
    args = args if isinstance(args, list) else []
    if m := next((m for v in (doc.get("done"), *args, doc.get("cwd"))
                  if isinstance(v, str) and (m := _IN_JOB.search(v))), None):  # fmt: skip
        reel = m[1]
    return {"id": name, "reel": reel, "asked_at": datetime.fromtimestamp(asked, UTC).isoformat()}


def queue(root: Path, brand: str, now: float | None = None) -> dict[str, Any] | None:
    """The brand's render queue as it is at this moment, or None when it has none."""
    base, now = root / "queues" / brand, now or time.time()
    if not base.is_dir():
        return None
    active, pending = _jobs(base / "active"), _jobs(base / "pending")
    beat = read_dict(root / "run" / f"{brand}.json")
    seen, raw = number(beat.get("beat")), beat.get("state")
    if seen is not None and not 0 < seen < now + 86400:
        seen = None
    alive = seen is not None and now - seen < SILENT_AFTER
    if not active:
        state = "waiting" if pending else "idle"
    elif not alive:
        state = "silent"
    else:
        state = "paused" if raw == "pause" else "working"
    left = number(beat.get("left"))
    return {
        "state": state,
        "seen_at": datetime.fromtimestamp(seen, UTC).isoformat() if seen else None,
        "active": [_job(*j) for j in active[:MAX_JOBS]],
        "pending": [_job(*j) for j in pending[:MAX_JOBS]],
        "failed": [_job(*j) for j in _jobs(base / "failed")[-10:]][::-1],
        # Pictures still to draw. Null: the program does not say, so nobody can know.
        "pictures_left": int(left) if active and alive and left is not None else None,
    }
