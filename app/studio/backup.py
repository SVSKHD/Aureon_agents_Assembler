"""A second copy of Studio's media on another disk, and getting it back (docs/54-studio.md).

    <STUDIO_BACKUP_DIR>/.spasta-studio-backup      created by a person: this is the backup disk
    <STUDIO_BACKUP_DIR>/objects/ab/abcdef...       one file per content, named by its SHA-256
    <STUDIO_BACKUP_DIR>/index/<brand>.json         which file belongs where, without the database

A copy counts only after it was written, flushed and read back with the registered fingerprint.
Copies are never deleted or overwritten here, except one that is damaged. Reading and writing are
slowed to STUDIO_BACKUP_MB_PER_S, because the media disk is shared with other services.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import get_logger
from app.models.studio import (
    StudioAsset,
    StudioBrand,
    StudioLibraryItem,
    StudioMediaCopy,
    StudioProject,
)
from app.studio import jobs
from app.studio.copies import KIND, SKIPPED_ROLES, contents, last_test
from app.studio.errors import StudioError
from app.studio.files import GIB, READ_CHUNK, Identity, StudioFiles
from app.studio.rendering import record
from app.studio.retention import place
from app.studio.run import Cancelled, JobRun, Outcome
from app.studio.settings import StudioSettings

log = get_logger("studio.backup")
MARKER = ".spasta-studio-backup"
SHA = re.compile(r"^[0-9a-f]{64}$")
CHECK_AFTER = timedelta(days=30)
TEST_EVERY = timedelta(days=30)
TEST_FILES, TEST_BYTES = 5, 2 * GIB
SHOWN = 100
# Rendered files can be made again, so they come last when the backup disk is nearly full.
LAST_ROLES = ("export",)


def same_disk(a: Path, b: Path) -> bool:
    """Two partitions of one disk look like two disks here; docs/54 says so."""
    return a.stat().st_dev == b.stat().st_dev


class Pace:
    """Keeps a copy below a speed, and stops it when the job is cancelled."""

    def __init__(self, bytes_per_s: float, stopped: Callable[[], bool]) -> None:
        self.bytes_per_s, self.stopped = bytes_per_s, stopped
        self.began, self.done = time.monotonic(), 0

    def __call__(self, n: int) -> None:
        if self.stopped():
            raise Cancelled
        self.done += n
        ahead = self.done / self.bytes_per_s - (time.monotonic() - self.began)
        if ahead > 0:
            time.sleep(min(ahead, 5))


class Vault:
    """The backup folder. Every method blocks: call them in a thread."""

    def __init__(self, files: StudioFiles, studio: StudioSettings) -> None:
        self.files, self.root = files, Path(studio.STUDIO_BACKUP_DIR)
        self.configured = bool(studio.STUDIO_BACKUP_DIR)
        self.min_free = int(studio.STUDIO_BACKUP_MIN_FREE_GB * GIB)

    def require(self) -> None:
        if not self.configured:
            raise StudioError(409, "backup_not_configured", "No backup folder is set.")
        self.files.require_mount()
        try:
            ok = (self.root / MARKER).is_file() and not self.root.is_symlink()
            same = ok and same_disk(self.root, self.files.root)
        except OSError:
            ok = same = False
        if not ok:
            raise StudioError(503, "backup_unavailable", "The backup disk is not there.")
        if same:
            raise StudioError(
                409, "backup_same_disk", "The backup folder is on the media disk; use another one."
            )

    def has_room(self, incoming: int) -> bool:
        return shutil.disk_usage(self.root).free - incoming >= self.min_free

    def path(self, sha: str) -> Path:
        if not SHA.match(sha):
            raise ValueError("not a fingerprint")
        return self.root / "objects" / sha[:2] / sha

    @staticmethod
    def _copy(src: int, target: Path, pace: Pace) -> str:
        """Copy an open file to a new one, flushed. Returns the fingerprint of what was read."""
        h, offset = hashlib.sha256(), 0
        dst = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            while chunk := os.pread(src, READ_CHUNK, offset):
                h.update(chunk)
                left = memoryview(chunk)
                while left:
                    left = left[os.write(dst, left) :]
                offset += len(chunk)
                pace(len(chunk))
            os.fsync(dst)
            # The check that follows should read the disk, not this copy's memory.
            os.posix_fadvise(dst, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(dst)
        return h.hexdigest()

    @staticmethod
    def _hash(path: Path, pace: Pace) -> str | None:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return None
        h, offset = hashlib.sha256(), 0
        try:
            while chunk := os.pread(fd, READ_CHUNK, offset):
                h.update(chunk)
                offset += len(chunk)
                pace(len(chunk))
        except OSError:  # the disk cannot read it any more
            return None
        finally:
            os.close(fd)
        return h.hexdigest()

    def good(self, sha: str, pace: Pace) -> bool:
        return self._hash(self.path(sha), pace) == sha

    def put(self, relative: str, sha: str, pace: Pace) -> bool:
        """Copy one media file, and read the copy back. False: a good copy was there already."""
        final = self.path(sha)
        if final.exists():
            if self.good(sha, pace):
                return False
            final.unlink()
        final.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        new = final.with_name(f"{sha}.new")
        new.unlink(missing_ok=True)  # of an interrupted copy
        try:
            with self.files.open(relative) as src:
                if self._copy(src, new, pace) != sha:
                    raise StudioError(409, "asset_changed", "The file is not the registered one.")
            if self._hash(new, pace) != sha:
                raise StudioError(503, "backup_write_failed", "The copy could not be read back.")
            os.rename(new, final)
        except BaseException:
            new.unlink(missing_ok=True)
            raise
        fd = os.open(final.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        return True

    def fetch(self, sha: str, target: Path, pace: Pace) -> None:
        """Copy a file back, and read what was written."""
        try:
            fd = os.open(self.path(sha), os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            raise StudioError(404, "copy_missing", "There is no copy of this file.") from None
        try:
            found = self._copy(fd, target, pace)
        finally:
            os.close(fd)
        if found != sha or self._hash(target, pace) != sha:
            target.unlink(missing_ok=True)
            raise StudioError(409, "copy_damaged", "The copy is damaged; it was not used.")

    def write_index(self, brand: str, doc: dict[str, Any]) -> None:
        folder = self.root / "index"
        folder.mkdir(mode=0o700, exist_ok=True)
        new = folder / f"{brand}.json.new"
        with new.open("w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(new, folder / f"{brand}.json")


# --- jobs --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Entry:
    """One registered file: where it is, and which row says so."""

    row: StudioAsset | StudioLibraryItem
    path: str
    sha256: str
    bytes: int

    @property
    def purged(self) -> bool:
        """Deleted by retention: the copy is the only one left."""
        return isinstance(self.row, StudioAsset) and self.row.purged_at is not None

    @property
    def name(self) -> str:
        r = self.row
        return f"{r.project_id}/{r.id}" if isinstance(r, StudioAsset) else f"library/{r.id}"

    @property
    def registered(self) -> Identity:
        return Identity(self.bytes, self.row.mtime_ns or 0, self.row.inode or 0)


async def _entries(db: AsyncSession, brand: str, pid: str | None = None) -> list[Entry]:
    """The brand's files, the irreplaceable and newest ones first."""
    a, n, p = StudioAsset, StudioLibraryItem, StudioProject
    query = (
        select(a)
        .join(p, (p.brand_id == a.brand_id) & (p.id == a.project_id))
        .where(a.brand_id == brand, a.role.not_in(SKIPPED_ROLES))
        .order_by(a.role.in_(LAST_ROLES), p.created_at.desc(), a.project_id, a.id)
    )
    if pid is not None:
        query = query.where(a.project_id == pid)
    out = []
    if pid is None:
        items = await db.scalars(
            select(n).where(n.brand_id == brand, n.path.is_not(None)).order_by(n.created_at)
        )
        out = [Entry(i, str(i.path), str(i.sha256), i.bytes or 0) for i in items]
    out += [Entry(x, place(x), x.sha256, x.bytes) for x in await db.scalars(query)]
    return out


