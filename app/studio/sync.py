"""Projects that follow a production folder outside Studio (docs/54-studio.md).

A finished video of a folder named in STUDIO_CONTENT_SYNC gets a project of its own, and when the
folder replaces the video, the title, the caption or the cover, the project gets a new revision.
The watcher queues one job per content whose newest state has not been taken yet.

- The folder is only read. Its video is copied, because the folder may replace it at any time and
  approved bytes must stay what they were. Content that the project has already is not copied.
- Older revisions and their files stay.
- What a person changed stays: their words and cover are kept, and a project with a timeline, cuts,
  an approval or a waiting post keeps its video. The new one is then only added to its files
  (`waiting`), and a person decides (`take`).
- News that an approval or a waiting post held back is taken when that has ended (`pending`).
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path, PurePosixPath
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.studio import StudioAsset, StudioContentItem, StudioProject, StudioRevision
from app.studio import jobs, projects, protection
from app.studio.documents import hash_obj
from app.studio.errors import StudioError
from app.studio.files import MEDIA_TYPES, media_type_for, open_below
from app.studio.media import PROBED
from app.studio.rendering import record, work_dir
from app.studio.run import JobRun, Outcome
from app.studio.settings import StudioSettings, SyncRule

Item = StudioContentItem
KIND = "sync"
READY = ("completed", "scheduled", "published")
MAX_OPEN = 5
PRIORITY = -1  # after what a person asks for
# The disk is slow and other programs live on it: writing in bursts would hold them up.
CHUNK, BYTES_PER_S = 256 * 1024, 2 * 1024 * 1024
MAX_EXTRAS, MAX_EXTRA_BYTES = 40, 300 * 1024 * 1024
WORDS = ("title", "caption")
EXTRAS = {"narration": "narration", "audio": "sound_effect", "script": "source",
          "license": "source"}  # fmt: skip
KNOWN = {*MEDIA_TYPES, ".md"}
CREDIT = re.compile(r"©|\(c\)|\bCC[ -]BY\b|\bCC0\b|adapted from", re.I)


# --- what the folder says ------------------------------------------------------------------------


def _file(item: Item, role: str) -> dict[str, Any] | None:
    return next(
        (f for f in item.files if f["role"] == role and f["available"] and f["sha256"]), None
    )


def said(item: Item) -> dict[str, Any] | None:
    """The content's present state. None: it has no video that can be taken."""
    video, cover = _file(item, "video"), _file(item, "cover")
    if video is None:
        return None
    return {
        "video": video["sha256"], "cover": cover["sha256"] if cover else None,
        "title": item.title[:200], "caption": item.caption,
    }  # fmt: skip


def source_of(item: Item) -> str:
    return item.source_key.partition(":")[0]


def name_of(item: Item, rule: SyncRule) -> str:
    """The project id that belongs to this content."""
    last = re.sub(r"[^A-Za-z0-9_.-]+", "-", PurePosixPath(item.source_key.partition(":")[2]).name)
    return f"{rule.prefix}{last}"[:100]


def credits(caption: str) -> str:
    """The lines of a caption that name somebody else's work."""
    return " ".join(x.strip() for x in caption.splitlines() if CREDIT.search(x))[:500]


def rules_of(studio: StudioSettings, brand: str) -> dict[str, SyncRule]:
    roots = studio.STUDIO_CONTENT_ROOTS.get(brand, {})
    return {n: r for n, r in studio.STUDIO_CONTENT_SYNC.get(brand, {}).items() if n in roots}


