"""Finds what a brand already has in production folders outside Studio (docs/54-studio.md).

A scan only reads. It notes where videos, covers, scripts, narration and sources are, their
fingerprints, the posts made of them and the numbers stored next to them. Nothing is copied or
changed, no platform is asked and no login is read.

- An item is a folder with a manifest or one video, or one of several videos in a folder. Its key
  is the folder's name in the settings and the path below it, so another scan finds it again.
- A file with the same size and time is not read again. Reading is slowed down for the disk.
- What disappears is marked, never forgotten: a post outlives the file it was made of.
- Links are not followed, and nothing named after Aquakart is looked at: it is not a Studio brand.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.studio import PLATFORMS, SHA_RE, StudioContentItem
from app.studio import campaign
from app.studio.campaign import as_dict as _dict
from app.studio.campaign import open_file as _open
from app.studio.campaign import read_dict as _json
from app.studio.campaign import read_text as _read
from app.studio.errors import StudioError
from app.studio.platforms.insights import META, number
from app.studio.run import JobRun, Outcome

Item = StudioContentItem
MAX_DEPTH, MAX_FOLDERS, MAX_ITEMS, MAX_FILES = 6, 5000, 2000, 150
TEXT_BYTES, MAX_CAPTION = 20_000, 10_000
CHUNK, BYTES_PER_S = 1024 * 1024, 40 * 1024 * 1024
FOREIGN = "aqua"
MARKERS = ("manifest.json", "claude-project.json", "project.json")
SKIPPED = {
    "node_modules", "plates", "shots", "frames", "qa", "old", "cache", "temp", "tmp", "logs",
    "log", "rejected", "backups", "stems", "incoming", "proxies", "__pycache__",
}  # fmt: skip
SECRET = re.compile(r"token|secret|credential|password|\.env|cookie|session", re.I)
VIDEO = (".mp4", ".mov", ".webm")
IMAGE = (".jpg", ".jpeg", ".png", ".webp")
AUDIO = (".mp3", ".wav", ".m4a", ".aac", ".ogg")
TEXT = (".txt", ".md", ".srt")
SOURCE = (".tar", ".gz", ".zip", ".blend", ".glb", ".py", ".tsx", ".ts")
SPOKEN = re.compile(r"narrat|voice|speech|(^|[/_-])vo([/_.-]|$)|^audio/raw/", re.I)
POST_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
Known = dict[str, dict[str, Any]]


@dataclass(slots=True)
class Found:
    key: str
    title: str
    folder: Path  # what its paths start from is the root, not this
    caption: str = ""
    labels: dict[str, str] = field(default_factory=dict)
    seconds: float | None = None
    files: list[dict[str, Any]] = field(default_factory=list)
    left_out: int = 0
    declared: str | None = None
    posts: list[dict[str, Any]] = field(default_factory=list)
    readings: list[dict[str, Any]] = field(default_factory=list)
    plan: campaign.Record | None = None
    unread: bool = False  # its state could not be read; the known one stays
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class Scan:
    items: list[Found] = field(default_factory=list)
    folders: int = 0
    # Not everything was looked at, so nothing may be called missing.
    truncated: bool = False
    other_brands: int = 0


# --- what the folders say (small files) ---------------------------------------------------------


def _text(v: Any, limit: int) -> str:
    return " ".join(v.split())[:limit] if isinstance(v, str) else ""


def _when(v: Any) -> str | None:
    """A time with its zone, in UTC. One without a zone could be hours off, so it is unknown."""
    try:
        at = datetime.fromisoformat(v)
    except (TypeError, ValueError):
        return None
    return at.astimezone(UTC).isoformat() if at.tzinfo else None


def role_of(path: str) -> str | None:
    """What a file is within its item (a path below the item's folder); None = not noted."""
    p = PurePosixPath(path)
    name, ext, top = p.name.lower(), p.suffix.lower(), len(p.parts) == 1
    if name.startswith(".") or SECRET.search(name):
        return None
    if ext in VIDEO:
        return "video" if top else "other_video"
    if ext in IMAGE:
        return "cover" if "cover" in name or "thumbnail" in name else "image" if top else None
    if ext in AUDIO:
        return "narration" if SPOKEN.search(path) else "audio"
    if ext in TEXT or ext == ".json":
        if "caption" in name:
            return "caption"
        if "script" in p.stem.lower() or "script" in p.parts[:-1]:
            return "script"
        if "licen" in name:
            return "license"
        if name in MARKERS or name == "timeline.json":
            return "source"
        return "metadata" if ext == ".json" and (top or "metadata" in p.parts) else (
            "document" if ext != ".json" and top else None)  # fmt: skip
    return "source" if ext in SOURCE and top else None


def posts_of(state: dict[str, Any]) -> list[dict[str, Any]]:
    """The posts that the production folder recorded. Only one that was seen on the platform
    counts as published."""
    out = []
    for platform in PLATFORMS:
        x = _dict(state.get(platform))
        pid, url, at = str(x.get("id") or ""), x.get("url"), _when(x.get("published_at"))
        if not POST_ID.match(pid):
            continue
        seen = x.get("state") in ("verified", "published") and at is not None
        out.append(
            {"platform": platform, "post_id": pid,
             "url": url[:500] if isinstance(url, str) and url.startswith("https://") else None,
             "published_at": at, "status": "published" if seen else "unconfirmed"}
        )  # fmt: skip
    return out


def _count(v: Any) -> int | float | None:
    return number(int(v) if isinstance(v, str) and v.isascii() and v.isdigit() else v)


def readings_of(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """Stored platform numbers under Studio's names. What is absent or unreadable is left out."""
    taken, out = _dict(doc.get("taken")), []
    raw = _dict(doc.get("instagram"))
    meta = {META[k]: v for k, x in raw.items() if k in META and (v := number(x)) is not None}
    youtube = _dict(doc.get("youtube"))
    names = {"viewCount": "views", "likeCount": "likes", "commentCount": "comments"}
    yt = {names[k]: v for k, x in _dict(youtube.get("public")).items()
          if k in names and (v := _count(x)) is not None}  # fmt: skip
    rows = youtube.get("private")
    if isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], list):
        # [views, average seconds, average percent, shares, subscribers gained, minutes watched]
        more = ("views", "average_view_seconds", "average_view_percent", "shares",
                "followers_gained", "watch_minutes")  # fmt: skip
        if len(rows[0]) in (5, 6) and rows[0][0]:
            yt |= {k: v for k, x in zip(more[1:], rows[0][1:], strict=False)
                   if (v := number(x)) is not None}  # fmt: skip
    for platform, metrics in (("instagram", meta), ("youtube", yt)):
        at = _when(taken.get(platform))
        if metrics and at is not None:
            out.append({"platform": platform, "observed_at": at, "metrics": metrics})
    return out