async def _note(run: JobRun, sha: str, size: int, **values: Any) -> None:
    row = insert(StudioMediaCopy).values(sha256=sha, bytes=size, error=None)
    async with run.maker() as db, db.begin():
        await db.execute(
            row.on_conflict_do_update(
                index_elements=["sha256"], set_={"error": None, "checked_at": func.now(), **values}
            )
        )


def _pace(run: JobRun) -> Pace:
    return Pace(run.studio.STUDIO_BACKUP_MB_PER_S * 1024 * 1024, run.stop.is_set)


async def _copy(run: JobRun, vault: Vault) -> Outcome:
    """Copy what has no copy, then read old copies again. Both share the night's limit."""
    brand, c = run.job.brand_id, StudioMediaCopy
    limit = int(run.studio.STUDIO_BACKUP_GB_PER_RUN * GIB)
    async with run.maker() as db:
        entries = await _entries(db, brand)
        have = set(await db.scalars(select(c.sha256).where(c.error.is_(None))))
        db.expunge_all()
    todo: dict[str, Entry] = {}  # once per content
    for e in entries:
        if not e.purged and e.sha256 not in have:
            todo.setdefault(e.sha256, e)
    done = copied = size = 0
    failed: list[str] = []
    full = False
    for e in todo.values():
        run.check()
        run.progress = int(90 * done / len(todo))
        if size and size + e.bytes > limit:
            break
        if not await asyncio.to_thread(vault.has_room, e.bytes):
            full = True
            break
        done += 1
        try:
            copied += await asyncio.to_thread(vault.put, e.path, e.sha256, _pace(run))
        except StudioError as exc:
            if exc.status >= 500:
                raise
            failed.append(f"{e.name}: {exc.code}")  # missing or changed: the recheck job's topic
            continue
        await _note(run, e.sha256, e.bytes, copied_at=func.now())
        size += e.bytes
    left = len(todo) - done
    checked = damaged = 0
    own = contents(brand, purged=True).subquery()
    async with run.maker() as db:
        old = (
            await db.execute(
                select(c.sha256, c.bytes)
                .where(c.sha256.in_(select(own.c.sha256)), c.error.is_(None),
                       c.checked_at < func.now() - CHECK_AFTER)
                .order_by(c.checked_at)
            )
        ).all()  # fmt: skip
    for sha, n in old:
        run.check()
        if size and size + n > limit:
            break
        size += n
        good = await asyncio.to_thread(vault.good, sha, _pace(run))
        async with run.maker() as db, db.begin():  # a damaged one is copied again next time
            await db.execute(
                update(c).where(c.sha256 == sha)
                .values(checked_at=func.now(), error=None if good else "damaged")
            )  # fmt: skip
        checked, damaged = checked + 1, damaged + (not good)
    await asyncio.to_thread(vault.write_index, brand, _index(brand, entries))
    result = {
        "copied": copied, "bytes": size, "left": left, "failed": failed[:SHOWN],
        "failed_count": len(failed), "checked": checked, "damaged": damaged,
    }  # fmt: skip
    if full:
        return Outcome(result, status="failed", code="backup_full",
                       message="The backup disk is below its free-space limit.")  # fmt: skip
    if damaged or failed:
        said = f"{len(failed)} files not copied, {damaged} copies damaged."
        return Outcome(result, status="failed", code="backup_incomplete", message=said)
    return Outcome(result)