async def queue(db: AsyncSession, studio: StudioSettings, brand: str) -> int:
    """Ask for a job for every content whose newest state was not taken. What is posted first
    goes first; a job that failed is tried again the next day."""
    rules, n = rules_of(studio, brand), 0
    if not rules:
        return 0
    p = StudioProject
    rows = await db.execute(
        select(Item, p.state)
        .outerjoin(p, (p.brand_id == Item.brand_id) & (p.id == Item.project_id))
        .where(Item.brand_id == brand, Item.stage.in_(READY), Item.missing.is_(False))
        .order_by(Item.scheduled_at.asc().nulls_last(), Item.source_key)
    )
    for item, state in rows.tuples():
        now = said(item)
        if source_of(item) not in rules or now is None or state == "archived":
            continue
        # A new version lies in the folder before it is checked; the campaign then says so.
        if item.details.get("redrawn"):
            continue
        if item.synced.get("sign") == (sign := hash_obj(now)):
            held = item.synced.get("held") and item.project_id
            if not held or await protection.promised(db, brand, held):
                continue
        follows = hash_obj(item.project_id)[:8]
        try:
            job, new = await jobs.submit(
                db, brand=brand, kind=KIND, project_id=item.project_id, priority=PRIORITY,
                payload={"content": str(item.id), "sign": sign}, max_open=MAX_OPEN, created_by=None,
                idempotency_key=f"{item.id}:{sign[:32]}:{follows}:{date.today().isoformat()}",
            )  # fmt: skip
            if job.status == "succeeded":  # and yet there is something to take:
                await jobs.again(db, job)  # the folder went back to an earlier state
                new = True
        except StudioError as exc:
            if exc.code == "queue_full":  # the rest at a later look
                break
            continue
        n += new
    return n


# --- the project of a content --------------------------------------------------------------------


async def _project(
    db: AsyncSession, brand: str, item: Item, rule: SyncRule
) -> tuple[StudioProject | None, str]:
    """(the project that follows this content or will, the id for a new one). Its name decides
    before its video does: an old copy of a replaced video is not that video's reel."""
    p = StudioProject
    if item.project_id is not None:
        return await projects.get_project(db, brand, item.project_id), item.project_id
    others = list(await db.scalars(select(Item).where(Item.brand_id == brand, Item.id != item.id)))
    taken = {i.project_id for i in others if i.project_id}
    name = name_of(item, rule)
    own = await db.scalar(
        select(p).where(p.brand_id == brand, or_(p.id == name, p.folder == name)).limit(1)
    )
    if own is not None and own.id not in taken:
        return own, own.id
    if own is not None:  # two folders of the same name
        name = f"{name}-{hash_obj(item.source_key)[:8]}"
        own = await db.scalar(select(p).where(p.brand_id == brand, p.id == name))
        return own, name
    video = _file(item, "video")
    assert video is not None
    a = StudioAsset
    same = await db.scalars(
        select(p)
        .join(a, (a.brand_id == p.brand_id) & (a.project_id == p.id))
        .where(p.brand_id == brand, a.sha256 == video["sha256"], a.role == "original_video")
        .order_by(p.created_at, p.id)
    )
    named = {name_of(i, rule) for i in others if source_of(i) == source_of(item)}
    found = next((x for x in same if x.id not in taken | named), None)
    return found, found.id if found else name


async def _values(db: AsyncSession, rev: StudioRevision) -> dict[str, Any]:
    """A revision in the words of `said`."""
    ids = [i for i in (rev.video_asset_id, rev.cover_asset_id) if i]
    have = await projects.get_assets(db, rev.brand_id, rev.project_id, ids)
    v, c = rev.video_asset_id, rev.cover_asset_id
    return {
        "video": have[v].sha256 if v else None, "cover": have[c].sha256 if c else None,
        "title": rev.title, "caption": rev.caption,
    }  # fmt: skip


# --- copying -------------------------------------------------------------------------------------


def copy_slowly(root: Path, noted: dict[str, Any], out: Path, check: Callable[[], None]) -> None:
    """Copy a file that a scan noted, and make sure that it is still that file."""
    changed = StudioError(409, "asset_changed", "The file changed; the next scan notes it.")
    try:
        src = open_below(root, noted["path"])
    except OSError:
        raise changed from None
    h, n, began = hashlib.sha256(), 0, time.monotonic()
    try:
        if os.fstat(src).st_size != noted["bytes"]:
            raise changed
        with out.open("xb") as f:
            while chunk := os.read(src, CHUNK):
                check()
                h.update(chunk)
                f.write(chunk)
                n += len(chunk)
                if (ahead := n / BYTES_PER_S - (time.monotonic() - began)) > 0:
                    time.sleep(ahead)
    finally:
        os.close(src)
    if h.hexdigest() != noted["sha256"]:
        raise changed


