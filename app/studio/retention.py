"""Freeing disk space after publishing: archive first, delete much later (docs/54-studio.md).

The database says where a file belongs, and `settle` moves files there:

    asset                       file
    quarantined_at is null      at its path
    quarantined_at set          at archive/<path>
    purged_at set               gone

The decision is stored before a file moves. A move that a crash interrupted is finished by running
`settle` again, and a restore is the same step the other way. A rename keeps size, time and inode,
so a restored file is the registered one.

Only the large videos of a project are touched, and only once every post of it is confirmed as
published. Covers, sounds, sources, project files and all records stay.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import get_logger
from app.models.studio import (
    StudioApproval,
    StudioAsset,
    StudioBrand,
    StudioJob,
    StudioLibraryItem,
    StudioProject,
    StudioPublication,
)
from app.studio import copies, jobs, projects, protection
from app.studio.errors import StudioError
from app.studio.files import Identity, StudioFiles
from app.studio.rendering import record
from app.studio.run import JobRun, Outcome
from app.studio.settings import StudioSettings

log = get_logger("studio.retention")
KIND = "retention"
RECHECK = "recheck"
ROLES = ("original_video", "export", "proxy")
PER_NIGHT = 50
ORPHAN_DAYS = 7
SHOWN = 100


@dataclass(slots=True)
class State:
    """What retention may do with one project, from the database alone."""

    keep: bool
    brand_days: int | None
    # Why it may not be archived now; "too_recent" does not stop a person.
    reasons: list[str] = field(default_factory=list)
    files: list[StudioAsset] = field(default_factory=list)
    archived: list[StudioAsset] = field(default_factory=list)
    purged: int = 0
    # Every file retention may touch, whatever its state.
    all: list[StudioAsset] = field(default_factory=list)
    last_post: datetime | None = None

    @property
    def archive_at(self) -> datetime | None:
        """When it is archived without anyone asking."""
        if self.keep or self.brand_days is None or self.last_post is None or not self.files:
            return None
        if set(self.reasons) - {"too_recent"}:
            return None
        return self.last_post + timedelta(days=self.brand_days)


async def inspect(db: AsyncSession, brand: str, pid: str, *, lock: bool = False) -> State:
    p = await projects.get_project(db, brand, pid, lock=lock)
    b = await db.get(StudioBrand, brand)
    assert b is not None
    s = State(keep=p.keep_media, brand_days=b.retention_days)
    for a in (await projects.get_assets(db, brand, pid)).values():
        if a.role in ROLES:
            s.all.append(a)
        if a.purged_at is not None:
            s.purged += 1
        elif a.quarantined_at is not None:
            s.archived.append(a)
        elif a.role in ROLES:
            s.files.append(a)
    # A file two assets point to is not this project's alone.
    shared = set(
        await db.scalars(
            select(StudioAsset.path)
            .where(StudioAsset.path.in_([a.path for a in s.files]))
            .group_by(StudioAsset.path)
            .having(func.count() > 1)
        )
    )
    s.files = [a for a in s.files if a.path not in shared]
    q = StudioPublication
    posts = (
        await db.execute(
            select(q.status, q.published_at, StudioApproval.revision)
            .join(StudioApproval, StudioApproval.id == q.approval_id)
            .where(q.brand_id == brand, q.project_id == pid, q.status != "cancelled")
        )
    ).all()
    if s.keep:
        s.reasons.append("kept")
    if not posts:
        s.reasons.append("not_published")
    elif any(x.status != "published" for x in posts):
        s.reasons.append("posts_open")  # waiting, failed, missed or unclear
    else:
        s.last_post = max(x.published_at for x in posts)
        if any(x.revision != p.current_revision for x in posts):
            s.reasons.append("edited_since")
        now = await db.scalar(select(func.now()))
        assert now is not None
        if s.brand_days is not None and s.last_post > now - timedelta(days=s.brand_days):
            s.reasons.append("too_recent")
    busy = await db.scalar(
        select(StudioJob.id)
        .where(
            StudioJob.brand_id == brand, StudioJob.project_id == pid,
            StudioJob.kind != KIND, StudioJob.status.in_(jobs.OPEN),
        )
        .limit(1)
    )  # fmt: skip
    if busy is not None:
        s.reasons.append("work_running")
    if await protection.in_campaign(db, brand, pid):
        s.reasons.append("campaign")
    if not s.files and not s.archived:
        s.reasons.append("nothing_to_archive")
    return s


def purge_at(s: State, studio: StudioSettings) -> datetime | None:
    if not s.archived or s.keep or not studio.STUDIO_RETENTION_ENABLED:
        return None
    since = max(a.quarantined_at for a in s.archived if a.quarantined_at is not None)
    return since + timedelta(days=studio.STUDIO_QUARANTINE_DAYS)


# --- files -------------------------------------------------------------------------------------


def settle(files: StudioFiles, assets: list[StudioAsset]) -> dict[str, list[str]]:
    """Move files to where the database says they belong. Safe to repeat at any time; a file
    that is not the registered one is never moved or deleted. One that cannot go to its place,
    because another file is there, does not hold up the others."""
    out: dict[str, list[str]] = {"moved": [], "deleted": [], "missing": []}
    for a in assets:
        want = Identity(a.bytes, a.mtime_ns, a.inode)
        here, there = a.path, archive_path(a)
        if a.purged_at is not None:
            if files.identity(there) == want:
                files.remove(there)
                out["deleted"].append(a.id)
            continue
        if a.quarantined_at is None:
            here, there = there, here
        if files.identity(here) == want:
            try:
                files.move(here, there)
            except StudioError as exc:
                if exc.code != "file_exists":
                    raise
                out["missing"].append(a.id)
                continue
            out["moved"].append(a.id)
        elif files.identity(there) != want:
            out["missing"].append(a.id)
    return out


def archive_path(a: StudioAsset) -> str:
    return f"archive/{a.path}"


def place(a: StudioAsset) -> str:
    return a.path if a.quarantined_at is None else archive_path(a)


# --- jobs --------------------------------------------------------------------------------------


async def _mark(run: JobRun, action: str) -> tuple[list[StudioAsset], int]:
    """Store the decision, once. Returns the project's files for `settle`, and the bytes that
    are decided about now (0 when a crash left only the moves to do)."""
    brand, pid = run.job.brand_id, str(run.job.project_id)
    by_person = run.job.created_by is not None
    changed: list[StudioAsset] = []
    async with run.maker() as db, db.begin():
        s = await inspect(db, brand, pid, lock=True)
        now = await db.scalar(select(func.now()))
        assert now is not None
        if action == "archive" and not s.archived:
            against = set(s.reasons) - ({"too_recent"} if by_person else set())
            if against or (not by_person and s.brand_days is None):
                raise StudioError(
                    409, "not_archivable", f"Not possible now: {', '.join(sorted(against))}."
                )
            changed = [a for a in s.files if run.files.present(a)]
            for a in changed:
                a.quarantined_at = now
        elif action == "restore":
            changed = s.archived
            for a in changed:
                a.quarantined_at = None
            p = await projects.get_project(db, brand, pid)
            p.keep_media = True  # or the next night would archive it again
        elif action == "purge" and (s.archived or not s.purged):
            at = purge_at(s, run.studio)
            if at is None or at > now or s.reasons:
                raise StudioError(409, "not_purgeable", "The project changed; nothing deleted.")
            why = await copies.missing_for(db, run.studio, brand, s.archived)
            if why is not None:
                raise StudioError(409, why, "Not deleted: there is no tested copy elsewhere.")
            changed = s.archived
            for a in changed:
                a.purged_at = now
        if changed:
            record(run, f"media_{action}d", assets=[a.id for a in changed],
                   bytes=sum(a.bytes for a in changed))(db)  # fmt: skip
        await db.flush()
        db.expunge_all()
    return s.all, sum(a.bytes for a in changed)


async def run_retention(run: JobRun) -> Outcome:
    action = str(run.job.payload["action"])
    if action == "tidy":
        return await _tidy(run)
    assets, size = await _mark(run, action)
    done = await asyncio.to_thread(settle, run.files, assets)
    if done["missing"]:
        log.warning("studio_media_missing", project=run.job.project_id, assets=done["missing"])
    return Outcome({**done, "bytes": size})


async def _tidy(run: JobRun) -> Outcome:
    """Nightly for one brand: finish interrupted moves and remove what crashes left behind."""
    brand, files = run.job.brand_id, run.files
    temp = await asyncio.to_thread(files.clean_temp)
    # List the files first: one that is registered meanwhile is then found in the database.
    renders = await asyncio.to_thread(files.old_files, f"renders/{brand}", ORPHAN_DAYS)
    generated = await asyncio.to_thread(files.old_files, f"generated/{brand}", ORPHAN_DAYS)
    a = StudioAsset
    async with run.maker() as db:
        rows = list(await db.scalars(select(a).where(a.brand_id == brand, a.role.in_(ROLES))))
        known = set(await db.scalars(select(a.path).where(a.brand_id == brand)))
        db.expunge_all()
    settled = await asyncio.to_thread(settle, files, rows)
    freed = 0
    for path, size in renders:
        run.check()
        if path not in known:  # only Studio writes here, and it can render the file again
            await asyncio.to_thread(files.remove, path)
            freed += size
    # Uploads and paid AI results are not deleted, only counted.
    stray = [p for p, _ in generated if p not in known]
    if stray:
        log.warning("studio_unregistered_files", brand=brand, count=len(stray))
    return Outcome(
        {"temp_removed": temp, "orphan_bytes_removed": freed, "unregistered": stray[:SHOWN],
         "moved": settled["moved"][:SHOWN], "deleted": settled["deleted"][:SHOWN],
         "missing": settled["missing"][:SHOWN]}
    )  # fmt: skip


async def run_recheck(run: JobRun) -> Outcome:
    """After a restore from backup: files have new inodes and times. Each file that looks
    different is hashed, and accepted when its content is the registered one."""
    a, brand = StudioAsset, run.job.brand_id
    async with run.maker() as db:
        rows = list(
            await db.scalars(
                select(a).where(a.brand_id == brand, a.purged_at.is_(None)).order_by(
                    a.project_id, a.id)
            )
        )  # fmt: skip
        db.expunge_all()
    updated, missing, changed = 0, [], []
    for i, x in enumerate(rows):
        run.check()
        run.progress = int(99 * i / len(rows))
        name = f"{x.project_id}/{x.id}"
        found = await asyncio.to_thread(run.files.identity, place(x))
        if found is None:
            missing.append(name)
        elif found != Identity(x.bytes, x.mtime_ns, x.inode):
            h = await asyncio.to_thread(run.files.hash, place(x))
            if h.sha256 != x.sha256:
                changed.append(name)
                continue
            async with run.maker() as db, db.begin():
                await db.execute(
                    update(a)
                    .where(a.brand_id == brand, a.project_id == x.project_id, a.id == x.id,
                           a.sha256 == x.sha256)
                    .values(mtime_ns=h.identity.mtime_ns, inode=h.identity.inode)
                )  # fmt: skip
            updated += 1
    n = StudioLibraryItem
    async with run.maker() as db:
        items = list(await db.scalars(select(n).where(n.brand_id == brand, n.path.is_not(None))))
        db.expunge_all()
    for item in items:
        run.check()
        path, name = str(item.path), f"library/{item.id}"
        found = await asyncio.to_thread(run.files.identity, path)
        if found is None:
            missing.append(name)
        elif found != Identity(item.bytes or 0, item.mtime_ns or 0, item.inode or 0):
            h = await asyncio.to_thread(run.files.hash, path)
            if h.sha256 != item.sha256:
                changed.append(name)
                continue
            async with run.maker() as db, db.begin():
                await db.execute(
                    update(n)
                    .where(n.id == item.id)
                    .values(mtime_ns=h.identity.mtime_ns, inode=h.identity.inode)
                )
            updated += 1
    return Outcome(
        {"checked": len(rows) + len(items), "updated": updated, "missing_count": len(missing),
         "changed_count": len(changed), "missing": missing[:SHOWN], "changed": changed[:SHOWN]}
    )  # fmt: skip


# --- the nightly task --------------------------------------------------------------------------


async def plan_night(
    maker: async_sessionmaker[AsyncSession], studio: StudioSettings
) -> dict[str, int]:
    """Called by the scheduler: queue what is due. The Studio worker, which has the disk, does it
    and checks everything again."""
    # "no_copy": due to be deleted, but not copied to another disk and tested yet.
    count = {"tidy": 0, "archive": 0, "purge": 0, "no_copy": 0}
    p, a = StudioProject, StudioAsset
    async with maker() as db:
        now = await db.scalar(select(func.now()))
        assert now is not None
        brands = list(await db.scalars(select(StudioBrand).where(StudioBrand.enabled)))
        db.expunge_all()
    day = now.date().isoformat()

    async def queue(brand: str, action: str, pid: str | None = None) -> None:
        async with maker() as db, db.begin():
            _, new = await jobs.submit(
                db, brand=brand, kind=KIND, project_id=pid, payload={"action": action},
                idempotency_key=f"{action}:{day}:{pid or ''}"[:160], created_by=None,
            )  # fmt: skip
        count[action] += new

    for b in brands:
        await queue(b.id, "tidy")
        async with maker() as db:
            published = (
                select(StudioPublication.project_id)
                .where(
                    StudioPublication.brand_id == b.id,
                    StudioPublication.status == "published",
                    StudioPublication.published_at < now - timedelta(days=b.retention_days or 0),
                )
            )  # fmt: skip
            archived = select(a.project_id).where(
                a.brand_id == b.id, a.quarantined_at.is_not(None), a.purged_at.is_(None)
            )
            present = select(a.project_id).where(
                a.brand_id == b.id, a.role.in_(ROLES), a.quarantined_at.is_(None)
            )
            purge = await db.scalars(
                select(p.id).where(
                    p.brand_id == b.id, ~p.keep_media, p.id.in_(archived.where(
                        a.quarantined_at < now - timedelta(days=studio.STUDIO_QUARANTINE_DAYS)))
                ).order_by(p.id).limit(PER_NIGHT)
            )  # fmt: skip
            due = []
            for pid in purge.all():
                s = await inspect(db, b.id, pid)
                if await copies.missing_for(db, studio, b.id, s.archived) is None:
                    due.append(("purge", pid))
                else:
                    count["no_copy"] += 1
            if b.retention_days is not None:
                archive = await db.scalars(
                    select(p.id)
                    .where(p.brand_id == b.id, ~p.keep_media, p.id.in_(published),
                           p.id.in_(present), p.id.not_in(archived))
                    .order_by(p.updated_at, p.id)
                )  # fmt: skip
                for pid in archive:
                    if len(due) >= 2 * PER_NIGHT:
                        break
                    if not (await inspect(db, b.id, pid)).reasons:
                        due.append(("archive", pid))
        for action, pid in due:
            await queue(b.id, action, pid)
    return count