# --- walking -------------------------------------------------------------------------------------


def _entries(folder: Path) -> tuple[list[str], list[str]]:
    """(folders, files) worth a look, by name; links and private names are left alone."""
    dirs, files = [], []
    with contextlib.suppress(OSError), os.scandir(folder) as it:
        for e in it:
            low = e.name.lower()
            if low.startswith(".") or FOREIGN in low or not e.name.isprintable():
                continue
            if e.is_dir(follow_symlinks=False):
                if low not in SKIPPED:
                    dirs.append(e.name)
            elif e.is_file(follow_symlinks=False):
                files.append(e.name)
    return sorted(dirs), sorted(files)


def _note(root: Path, path: Path, role: str) -> dict[str, Any] | None:
    try:
        st = path.lstat()
    except OSError:
        return None
    return {"role": role, "path": path.relative_to(root).as_posix(), "bytes": st.st_size,
            "mtime_ns": st.st_mtime_ns, "sha256": None, "available": True}  # fmt: skip


class Walker:
    def __init__(self, brand: str, name: str, root: Path, check: Callable[[], None]) -> None:
        self.brand, self.name, self.root, self.check = brand, name, root, check
        self.scan = Scan()
        self.slots = _dict(_json(root / "plan.json").get("slots"))
        self.said = campaign.read(root, brand)
        self.records = self.said.records if self.said else {}

    def run(self) -> Scan:
        if self.root.is_symlink() or not self.root.is_dir():
            raise StudioError(
                409, "content_unavailable", f"The production folder “{self.name}” is not there."
            )
        self._visit(self.root, 0)
        self._planned()
        return self.scan

    def _planned(self) -> None:
        """What the campaign plans and no folder with a video or a project stands for yet."""
        seen = {i.key for i in self.scan.items}
        for path, rec in self.records.items():
            folder = self.root / path
            if (key := self._key(folder)) in seen or len(self.scan.items) >= MAX_ITEMS:
                continue
            item = Found(key, rec.title, folder, plan=rec, details=rec.details)
            item.posts = posts_of(rec.said)
            if folder.is_dir() and not folder.is_symlink():
                self._collect(item, folder, 0)
                self._caption(item)
            self.scan.items.append(item)

    def _visit(self, folder: Path, depth: int) -> None:
        self.check()
        self.scan.folders += 1
        full = len(self.scan.items) >= MAX_ITEMS or self.scan.folders > MAX_FOLDERS
        if full or depth > MAX_DEPTH:
            self.scan.truncated = True
            return
        dirs, files = _entries(folder)
        videos = [f for f in files if f.lower().endswith(VIDEO)]
        # The files of the production folder itself keep their own keys when more are added.
        if depth and (len(videos) == 1 or any(m in files for m in MARKERS)):
            self._folder(folder, files)
            return
        for v in videos:
            self._single(folder, v, files)
        for d in dirs:
            self._visit(folder / d, depth + 1)

    def _key(self, path: Path) -> str:
        return f"{self.name}:{path.relative_to(self.root).as_posix()}"

    def _add(self, item: Found, *docs: dict[str, Any]) -> None:
        named = campaign.brand_named(*docs)
        if named is not None and named != self.brand:
            self.scan.other_brands += 1
        elif len(item.key) <= 700:
            self.scan.items.append(item)

    def _single(self, folder: Path, video: str, files: list[str]) -> None:
        """One of several videos in a folder, with the files named after it."""
        stem = Path(video).stem
        item = Found(self._key(folder / video), stem.replace("_", " ")[:300], folder)
        near = [f for f in files if f == video or (
            f.startswith(stem) and not f.lower().endswith(VIDEO))]  # fmt: skip
        for f in near:
            role = role_of(f)
            if role and (note := _note(self.root, folder / f, role)):
                item.files.append(note)
        self._caption(item)
        self._add(item)

    def _folder(self, folder: Path, files: list[str]) -> None:
        docs = [_json(folder / m) for m in MARKERS if m in files]
        man = docs[0] if docs else {}
        plan = _dict(self.slots.get(folder.name))
        ig, yt = _dict(man.get("instagram")), _dict(man.get("youtube"))
        title = next(
            (t for v in (*(d.get("title") for d in docs), *(d.get("name") for d in docs),
                         yt.get("title"), plan.get("topic")) if (t := _text(v, 300))),
            folder.name.replace("_", " ")[:300],
        )  # fmt: skip
        item = Found(self._key(folder), campaign.title(title) or title, folder)
        path = folder.relative_to(self.root).as_posix()
        item.plan = self.records.get(path)
        item.unread = bool(self.said and path in self.said.unread)
        # In a campaign, a reel that left the plan has no time any more.
        if item.plan is None and not (self.said and folder.parent == self.root / "reels"):
            rec = campaign.Record("")
            campaign.from_project(_json(folder / "project.json"), rec)
            if rec.at is not None or rec.stage is not None:
                item.plan = rec
        item.details = {**(item.plan.details if item.plan else {})}
        if (review := campaign.quality(folder)) is not None:
            item.details["quality"] = review
        if yt:
            tags: Any = yt.get("tags")
            tags = tags if isinstance(tags, list) else []
            item.details["youtube"] = {
                "title": _text(yt.get("title"), 300),
                "description": str(yt.get("description") or "").replace("\x00", "")[:5000],
                "tags": [t for v in tags[:60] if (t := _text(v, 100))],
            }
        for label, own in (("topic", "topic"), ("format", "kind"), ("hook", "arm")):
            if value := _text(plan.get(own) or _dict(man.get("labels")).get(label), 80):
                item.labels[label] = value
        said = ig.get("caption") or man.get("caption")
        item.caption = said.replace("\x00", "")[:MAX_CAPTION] if isinstance(said, str) else ""
        seconds = number(man.get("duration_seconds"))
        item.seconds = float(seconds) if seconds else None
        sha = man.get("sha256")
        item.declared = sha if isinstance(sha, str) and re.match(SHA_RE, sha) else None
        self._collect(item, folder, 0)
        mains = [f for f in item.files if f["role"] == "video"]
        master = man.get("master")
        for f in mains[1:] if not any(self._is(f, folder, master) for f in mains) else mains:
            if not self._is(f, folder, master):
                f["role"] = "other_video"
        self._caption(item)
        if item.plan and (slot := item.plan.slot):  # results are kept next to the folders
            item.posts = posts_of(item.plan.said)
            _, results = _entries(self.root / "analytics")
            for r in results:
                if r.startswith(slot + "-") and r.endswith(".json"):
                    item.readings += readings_of(_json(self.root / "analytics" / r))
        self._add(item, *docs)

    def _is(self, f: dict[str, Any], folder: Path, name: Any) -> bool:
        return isinstance(name, str) and self.root / f["path"] == folder / name

    def _collect(self, item: Found, folder: Path, depth: int) -> None:
        self.check()
        dirs, files = _entries(folder)
        for f in files:
            role = role_of((folder / f).relative_to(item.folder).as_posix())
            if role is None:
                continue
            if len(item.files) >= MAX_FILES:
                item.left_out += 1
            elif note := _note(self.root, folder / f, role):
                item.files.append(note)
        if depth < 3:
            for d in dirs:
                self._collect(item, folder / d, depth + 1)

    def _caption(self, item: Found) -> None:
        if not item.caption:
            for f in item.files:
                if f["role"] == "caption" and f["path"].endswith((".txt", ".md")):
                    item.caption = (_read(self.root / f["path"], TEXT_BYTES) or "").strip()
                    item.caption = item.caption[:MAX_CAPTION]
                    return