@dataclass(slots=True)
class Taken:
    """A file that is in Studio's directory and will be registered with the job's end."""

    noted: dict[str, Any]
    role: str
    row: dict[str, Any]


def _asset_id(noted: dict[str, Any], role: str) -> str:
    stem = {"original_video": "video", "cover": "cover"}.get(role)
    stem = stem or re.sub(r"[^A-Za-z0-9_-]+", "-", PurePosixPath(noted["path"]).stem).strip("-_")
    return f"{stem[:60] or 'file'}-{noted['sha256'][:12]}"


def _wanted(item: Item, have: set[str], extras: bool) -> list[tuple[dict[str, Any], str]]:
    """(file, role) of what the project does not have."""
    out, size = [], 0
    for kind, role in (("video", "original_video"), ("cover", "cover")):
        f = _file(item, kind)
        if f is not None:
            out.append((f, role))
    for f in item.files if extras else ():
        role = EXTRAS.get(f["role"], "")
        suffix = PurePosixPath(f["path"]).suffix.lower()
        if not role or not f["available"] or not f["sha256"] or suffix not in KNOWN:
            continue
        if len(out) >= MAX_EXTRAS or size + f["bytes"] > MAX_EXTRA_BYTES:
            break
        if role == "sound_effect" and "music" in PurePosixPath(f["path"]).stem.lower():
            role = "music"
        size += f["bytes"]
        out.append((f, role))
    new = {f["sha256"]: (f, role) for f, role in reversed(out) if f["sha256"] not in have}
    return list(reversed(new.values()))