def _index(brand: str, entries: list[Entry]) -> dict[str, Any]:
    return {
        "version": 1,
        "brand": brand,
        "files": [
            {"name": e.name, "path": e.row.path, "sha256": e.sha256, "bytes": e.bytes}
            for e in entries
        ],
    }


async def _test(run: JobRun, vault: Vault) -> Outcome:
    """Restore a few files into a work directory, compare them and remove them again."""
    c, own = StudioMediaCopy, contents(run.job.brand_id, purged=True).subquery()
    async with run.maker() as db:
        rows = (
            await db.execute(
                select(c.sha256, c.bytes)
                .where(c.sha256.in_(select(own.c.sha256)), c.error.is_(None))
                .order_by(c.restored_at.asc().nulls_first(), func.random())
                .limit(TEST_FILES)
            )
        ).all()
    if not rows:
        raise StudioError(409, "nothing_copied", "There is no copy to test yet.")
    await asyncio.to_thread(run.files.require_space, max(n for _, n in rows))
    tmp = await asyncio.to_thread(run.files.temp_dir)
    good, bad, size = 0, 0, 0
    try:
        for sha, n in rows:
            run.check()
            if size and size + n > TEST_BYTES:
                continue
            size += n
            error: str | None = None
            try:
                await asyncio.to_thread(vault.fetch, sha, tmp / sha, _pace(run))
            except StudioError as exc:
                error = exc.code[:64]
            finally:
                (tmp / sha).unlink(missing_ok=True)
            async with run.maker() as db, db.begin():
                await db.execute(
                    update(c).where(c.sha256 == sha)
                    .values(error=error, **({} if error else {"restored_at": func.now()}))
                )  # fmt: skip
            good, bad = good + (error is None), bad + (error is not None)
    finally:
        await asyncio.to_thread(shutil.rmtree, tmp, ignore_errors=True)
    result = {"restored": good, "damaged": bad, "bytes": size}
    if bad:
        return Outcome(result, status="failed", code="restore_test_failed",
                       message=f"{bad} of {good + bad} copies could not be restored.")  # fmt: skip
    return Outcome(result)