# --- fingerprints --------------------------------------------------------------------------------


def fingerprint(path: Path, check: Callable[[], None]) -> tuple[str | None, int]:
    """(SHA-256, bytes read), slowly. None when the file changed meanwhile or cannot be read."""
    try:
        fd = _open(path)
    except OSError:
        return None, 0
    try:
        before, h, n, began = os.fstat(fd), hashlib.sha256(), 0, time.monotonic()
        while chunk := os.read(fd, CHUNK):
            check()
            h.update(chunk)
            n += len(chunk)
            if (ahead := n / BYTES_PER_S - (time.monotonic() - began)) > 0:
                time.sleep(ahead)
        after = os.fstat(fd)
    except OSError:
        return None, 0
    finally:
        os.close(fd)
    same = (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
    return (h.hexdigest() if same and n == after.st_size else None), n


def _fill(root: Path, items: list[Found], old: dict[str, Known], run: JobRun) -> int:
    """Set the fingerprint of every file. Returns how many bytes had to be read."""
    total, done = 0, 0
    todo = []
    for i in items:
        for f in i.files:
            had = old.get(i.key, {}).get(f["path"])
            same = had and (had["bytes"], had["mtime_ns"]) == (f["bytes"], f["mtime_ns"])
            if had and same and had["sha256"]:
                f["sha256"] = had["sha256"]
            else:
                todo.append(f)
                total += f["bytes"]
    for f in todo:
        f["sha256"], n = fingerprint(root / f["path"], run.check)
        done += n
        run.progress = max(run.progress, min(95, 100 * done // max(total, 1)))
    return done


# --- merging -------------------------------------------------------------------------------------


def merge_posts(old: list[dict[str, Any]], new: list[dict[str, Any]]) -> list[dict[str, Any]]:
    posts = {(p["platform"], p["post_id"]): p for p in old}
    for p in new:
        had = posts.get((p["platform"], p["post_id"]))
        if had is None or had["status"] != "published" or p["status"] == "published":
            posts[p["platform"], p["post_id"]] = p
    return [posts[k] for k in sorted(posts)]


def merge_schedule(old: list[dict[str, Any]], new: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A post that was seen online is not planned again because its record went missing."""
    seen = {p["platform"]: p for p in old if p["state"] == "published"}
    return [seen[p["platform"]] if p["state"] == "waiting" and p["platform"] in seen else p
            for p in new]  # fmt: skip


def merge_details(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """What was read from a finished reel outlives its files; the plan is always the present one."""
    return {**{k: v for k, v in old.items() if k in ("quality", "youtube", "retention")},
            **new}  # fmt: skip


def merge(found: Found, old: Item | None) -> dict[str, Any]:
    """The row after this scan: what is there now, and what is known from before."""
    paths = {f["path"] for f in found.files}
    gone = [{**f, "available": False} for f in (old.files if old else []) if f["path"] not in paths]
    readings = {(r["platform"], r["observed_at"]): r for r in (old.readings if old else [])}
    readings |= {(r["platform"], r["observed_at"]): r for r in found.readings}
    video = next((f["sha256"] for f in found.files if f["role"] == "video"), None)
    plan = found.plan
    if found.unread and old:
        timed = {"stage": old.stage, "scheduled_at": old.scheduled_at, "schedule": old.schedule}
    else:
        timed = {
            "stage": plan.stage if plan else None, "scheduled_at": plan.at if plan else None,
            "schedule": merge_schedule(old.schedule if old else [], plan.posts) if plan else [],
        }  # fmt: skip
    return {
        "title": found.title,
        "caption": found.caption or (old.caption if old else ""),
        "labels": found.labels or (old.labels if old else {}),
        "seconds": found.seconds or (old.seconds if old else None),
        "files": (found.files + gone)[: 2 * MAX_FILES],
        "files_left_out": found.left_out,
        # The folder's own word for it only when the file is gone and was never read.
        "video_sha256": video or (old.video_sha256 if old else None) or found.declared,
        "posts": merge_posts(old.posts if old else [], found.posts),
        "readings": [readings[k] for k in sorted(readings)],
        # A campaign can still name a reel whose folder is gone.
        "missing": not found.files and bool(old and old.files),
        "details": merge_details(old.details if old else {}, found.details),
        **timed,
    }


async def lock(db: AsyncSession, brand: str) -> None:
    """The scan and the look of every minute write the same rows."""
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('studio.content'), hashtext(:b))"),
        {"b": brand},
    )


async def run_discover(run: JobRun) -> Outcome:
    brand, roots = run.job.brand_id, run.studio.STUDIO_CONTENT_ROOTS.get(run.job.brand_id, {})
    if not roots:
        raise StudioError(409, "no_content_folders", "This brand has no production folders.")
    async with run.maker() as db:
        rows = {
            i.source_key: i for i in await db.scalars(select(Item).where(Item.brand_id == brand))
        }
        db.expunge_all()
    old = {k: {f["path"]: f for f in i.files} for k, i in rows.items()}

    unread: set[str] = set()

    def look() -> tuple[list[Found], list[str], dict[str, int]]:
        items: list[Found] = []
        complete: list[str] = []
        count = {"folders": 0, "bytes_read": 0, "other_brands": 0}
        for name, path in sorted(roots.items()):
            try:
                walker = Walker(brand, name, Path(path), run.check)
            except campaign.Unreadable as exc:
                raise StudioError(
                    503, "content_unreadable", f"{exc} in “{name}” cannot be read right now."
                ) from None
            s = walker.run()
            if walker.said:
                unread.update(f"{name}:{p}" for p in walker.said.unread)
            count["bytes_read"] += _fill(Path(path), s.items, old, run)
            count["folders"] += s.folders
            count["other_brands"] += s.other_brands
            items += s.items
            if not s.truncated:
                complete.append(name)
        return items, complete, count

    items, complete, count = await asyncio.to_thread(look)
    keys = {i.key for i in items} | unread
    lost = [
        r.id for k, r in rows.items()
        if k not in keys and not r.missing and k.partition(":")[0] in complete
    ]  # fmt: skip

    def again() -> dict[str, campaign.Record]:
        """Reading the videos can take minutes; the schedule went on meanwhile."""
        now: dict[str, campaign.Record] = {}
        for name, path in roots.items():
            with contextlib.suppress(campaign.Unreadable):
                said = campaign.read(Path(path), brand)
                now |= {f"{name}:{r.path}": r for r in (said.records.values() if said else ())}
        return now

    async def apply(db: AsyncSession) -> dict[str, Any]:
        await lock(db, brand)
        gone, same, now = len(lost), [], await asyncio.to_thread(again)
        have = {
            i.source_key: i for i in await db.scalars(select(Item).where(Item.brand_id == brand))
        }
        for i in sorted(items, key=lambda i: i.key):
            if (rec := now.get(i.key)) is not None:
                i.plan, i.unread, i.details = rec, False, merge_details(i.details, rec.details)
                i.posts = posts_of(rec.said) if rec.slot else []
            had = have.get(i.key)
            new = merge(i, had)
            gone += new["missing"]
            if had is not None and all(getattr(had, k) == v for k, v in new.items()):
                same.append(had.id)
                continue
            row = insert(Item).values(brand_id=brand, source_key=i.key, **new)
            await db.execute(
                row.on_conflict_do_update(
                    constraint="uq_content_items_brand_id_source_key",
                    set_={**{k: row.excluded[k] for k in new}, "last_seen_at": func.now()},
                )
            )
        if same:
            await db.execute(
                update(Item).where(Item.id.in_(same)).values(last_seen_at=func.now())
                .execution_options(synchronize_session=False)
            )  # fmt: skip
        if lost:
            await db.execute(update(Item).where(Item.id.in_(lost)).values(missing=True))
            # No longer planned either. A post that was sent stays where it was.
            seen = Item.posts.contains([{"status": "published"}])
            await db.execute(
                update(Item).where(Item.id.in_(lost), ~seen)
                .values(stage=None, scheduled_at=None, schedule=[])
            )  # fmt: skip
        return {
            "items": len(items), "new": len({i.key for i in items} - rows.keys()), "missing": gone,
            "complete": len(complete) == len(roots), **count,
        }  # fmt: skip

    return Outcome({}, apply)
