"""HDD-backed store for large agent artifacts (Phase 5, Workstream E;
docs/platform/PHASE_5_ARTIFACT_STORE.md).

Bytes live under `Settings.artifact_store_root` (default DATA_ROOT/ai-storage/artifacts on the
HDD); metadata lives in ai.blob_objects. Existing artifact APIs (plugins.artifacts sandbox
bundles, ai.artifacts text) are untouched.

Fail closed. Every operation first runs `check_root`, which refuses with `StoreUnavailable`
when the store is disabled, the HDD marker (DATA_ROOT/DATA_ROOT_MARKER) is missing (the disk
is not mounted and DATA_ROOT is a bare mountpoint), the root is outside DATA_ROOT or on a
different filesystem than the marker, or free space is below ARTIFACT_STORE_MIN_FREE_GB for
a write. There is no fallback location.

Writes:
1. `reserve` takes `pg_advisory_xact_lock(hashtext('blob_quota'), hashtext(agent))`, checks
   the agent's quota and inserts a `writing` row with `reserved_bytes`, in its own committed
   transaction.
2. The bytes stream into `<root>/.tmp/<id>.part` (O_EXCL, mode 0640), hashed on the way and
   cut off above the reservation.
3. The temporary file is fsynced and renamed to `<root>/<agent>/<id[:2]>/<id>` in the same
   filesystem; the directory is fsynced.
4. The row becomes `stored` with its sha256 and size.

Any failure removes the temporary file and marks the row `deleted`. A row still `writing`
after ARTIFACT_STORE_STALE_WRITE_HOURS (a crash) keeps counting against the quota until
`sweep` releases it.

Paths come only from the row's UUID and the validated agent id, never from a user's name.
"""

from __future__ import annotations

import hashlib
import os
import re
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.models.ai import BlobObject

AGENT_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
QUOTA_LOCK = text("SELECT pg_advisory_xact_lock(hashtext('blob_quota'), hashtext(:a))")
CHUNK = 1024 * 1024
MB = 1024 * 1024
DIR_MODE = 0o750
FILE_MODE = 0o640


class StoreUnavailable(Exception):
    """The store refuses to work (fail closed). `code` is stable for the API."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class StoreRefused(Exception):
    """A request the store will not take: quota, size, bad agent id."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class RootStatus:
    available: bool
    code: str  # ok | disabled | marker_missing | outside_data_root | root_missing | ...
    message: str
    root: str
    free_bytes: int | None  # None when unknown (store unavailable)
    total_bytes: int | None


def _resolve(p: Path) -> Path:
    return Path(os.path.realpath(p))


def root_status(settings: Settings, *, writing: bool = False) -> RootStatus:
    """Where the store stands, without raising (monitoring)."""
    root = settings.artifact_store_root
    shown = str(root)

    def no(code: str, msg: str) -> RootStatus:
        return RootStatus(False, code, msg, shown, None, None)

    if not settings.ARTIFACT_STORE_ENABLED:
        return no("disabled", "ARTIFACT_STORE_ENABLED is false")
    marker = settings.data_marker_path
    if not marker.is_file():
        return no("marker_missing", f"{marker} is missing: the HDD is not mounted")
    data_root = _resolve(settings.DATA_ROOT)
    real = _resolve(root)
    if real == data_root or data_root not in real.parents:
        return no("outside_data_root", f"{root} is not inside DATA_ROOT ({data_root})")
    if not real.is_dir():
        return no("root_missing", f"{root} does not exist (create it on the HDD first)")
    if os.stat(real).st_dev != os.stat(marker).st_dev:
        return no("other_filesystem", f"{root} is not on the HDD filesystem of the marker")
    st = os.statvfs(real)
    free, total = st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize
    if writing and free < settings.ARTIFACT_STORE_MIN_FREE_GB * 1024**3:
        return RootStatus(
            False, "low_space",
            f"{free // MB} MB free, below ARTIFACT_STORE_MIN_FREE_GB", shown, free, total,
        )  # fmt: skip
    return RootStatus(True, "ok", "available", str(real), free, total)


def check_root(settings: Settings, *, writing: bool = False) -> Path:
    s = root_status(settings, writing=writing)
    if not s.available:
        raise StoreUnavailable(s.code, s.message)
    return Path(s.root)


def object_path(root: Path, row: BlobObject) -> Path:
    if not AGENT_RE.match(row.agent_id):
        raise StoreRefused("bad_agent", "invalid agent id")
    h = row.id.hex
    return root / row.agent_id / h[:2] / h


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _mkdirs(root: Path, *parts: str) -> Path:
    d = root
    for p in parts:
        d = d / p
        if not d.is_dir():
            try:
                d.mkdir(mode=DIR_MODE)
            except FileExistsError:
                pass
    return d


# --- quota and reservation --------------------------------------------------------------------