async def _register(run: JobRun, e: Entry, now: Identity) -> None:
    """The restored file is the registered one, with a new inode and time."""
    row: Any = type(e.row)
    async with run.maker() as db, db.begin():
        keys = [row.brand_id == e.row.brand_id, row.id == e.row.id, row.sha256 == e.sha256]
        values: dict[str, Any] = {"mtime_ns": now.mtime_ns, "inode": now.inode}
        if isinstance(e.row, StudioAsset):
            keys.append(row.project_id == e.row.project_id)
            if e.purged:  # deleted by retention, and wanted again
                values |= {"purged_at": None, "quarantined_at": None}
        await db.execute(update(row).where(*keys).values(**values))


async def _restore(run: JobRun, vault: Vault) -> Outcome:
    """Bring back what is missing or damaged. For one project also what retention deleted."""
    pid = run.job.project_id
    async with run.maker() as db:
        entries = await _entries(db, run.job.brand_id, pid)
        db.expunge_all()
    restored: list[str] = []
    lost: list[str] = []
    accepted = kept_aside = 0
    for i, e in enumerate(entries):
        run.check()
        run.progress = int(99 * i / len(entries))
        if e.purged and pid is None:
            continue
        path = str(e.row.path) if e.purged else e.path
        found = await asyncio.to_thread(run.files.identity, path)
        if found is not None:
            if found == e.registered:
                continue
            h = await asyncio.to_thread(run.files.hash, path)
            if h.sha256 == e.sha256:
                await _register(run, e, h.identity)
                accepted += 1
                continue
        await asyncio.to_thread(run.files.require_space, e.bytes)
        tmp = await asyncio.to_thread(run.files.temp_dir)
        try:
            await asyncio.to_thread(vault.fetch, e.sha256, tmp / "file", _pace(run))
            if found is not None:  # never delete a file a person may have put there
                await asyncio.to_thread(run.files.move, path, f"damaged/{run.job.id}/{path}")
                kept_aside += 1
            h = await asyncio.to_thread(run.files.adopt, tmp / "file", path)
        except StudioError as exc:
            if exc.status >= 500:
                raise
            lost.append(f"{e.name}: {exc.code}")
            continue
        finally:
            await asyncio.to_thread(shutil.rmtree, tmp, ignore_errors=True)
        await _register(run, e, h.identity)
        restored.append(e.name)
    if pid is not None and restored:  # or the next night would archive it again
        async with run.maker() as db, db.begin():
            await db.execute(
                update(StudioProject)
                .where(StudioProject.brand_id == run.job.brand_id, StudioProject.id == pid)
                .values(keep_media=True)
            )
    result = {
        "checked": len(entries), "restored": restored[:SHOWN], "restored_count": len(restored),
        "accepted": accepted, "moved_to_damaged": kept_aside, "lost": lost[:SHOWN],
        "lost_count": len(lost),
    }  # fmt: skip

    async def note(db: AsyncSession) -> None:
        record(run, "media_restored_from_backup", restored=len(restored), lost=len(lost))(db)

    if lost:
        return Outcome(result, note, "failed", "restore_incomplete",
                       f"{len(lost)} files have no usable copy.")  # fmt: skip
    return Outcome(result, note)


async def run_backup(run: JobRun) -> Outcome:
    vault = Vault(run.files, run.studio)
    await asyncio.to_thread(vault.require)
    action = {"copy": _copy, "test": _test, "restore": _restore}[str(run.job.payload["action"])]
    return await action(run, vault)


# --- the nightly task --------------------------------------------------------------------------


async def plan_night(
    maker: async_sessionmaker[AsyncSession], studio: StudioSettings
) -> dict[str, int]:
    """Called by the scheduler: a copy job per brand, and a restore test once a month."""
    count = {"copy": 0, "test": 0}
    if not studio.STUDIO_BACKUP_DIR:
        return count
    async with maker() as db:
        now = await db.scalar(select(func.now()))
        assert now is not None
        brands = list(await db.scalars(select(StudioBrand.id).where(StudioBrand.enabled)))
        tested = {b: await last_test(db, b) for b in brands}
        c = StudioMediaCopy
        copied = {
            b: bool(await db.scalar(select(select(c.sha256).where(c.error.is_(None),
                c.sha256.in_(select(contents(b, purged=True).subquery().c.sha256))).exists())))
            for b in brands
        }  # fmt: skip
    for brand in brands:
        due = ["copy"]
        at = tested[brand]
        if copied[brand] and (at is None or at < now - TEST_EVERY):
            due.append("test")
        for action in due:
            async with maker() as db, db.begin():
                with contextlib.suppress(StudioError):  # yesterday's is still running
                    _, new = await jobs.submit(
                        db, brand=brand, kind=KIND, payload={"action": action},
                        idempotency_key=f"{action}:{now.date()}", created_by=None, max_open=3,
                    )  # fmt: skip
                    count[action] += new
    return count
