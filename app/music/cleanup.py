"""Disk guards and temporary-file cleanup for Aureon Music (docs/46-music.md).

Safety rules:
- Cleanup deletes ONLY inside `storage.temporary_dirs()` (staging and renders). Every delete
  goes through `remove_temporary`, which resolves the parent directory (symlinks included),
  refuses the areas themselves, anything outside them, and anything inside the permanent
  library or previews (even if a temporary dir were mis-pointed there). A symlink is removed
  as a link; its target is never followed.
- Directory sizes are walked with `os.scandir` without following symlinks.
- Render outputs expire at `expires_at` (or finished_at + MUSIC_RENDER_TTL_HOURS): the file
  goes, the row stays as "expired" until MUSIC_JOB_RETENTION_DAYS. Queued/running jobs and
  their directories are never touched.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import stat
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import and_, delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.models.music import ACTIVE_JOB_STATUSES, MusicRenderJob
from app.music import storage
from app.music.contracts import MusicError

log = logging.getLogger(__name__)

GIB = 1024**3
STAGING_MAX_AGE_S = 3600.0
# A render dir with no job row is left alone this long (the API may still be committing it).
ORPHAN_GRACE_S = 3600.0
FINISHED_STATUSES = ("succeeded", "failed", "cancelled")
DELETABLE_STATUSES = (*FINISHED_STATUSES, "expired")
_BATCH = 500


# --- sizes and guards ----------------------------------------------------------------------


def dir_size(path: Path) -> int:
    """Total bytes of regular files under `path`; symlinks are neither followed nor counted."""
    total = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _min_free(settings: Settings) -> int:
    return int(settings.MUSIC_MIN_FREE_GB * GIB)


def _render_cap(settings: Settings) -> int:
    return int(settings.MUSIC_RENDER_STORAGE_MAX_GB * GIB)


def _usage(settings: Settings) -> tuple[int, int, int]:
    try:
        u = shutil.disk_usage(settings.DATA_ROOT)
    except OSError:
        return 0, 0, 0
    return u.total, u.used, u.free


def disk_report(settings: Settings) -> dict[str, Any]:
    total, used, free = _usage(settings)
    renders = dir_size(storage.renders_dir(settings))
    report: dict[str, Any] = {
        "total_bytes": total,
        "free_bytes": free,
        "used_bytes": used,
        "library_bytes": dir_size(storage.library_dir(settings)),
        "previews_bytes": dir_size(storage.previews_dir(settings)),
        "renders_bytes": renders,
        "staging_bytes": dir_size(storage.staging_dir(settings)),
        "inbox_bytes": dir_size(storage.inbox_dir(settings)),
        "min_free_bytes": _min_free(settings),
        "render_cap_bytes": _render_cap(settings),
    }
    report["ok"] = total > 0 and free >= _min_free(settings) and renders < _render_cap(settings)
    return report


def write_refusal(settings: Settings, *, for_render: bool) -> str | None:
    """Why a new upload (or render) must be refused for lack of space, or None."""
    total, _used, free = _usage(settings)
    if total == 0:
        return "the music data disk is not available"
    if free < _min_free(settings):
        return (
            f"free space on the data disk is below {settings.MUSIC_MIN_FREE_GB:g} GB "
            "(MUSIC_MIN_FREE_GB)"
        )
    if for_render and dir_size(storage.renders_dir(settings)) >= _render_cap(settings):
        return (
            f"render storage is above {settings.MUSIC_RENDER_STORAGE_MAX_GB:g} GB "
            "(MUSIC_RENDER_STORAGE_MAX_GB); wait for outputs to expire"
        )
    return None


def ensure_temporary(settings: Settings, path: Path) -> Path:
    """`path` with its parent resolved, if strictly inside staging or renders and outside the
    permanent library/previews. MusicError("unsafe_path") otherwise."""
    name = path.name
    if name in ("", ".", ".."):
        raise MusicError("unsafe_path", "refusing to delete an unnamed path", 500)
    candidate = path.absolute().parent.resolve() / name
    permanent = (
        storage.library_dir(settings).resolve(),
        storage.previews_dir(settings).resolve(),
        storage.inbox_dir(settings).resolve(),
    )
    if any(candidate == p or candidate.is_relative_to(p) for p in permanent):
        raise MusicError("unsafe_path", "refusing to delete inside the permanent library", 500)
    for area in storage.temporary_dirs(settings):
        root = area.resolve()
        if any(root == p or root.is_relative_to(p) or p.is_relative_to(root) for p in permanent):
            continue  # a temporary dir pointing at (or containing) permanent storage: never
        if candidate != root and candidate.is_relative_to(root):
            return candidate
    raise MusicError("unsafe_path", "refusing to delete outside the temporary music areas", 500)


def remove_temporary(settings: Settings, path: Path) -> bool:
    """Delete a file, symlink or directory tree inside the temporary areas. True if removed;
    False if it was already gone or the guard refused (logged)."""
    try:
        target = ensure_temporary(settings, path)
    except MusicError:
        log.error("music cleanup refused to delete a non-temporary path: %s", path)
        return False
    try:
        st = target.lstat()
    except FileNotFoundError:
        return False
    try:
        if stat.S_ISDIR(st.st_mode):
            shutil.rmtree(target)  # never follows symlinks inside the tree
        else:
            target.unlink()
    except FileNotFoundError:
        return False
    except OSError:
        log.warning("music cleanup could not delete %s", target, exc_info=True)
        return False
    return True


# --- filesystem passes ---------------------------------------------------------------------


def clean_staging(settings: Settings, now_ts: float | None = None) -> int:
    """Remove staging entries not modified for STAGING_MAX_AGE_S."""
    now_ts = time.time() if now_ts is None else now_ts
    removed = 0
    try:
        entries = list(os.scandir(storage.staging_dir(settings)))
    except OSError:
        return 0
    for entry in entries:
        try:
            age = now_ts - entry.stat(follow_symlinks=False).st_mtime
        except OSError:
            continue
        if age > STAGING_MAX_AGE_S and remove_temporary(settings, Path(entry.path)):
            removed += 1
    return removed


def _render_entries(settings: Settings) -> list[tuple[Path, uuid.UUID | None, float]]:
    out: list[tuple[Path, uuid.UUID | None, float]] = []
    try:
        entries = list(os.scandir(storage.renders_dir(settings)))
    except OSError:
        return out
    for entry in entries:
        try:
            mtime = entry.stat(follow_symlinks=False).st_mtime
        except OSError:
            continue
        job_id: uuid.UUID | None = None
        with contextlib.suppress(ValueError):
            job_id = uuid.UUID(entry.name)
        if job_id is not None and str(job_id) != entry.name:
            job_id = None  # only canonical names are job dirs
        out.append((Path(entry.path), job_id, mtime))
    return out


def _expiry(job: MusicRenderJob, ttl: timedelta) -> datetime | None:
    if job.expires_at is not None:
        return job.expires_at
    finished = job.finished_at or job.updated_at
    return finished + ttl if finished is not None else None


# --- the pass ------------------------------------------------------------------------------


async def cleanup_once(
    settings: Settings,
    maker: async_sessionmaker[AsyncSession],
    now: datetime | None = None,
) -> dict[str, int]:
    """One cleanup pass. Never touches library/previews/inbox."""
    now = now or datetime.now(UTC)
    ttl = timedelta(hours=settings.MUSIC_RENDER_TTL_HOURS)
    counts = {
        "expired": 0,
        "files_removed": 0,
        "staging_removed": 0,
        "render_dirs_removed": 0,
        "jobs_deleted": 0,
    }

    # 1. Finished outputs past their expiry: files go, rows become "expired".
    async with maker() as db, db.begin():
        rows = (
            await db.scalars(
                select(MusicRenderJob)
                .where(
                    MusicRenderJob.status.in_(FINISHED_STATUSES),
                    or_(
                        MusicRenderJob.expires_at < now,
                        and_(
                            MusicRenderJob.expires_at.is_(None),
                            MusicRenderJob.finished_at < now - ttl,
                        ),
                    ),
                )
                .limit(_BATCH)
                .with_for_update(skip_locked=True)
            )
        ).all()
        for job in rows:
            if await asyncio.to_thread(
                remove_temporary, settings, storage.render_job_dir(settings, job.id)
            ):
                counts["files_removed"] += 1
            job.status = "expired"
            job.output_path = None
            job.updated_at = now
            counts["expired"] += 1

    # 2. Abandoned uploads.
    counts["staging_removed"] = await asyncio.to_thread(clean_staging, settings, now.timestamp())

    # 3. Render dirs with no live job.
    entries = await asyncio.to_thread(_render_entries, settings)
    ids = [job_id for _, job_id, _ in entries if job_id is not None]
    jobs: dict[uuid.UUID, MusicRenderJob] = {}
    async with maker() as db:
        for start in range(0, len(ids), _BATCH):
            chunk = ids[start : start + _BATCH]
            for job in (
                await db.scalars(select(MusicRenderJob).where(MusicRenderJob.id.in_(chunk)))
            ).all():
                jobs[job.id] = job
    now_ts = now.timestamp()
    for path, job_id, mtime in entries:
        old = now_ts - mtime > ORPHAN_GRACE_S
        found = jobs.get(job_id) if job_id is not None else None
        if found is None:
            remove = old  # no job row (or not a job dir at all)
        elif found.status in ACTIVE_JOB_STATUSES:
            remove = False
        elif found.status == "expired":
            remove = True
        else:
            expiry = _expiry(found, ttl)
            remove = expiry is not None and expiry < now
        if remove and await asyncio.to_thread(remove_temporary, settings, path):
            counts["render_dirs_removed"] += 1

    # 4. Old finished job rows (their dirs first, so nothing is orphaned).
    cutoff = now - timedelta(days=settings.MUSIC_JOB_RETENTION_DAYS)
    async with maker() as db, db.begin():
        old_ids = (
            await db.scalars(
                select(MusicRenderJob.id)
                .where(
                    MusicRenderJob.status.in_(DELETABLE_STATUSES),
                    or_(
                        MusicRenderJob.finished_at < cutoff,
                        and_(
                            MusicRenderJob.finished_at.is_(None),
                            MusicRenderJob.updated_at < cutoff,
                        ),
                    ),
                )
                .limit(_BATCH)
                .with_for_update(skip_locked=True)
            )
        ).all()
        for job_id in old_ids:
            await asyncio.to_thread(
                remove_temporary, settings, storage.render_job_dir(settings, job_id)
            )
        if old_ids:
            await db.execute(delete(MusicRenderJob).where(MusicRenderJob.id.in_(old_ids)))
        counts["jobs_deleted"] = len(old_ids)
    return counts