async def used_bytes(db: AsyncSession, agent_id: str) -> int:
    """What counts against the agent's quota: stored sizes plus reservations still writing."""
    n = await db.scalar(
        select(
            func.coalesce(
                func.sum(func.coalesce(BlobObject.size_bytes, BlobObject.reserved_bytes)), 0
            )
        ).where(BlobObject.agent_id == agent_id, BlobObject.state.in_(("writing", "stored")))
    )
    return int(n or 0)


async def reserve(
    maker: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    agent_id: str,
    owner_user_id: uuid.UUID | None,
    name: str,
    content_type: str,
    size: int,
    now: datetime,
) -> BlobObject:
    if not AGENT_RE.match(agent_id):
        raise StoreRefused("bad_agent", "agent id must match ^[a-z][a-z0-9_.-]{0,63}$")
    if size < 0 or size > settings.ARTIFACT_STORE_MAX_OBJECT_MB * MB:
        raise StoreRefused(
            "too_large", f"objects are limited to {settings.ARTIFACT_STORE_MAX_OBJECT_MB} MB"
        )
    quota = settings.ARTIFACT_STORE_QUOTA_MB_PER_AGENT * MB
    async with maker() as db, db.begin():
        await db.execute(QUOTA_LOCK, {"a": agent_id})
        if await used_bytes(db, agent_id) + size > quota:
            raise StoreRefused("quota_exceeded", f"agent {agent_id} would exceed its quota")
        row = BlobObject(
            id=uuid.uuid4(),
            agent_id=agent_id,
            owner_user_id=owner_user_id,
            name=(name or "object")[:200],
            content_type=(content_type or "application/octet-stream")[:100],
            state="writing",
            reserved_bytes=size,
            expires_at=now + timedelta(days=settings.ARTIFACT_STORE_RETENTION_DAYS),
        )
        db.add(row)
        await db.flush()
    return row


async def _mark_deleted(
    maker: async_sessionmaker[AsyncSession], oid: uuid.UUID, reason: str, now: datetime
) -> None:
    async with maker() as db, db.begin():
        await db.execute(
            update(BlobObject)
            .where(BlobObject.id == oid, BlobObject.state != "deleted")
            .values(state="deleted", deleted_at=now, delete_reason=reason[:40])
        )


# --- write / read / verify / delete -----------------------------------------------------------


async def put(
    maker: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    agent_id: str,
    owner_user_id: uuid.UUID | None,
    name: str,
    content_type: str,
    size: int,
    chunks: AsyncIterator[bytes],
    now: datetime,
) -> BlobObject:
    """Store one object of exactly `size` bytes; see the module docstring."""
    root = check_root(settings, writing=True)
    row = await reserve(
        maker, settings, agent_id=agent_id, owner_user_id=owner_user_id, name=name,
        content_type=content_type, size=size, now=now,
    )  # fmt: skip
    tmp_dir = _mkdirs(root, ".tmp")
    tmp = tmp_dir / f"{row.id.hex}.part"
    digest = hashlib.sha256()
    written = 0
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
        try:
            async for chunk in chunks:
                written += len(chunk)
                if written > size:
                    raise StoreRefused("size_mismatch", "more bytes than declared")
                digest.update(chunk)
                view = memoryview(chunk)
                while view:
                    view = view[os.write(fd, view) :]
            os.fsync(fd)
        finally:
            os.close(fd)
        if written != size:
            raise StoreRefused("size_mismatch", f"{written} bytes received, {size} declared")
        check_root(settings)  # the disk is still the one we started on
        final = object_path(root, row)
        _mkdirs(root, row.agent_id, row.id.hex[:2])
        os.replace(tmp, final)
        _fsync_dir(final.parent)
    except BaseException:
        tmp.unlink(missing_ok=True)
        await _mark_deleted(maker, row.id, "write_failed", now)
        raise
    async with maker() as db, db.begin():
        await db.execute(
            update(BlobObject)
            .where(BlobObject.id == row.id, BlobObject.state == "writing")
            .values(
                state="stored",
                size_bytes=written,
                sha256=digest.hexdigest(),
                stored_at=now,
                last_verified_at=now,
                verify_ok=True,
            )
        )
        stored = await db.get(BlobObject, row.id, populate_existing=True)
    assert stored is not None
    return stored


def open_path(settings: Settings, row: BlobObject) -> Path:
    """The file of a stored object, or StoreUnavailable / FileNotFoundError."""
    if row.state != "stored":
        raise FileNotFoundError(str(row.id))
    p = object_path(check_root(settings), row)
    if not p.is_file():
        raise FileNotFoundError(str(row.id))
    return p


def iter_file(path: Path, *, bytes_per_second: int | None = None) -> Iterator[bytes]:
    """Read in chunks; with `bytes_per_second`, sleep to stay under it (verify / backup must
    not compete with production writes on the HDD)."""
    started = time.monotonic()
    done = 0
    with open(path, "rb") as fh:
        while chunk := fh.read(CHUNK):
            done += len(chunk)
            yield chunk
            if bytes_per_second:
                ahead = done / bytes_per_second - (time.monotonic() - started)
                if ahead > 0:
                    time.sleep(ahead)