async def _fetch(
    run: JobRun, root: Path, folder: str, wanted: list[tuple[dict[str, Any], str]], used: set[str]
) -> list[Taken]:
    """Copy the files to Studio. `used`: paths of registered files, also of archived ones."""
    if not wanted:
        return []
    total, done, out = sum(f["bytes"] for f, _ in wanted), 0, []
    await asyncio.to_thread(run.files.require_space, total)
    async with work_dir(run) as work:
        for n, (f, role) in enumerate(wanted):
            run.check()
            suffix = PurePosixPath(f["path"]).suffix.lower()
            file = work / f"{n}{suffix}"
            kind = media_type_for(file.name)
            meta: dict[str, Any] = {"contentPath": f["path"]}
            try:
                await asyncio.to_thread(copy_slowly, root, f, file, run.check)
                if kind.startswith(PROBED):
                    meta["media"] = await run.tools.probe(file, kind)
            except StudioError as exc:
                if exc.status >= 500 or role in ("original_video", "cover"):
                    raise
                continue  # not needed for the project
            stem = f"projects/{run.job.brand_id}/{folder}/synced/{f['sha256']}"
            path = f"{stem}{suffix}"
            if path in used:  # an archived file goes back there when it is restored
                path = f"{stem}-{str(run.job.id)[:8]}{suffix}"
            found = await asyncio.to_thread(run.files.adopt, file, path)
            out.append(
                Taken(f, role, {
                    "path": path, "role": role, "media_type": kind, "sha256": found.sha256,
                    "bytes": found.identity.size, "mtime_ns": found.identity.mtime_ns,
                    "inode": found.identity.inode, "meta": meta,
                })
            )  # fmt: skip
            done += f["bytes"]
            run.progress = min(95, 95 * done // max(total, 1))
    return out


# --- the job -------------------------------------------------------------------------------------


async def run_sync(run: JobRun) -> Outcome:
    brand, content = run.job.brand_id, uuid.UUID(str(run.job.payload["content"]))
    async with run.maker() as db:
        item = await db.scalar(select(Item).where(Item.brand_id == brand, Item.id == content))
        now = said(item) if item is not None else None
        if item is None or now is None or hash_obj(now) != run.job.payload["sign"]:
            return Outcome({"result": "outdated"})  # the next look asks for the newer state
        rule = rules_of(run.studio, brand).get(source_of(item))
        if rule is None:
            raise StudioError(409, "sync_off", "This folder is not followed any more.")
        root = Path(run.studio.STUDIO_CONTENT_ROOTS[brand][source_of(item)])
        p, pid = await _project(db, brand, item, rule)
        have = await projects.get_assets(db, brand, pid) if p else {}
        known = {a.sha256 for a in have.values()}
        if p is not None:
            # What was archived to free space is copied again only to be shown again.
            here = await _values(
                db, await projects.get_revision(db, brand, pid, p.current_revision)
            )
            usable = {a.sha256 for a in have.values() if a.available}
            known -= {now[k] for k in ("video", "cover") if now[k] != here[k]} - usable
        used = {a.path for a in have.values()}
        # The sound and the script of another version belong to it.
        extras = p is None or now["video"] not in {a.sha256 for a in have.values()}
        active = p is None or p.state == "active"
        folder = (p.folder if p else None) or pid
        db.expunge_all()
    wanted = _wanted(item, known, extras) if active else []
    taken = await _fetch(run, root, folder, wanted, used)

    async def apply(db: AsyncSession) -> dict[str, Any]:
        if p is None:
            db.add(StudioProject(brand_id=brand, id=pid, folder=pid, labels=item.labels))
            await db.flush()
        own = await projects.get_project(db, brand, pid, lock=True)
        row = await db.scalar(select(Item).where(Item.id == content).with_for_update())
        assert row is not None
        row.project_id = pid
        if own.state != "active":  # it is followed again when somebody restores it
            return {"result": "archived", "project_id": pid}
        result = await _merge(db, run, own, row, now, taken, new=p is None, rule=rule)
        if result["result"] != "same":
            record(run, "content_synced", content=str(content), synced_project=pid, **result)(db)
        return {"project_id": pid, **result}

    return Outcome({}, apply)


async def _register(
    db: AsyncSession, brand: str, pid: str, taken: list[Taken], rule: SyncRule, caption: str,
    cur: StudioRevision | None,
) -> dict[str, StudioAsset]:  # fmt: skip
    """Add the files. Returns the project's usable files by content."""
    have = await projects.get_assets(db, brand, pid)
    before = {
        "original_video": have.get(cur.video_asset_id or "") if cur else None,
        "cover": have.get(cur.cover_asset_id or "") if cur else None,
    }
    for t in taken:
        if any(a.sha256 == t.row["sha256"] and a.available for a in have.values()):
            continue
        base, old = _asset_id(t.noted, t.role), before.get(t.role)
        aid = next(i for i in (base, *(f"{base}-{n}" for n in range(2, 1000))) if i not in have)
        a = StudioAsset(
            brand_id=brand, project_id=pid, id=aid, **t.row,
            license=old.license if old else rule.license,
            attribution=old.attribution if old else credits(caption),
        )  # fmt: skip
        db.add(a)
        have[aid] = a
    await db.flush()
    return {a.sha256: a for a in have.values() if a.available}


async def _merge(
    db: AsyncSession, run: JobRun, p: StudioProject, item: Item, now: dict[str, Any],
    taken: list[Taken], *, new: bool, rule: SyncRule,
) -> dict[str, Any]:  # fmt: skip
    brand, sign = p.brand_id, hash_obj(now)
    if new:
        by_sha = await _register(db, brand, p.id, taken, rule, now["caption"], None)
        cover = by_sha.get(now["cover"] or "")
        db.add(
            await projects.new_revision(
                db, brand=brand, project_id=p.id, number=1, title=now["title"],
                caption=now["caption"], video_asset_id=by_sha[now["video"]].id,
                cover_asset_id=cover.id if cover else None, timeline=None,
                timeline_validation="flattened", frame_edit=None, original_visual_hash=None,
                note="Taken over from the campaign", actor=None,
            )
        )  # fmt: skip
        await db.flush()
        item.synced = {"sign": sign, "from": now, "left": now, "waiting": None, "held": []}
        return {"result": "created", "revision": 1}
    cur = await projects.get_revision(db, brand, p.id, p.current_revision)
    by_sha = await _register(db, brand, p.id, taken, rule, now["caption"], cur)
    here = await _values(db, cur)
    first = await projects.get_revision(db, brand, p.id, 1)
    left = item.synced.get("left") or await _values(db, first)
    before = item.synced.get("from")
    if before is None:  # imported by a person: only another video or cover is news
        news = {k for k in ("video", "cover") if now[k] and now[k] != left[k]}
        news |= set(WORDS) if "video" in news else set()
    else:
        news = {k for k in now if now[k] != before[k] and now[k] is not None}
    # `left`: what the project last had from the folder. Anything else in it is a person's.
    news |= set(item.synced.get("owed") or ())
    news |= {"video"}
    news = {k for k in news if now[k] and now[k] != here[k]}
    can = {k for k in news if here[k] == left[k]}
    promised = bool(can) and bool(await protection.promised(db, brand, p.id))
    # Words and cover belong to the video: beside cuts of an older one they wait with the new one.
    edited = cur.timeline is not None or cur.frame_edit is not None
    take = set() if promised or (edited and here["video"] != now["video"]) else can
    if any(now[k] not in by_sha for k in take & {"video", "cover"}):
        raise StudioError(409, "project_changed", "The project changed meanwhile.")
    left = {**left, **{k: now[k] for k in take}}
    if take:
        rev, _, _ = await projects.revise(
            db, brand, p.id, base_revision=cur.number, actor=None,
            note="New version from the campaign", **_changes(take, now, by_sha),
        )  # fmt: skip
        here = await _values(db, rev)
    newer = by_sha.get(now["video"]) if here["video"] != now["video"] else None
    waiting = newer.id if newer else None
    # Held back by a promise only: taken as soon as that has ended.
    held = sorted(can) if promised else []
    # Not taken yet, for whatever reason: comes with the next thing that is taken.
    owed = sorted(can - take)
    item.synced = {
        "sign": sign, "from": now, "left": left, "waiting": waiting, "held": held, "owed": owed,
    }  # fmt: skip
    kept = sorted(news - take)
    what = "revised" if take else "waiting" if waiting else "kept" if kept else "same"
    return {"result": what, "changed": sorted(take), "kept": kept, "waiting": waiting}


def _changes(take: set[str], now: dict[str, Any], by_sha: dict[str, StudioAsset]) -> dict[str, Any]:
    out: dict[str, Any] = {k: now[k] for k in take if k in WORDS}
    if "video" in take:
        out["video_asset_id"] = by_sha[now["video"]].id
    if "cover" in take:
        out["cover_asset_id"] = by_sha[now["cover"]].id
    return out


# --- a person's decision -------------------------------------------------------------------------


async def take(
    db: AsyncSession, brand: str, project_id: str, *, base_revision: int, actor: uuid.UUID,
    expect_approval: uuid.UUID | None,
) -> tuple[StudioRevision, bool, list[uuid.UUID]]:  # fmt: skip
    """Continue with the campaign's newer video: a new revision without the cuts of the old one.
    A title, caption or cover that a person changed stays."""
    await projects.get_project(db, brand, project_id, lock=True, active=True)
    item = await db.scalar(
        select(Item)
        .where(Item.brand_id == brand, Item.project_id == project_id)
        .with_for_update()
    )  # fmt: skip
    if item is None or not item.synced.get("waiting"):
        raise StudioError(409, "nothing_newer", "The campaign has no newer video for this project.")
    cur = await projects.get_revision(db, brand, project_id, base_revision)
    if cur.timeline is not None:
        raise StudioError(
            422, "native_project",
            "This project is made of layers. The newer video is among its files; place it there.",
        )  # fmt: skip
    now, left, here = item.synced["from"], item.synced["left"], await _values(db, cur)
    have = await projects.get_assets(db, brand, project_id)
    by_sha = {a.sha256: a for a in have.values() if a.available}
    if now["video"] not in by_sha:
        raise StudioError(409, "asset_archived", "The newer video is archived; restore it first.")
    keys = {k for k in ("cover", *WORDS) if now[k] and here[k] == left[k] and now[k] != here[k]}
    if now["cover"] not in by_sha:
        keys.discard("cover")
    done = await projects.revise(
        db, brand, project_id, base_revision=base_revision, actor=actor, frame_edit=None,
        note="New version from the campaign", expect_approval=expect_approval,
        **_changes({"video", *keys}, now, by_sha),
    )  # fmt: skip
    left = {**left, "video": now["video"], **{k: now[k] for k in keys}}
    item.synced = {**item.synced, "left": left, "waiting": None, "held": [], "owed": []}
    return done