def file_sha256(path: Path, *, bytes_per_second: int | None = None) -> tuple[str, int]:
    h = hashlib.sha256()
    n = 0
    for chunk in iter_file(path, bytes_per_second=bytes_per_second):
        h.update(chunk)
        n += len(chunk)
    return h.hexdigest(), n


async def verify(
    maker: async_sessionmaker[AsyncSession],
    settings: Settings,
    row: BlobObject,
    *,
    now: datetime,
    bytes_per_second: int | None = None,
) -> bool:
    """Re-hash a stored object and record the result. A missing file is a failure."""
    try:
        path = open_path(settings, row)
        sha, size = file_sha256(path, bytes_per_second=bytes_per_second)
        ok = sha == row.sha256 and size == row.size_bytes
    except FileNotFoundError:
        ok = False
    async with maker() as db, db.begin():
        await db.execute(
            update(BlobObject)
            .where(BlobObject.id == row.id, BlobObject.state == "stored")
            .values(last_verified_at=now, verify_ok=ok)
        )
    return ok


async def delete(
    maker: async_sessionmaker[AsyncSession],
    settings: Settings,
    row: BlobObject,
    *,
    reason: str,
    now: datetime,
) -> None:
    """Remove the file, keep a tombstone. Refuses (fail closed) when the HDD is unavailable,
    so a row is never marked deleted while its file may still exist."""
    root = check_root(settings)
    if row.state == "stored":
        object_path(root, row).unlink(missing_ok=True)
    elif row.state == "writing":
        (root / ".tmp" / f"{row.id.hex}.part").unlink(missing_ok=True)
    await _mark_deleted(maker, row.id, reason, now)


# --- retention, orphans, usage ----------------------------------------------------------------


@dataclass
class SweepResult:
    expired: int = 0
    abandoned: int = 0
    dry_run: bool = False


async def sweep(
    maker: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    now: datetime,
    dry_run: bool = False,
    limit: int = 500,
) -> SweepResult:
    """Retention: delete stored objects past `expires_at`; release uploads abandoned in
    `writing` for longer than ARTIFACT_STORE_STALE_WRITE_HOURS."""
    check_root(settings)
    stale = now - timedelta(hours=settings.ARTIFACT_STORE_STALE_WRITE_HOURS)
    async with maker() as db:
        expired = list(
            await db.scalars(
                select(BlobObject)
                .where(BlobObject.state == "stored", BlobObject.expires_at <= now)
                .limit(limit)
            )
        )
        abandoned = list(
            await db.scalars(
                select(BlobObject)
                .where(BlobObject.state == "writing", BlobObject.created_at <= stale)
                .limit(limit)
            )
        )
    res = SweepResult(len(expired), len(abandoned), dry_run)
    if not dry_run:
        for r in expired:
            await delete(maker, settings, r, reason="retention", now=now)
        for r in abandoned:
            await delete(maker, settings, r, reason="abandoned_write", now=now)
    return res


async def orphans(maker: async_sessionmaker[AsyncSession], settings: Settings) -> list[str]:
    """Files under the root that no stored row accounts for (reported, never deleted here)."""
    root = check_root(settings)
    async with maker() as db:
        known = {
            f"{a}/{i.hex[:2]}/{i.hex}"
            for a, i in await db.execute(
                select(BlobObject.agent_id, BlobObject.id).where(BlobObject.state == "stored")
            )
        }
    out = []
    for dirpath, _dirs, files in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root)
        if rel_dir.parts and rel_dir.parts[0] == ".tmp":
            continue
        for f in files:
            rel = str(rel_dir / f)
            if rel not in known:
                out.append(rel)
    return sorted(out)


@dataclass(frozen=True)
class AgentUsage:
    agent_id: str
    stored_objects: int
    stored_bytes: int
    writing_objects: int
    reserved_bytes: int
    quota_bytes: int
    verify_failed: int


async def usage(
    db: AsyncSession, settings: Settings, *, owner_user_id: uuid.UUID | None
) -> list[AgentUsage]:
    conds: list[Any] = [BlobObject.state.in_(("writing", "stored"))]
    if owner_user_id is not None:
        conds.append(BlobObject.owner_user_id == owner_user_id)
    stored = BlobObject.state == "stored"
    writing = BlobObject.state == "writing"
    rows = await db.execute(
        select(
            BlobObject.agent_id,
            func.count().filter(stored),
            func.coalesce(func.sum(BlobObject.size_bytes).filter(stored), 0),
            func.count().filter(writing),
            func.coalesce(func.sum(BlobObject.reserved_bytes).filter(writing), 0),
            func.count().filter(stored, BlobObject.verify_ok.is_(False)),
        )
        .where(*conds)
        .group_by(BlobObject.agent_id)
        .order_by(BlobObject.agent_id)
    )
    quota = settings.ARTIFACT_STORE_QUOTA_MB_PER_AGENT * MB
    return [
        AgentUsage(a, int(n), int(b), int(w), int(r), quota, int(bad))
        for a, n, b, w, r, bad in rows
    ]
