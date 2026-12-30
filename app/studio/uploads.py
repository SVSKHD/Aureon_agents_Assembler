"""New files for an existing project: resumable uploads, or a file already in its folder.

An upload is sent in pieces, which every proxy in front of the API lets through, to a private file
on the HDD. The `asset` job then hashes and probes the whole file and registers it. Redis holds
only the open upload (24 hours). Two ways to send:

- one piece after another: the file's size on disk is the offset to go on from;
- `pieces`: the file has its full size from the start and its pieces arrive in any order, several
  at once. A piece counts only after all of it was written, and Redis keeps which ones did.

Completing an upload again answers with the same job, so a lost answer costs nothing. An upload in
`pieces` is completed only with the checksum of the whole file: its size says nothing about what
arrived.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import os
import stat
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path, PurePosixPath
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.studio import StudioAsset
from app.services import audit
from app.services.audit import ClientInfo
from app.studio import jobs, overview, projects
from app.studio.documents import hash_obj
from app.studio.errors import StudioError
from app.studio.files import MEDIA_TYPES, Hashed, StudioFiles, media_type_for
from app.studio.media import PROBED
from app.studio.run import JobRun, Outcome, RetryLater

WRITE_BYTES = 512 * 1024
TTL_S = 24 * 3600
# A sender that says nothing for this long has gone; its piece is sent again.
SILENCE_S = 60
ADOPT_AGAIN_S = 40  # so that the second and last attempts come after a silent sender was dropped
# What one person may have open in `pieces`: each reserves its full size on the disk.
MAX_OPEN = 60
MAX_OPEN_BYTES = 20 * 1024**3
# What a person may add. Originals, exports and proxies come from imports and renders only.
ROLE_TYPES = {
    "cover": ("image/",), "image": ("image/",), "scene": ("video/", "image/"),
    "narration": ("audio/",), "music": ("audio/",), "sound_effect": ("audio/",),
    "model": ("model/",),
    "caption": ("text/", "application/json"), "source": ("",), "other": ("",),
}  # fmt: skip


def check_file(name: str, role: str) -> str:
    """The media type of an acceptable file name for this role."""
    if PurePosixPath(name).suffix.lower() not in MEDIA_TYPES:
        raise StudioError(422, "unsupported_file", "This file type is not accepted.")
    kind = media_type_for(name)
    if role not in ROLE_TYPES or not kind.startswith(ROLE_TYPES[role]):
        raise StudioError(422, "unsupported_file", f"A {kind} file cannot be a {role}.")
    return kind


def _key(upload_id: str, whole: bool = False) -> str:
    # Apart, so that an earlier version, which takes the file's size for what arrived, does not
    # know an upload in pieces and has it started again.
    return f"aureon:studio:{'pieces' if whole else 'upload'}:{upload_id}"


def _open_key(owner: dict[str, str]) -> str:
    return f"aureon:studio:uploads:{owner['user']}"


def _file(files: StudioFiles, upload_id: str) -> Path:
    files.require_mount()
    return files.root / "temp" / f"upload-{upload_id}"


def _pieces_key(upload_id: str) -> str:
    return f"{_key(upload_id, True)}:there"


def _start(files: StudioFiles, upload_id: str, size: int, *, whole: bool = False) -> None:
    files.require_space(size)
    (files.root / "temp").mkdir(mode=0o750, exist_ok=True)
    fd = os.open(
        _file(files, upload_id), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
    )
    try:
        if whole:  # reserves the space and keeps pieces written side by side in one place
            os.posix_fallocate(fd, 0, size)
    except OSError as exc:
        _file(files, upload_id).unlink(missing_ok=True)
        raise StudioError(507, "storage_low", "The media disk has no room for the file.") from exc
    finally:
        os.close(fd)


async def begin(
    redis: Redis, files: StudioFiles, owner: dict[str, str], body: dict[str, Any]
) -> str:
    """`owner`: brand, project and person. Returns the upload's id."""
    if body["bytes"] > files.upload_max:
        raise StudioError(413, "upload_too_large", "The file exceeds the upload limit.")
    check_file(body["filename"], body["role"])
    upload_id = uuid.uuid4().hex
    whole = bool(body.get("pieces"))
    if whole:  # stays the same when the setting changes while the upload is open
        body = {**body, "piece_bytes": files.piece_bytes}
        await _reserve(redis, owner, upload_id, int(body["bytes"]))
    try:
        await asyncio.to_thread(_start, files, upload_id, body["bytes"], whole=whole)
        await redis.set(_key(upload_id, whole), json.dumps({**owner, **body}), ex=TTL_S)
    except BaseException:
        if whole:
            await redis.zrem(_open_key(owner), f"{upload_id}:{body['bytes']}")
        raise
    return upload_id


async def _reserve(redis: Redis, owner: dict[str, str], upload_id: str, size: int) -> None:
    """Count this upload among the person's open ones, or refuse it."""
    key, mine = _open_key(owner), f"{upload_id}:{size}"
    async with redis.pipeline(transaction=True) as pipe:
        pipe.zremrangebyscore(key, 0, time.time() - TTL_S)
        pipe.zadd(key, {mine: time.time()})
        pipe.expire(key, TTL_S)
        pipe.zrange(key, 0, -1)
        *_, members = await pipe.execute()
    names = [m.decode() if isinstance(m, bytes) else str(m) for m in members]
    if len(names) > MAX_OPEN or sum(int(n.split(":")[1]) for n in names) > MAX_OPEN_BYTES:
        await redis.zrem(key, mine)
        raise StudioError(
            429, "too_many_uploads", "Too many uploads are open. Finish or stop some first."
        )


async def find(redis: Redis, upload_id: str, owner: dict[str, str]) -> dict[str, Any]:
    raw = await redis.get(_key(upload_id, True)) or await redis.get(_key(upload_id))
    rec: dict[str, Any] = json.loads(raw) if raw else {}
    if not rec or any(rec.get(k) != v for k, v in owner.items()):
        raise StudioError(404, "upload_not_found", "This upload does not exist or has expired.")
    return rec


async def state(
    redis: Redis, files: StudioFiles, upload_id: str, rec: dict[str, Any]
) -> dict[str, Any]:
    """What arrived and what is still to send."""
    total = int(rec["bytes"])
    at = await asyncio.to_thread(offset, files, upload_id) if not rec.get("job") else total
    out = {"id": upload_id, "bytes": total, "max_piece_bytes": files.piece_bytes}
    if not rec.get("pieces"):
        return {**out, "offset": at, "received": at}
    size = int(rec["piece_bytes"])
    count = -(-total // size)
    there = {int(i) for i in await redis.smembers(_pieces_key(upload_id))}
    if rec.get("job"):
        there = set(range(count))
    missing = [i for i in range(count) if i not in there]
    return {
        **out,
        "max_piece_bytes": size,
        "pieces": True,
        "parallel": files.upload_parallel,
        "offset": missing[0] * size if missing else total,
        "received": sum(min(size, total - i * size) for i in there),
        "missing": [i * size for i in missing],
    }


async def put_piece(
    redis: Redis,
    files: StudioFiles,
    upload_id: str,
    owner: dict[str, str],
    rec: dict[str, Any],
    at: int,
    body: AsyncIterator[bytes],
) -> None:
    """Write one piece of a `pieces` upload to its own place, as it arrives."""
    size, total = int(rec["piece_bytes"]), int(rec["bytes"])
    want = min(size, total - at)
    if at % size or want <= 0:
        raise StudioError(422, "invalid_piece", f"A piece starts at a multiple of {size}.")
    try:
        fd = os.open(_file(files, upload_id), os.O_WRONLY | os.O_NOFOLLOW)
    except OSError:
        raise StudioError(404, "upload_not_found", "This upload's file is gone.") from None
    got, buffer = 0, bytearray()
    writing: asyncio.Task[None] | None = None

    def write(data: bytes, where: int) -> None:
        view = memoryview(data)
        while view:
            n = os.pwrite(fd, view, where)
            where, view = where + n, view[n:]

    try:
        try:  # held while writing: the check of the finished file waits for the last writer
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise StudioError(409, "upload_complete", "This upload is complete.") from None
        if (await find(redis, upload_id, owner)).get("job"):
            raise StudioError(409, "upload_complete", "This upload is complete.")
        async for chunk in _heard(body):
            buffer += chunk
            if got + len(buffer) > want:
                raise StudioError(413, "invalid_piece", f"This piece has {want} bytes.")
            if len(buffer) >= WRITE_BYTES:
                data, buffer = bytes(buffer), bytearray()
                writing = asyncio.create_task(asyncio.to_thread(write, data, at + got))
                await asyncio.shield(writing)
                got += len(data)
        if buffer:
            writing = asyncio.create_task(asyncio.to_thread(write, bytes(buffer), at + got))
            await asyncio.shield(writing)
            got += len(buffer)
        if got != want:
            raise StudioError(422, "invalid_piece", f"This piece has {want} bytes, not {got}.")
        async with redis.pipeline(transaction=True) as pipe:
            pipe.sadd(_pieces_key(upload_id), at // size)
            pipe.expire(_pieces_key(upload_id), TTL_S)
            await pipe.execute()
    except OSError as exc:
        raise StudioError(507, "storage_low", "The piece could not be written.") from exc
    finally:
        # A cancelled request does not stop its thread: the number of a closed file could belong
        # to another one by the time the thread writes.
        if writing is not None and not writing.done():
            writing.add_done_callback(lambda _: os.close(fd))
        else:
            os.close(fd)


def offset(files: StudioFiles, upload_id: str) -> int:
    try:
        return _file(files, upload_id).lstat().st_size
    except FileNotFoundError:
        raise StudioError(404, "upload_not_found", "This upload's file is gone.") from None


def append(files: StudioFiles, upload_id: str, at: int, data: bytes, total: int) -> int:
    """Add one piece at the current end. Returns the new offset."""
    if not data or len(data) > files.piece_bytes or at + len(data) > total:
        raise StudioError(413, "invalid_piece", "The piece is empty, too large or past the end.")
    files.require_space(len(data))
    try:
        fd = os.open(_file(files, upload_id), os.O_WRONLY | os.O_NOFOLLOW)
    except OSError:
        raise StudioError(404, "upload_not_found", "This upload's file is gone.") from None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise StudioError(409, "upload_busy", "Another piece is being written.") from None
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size != at:
            raise StudioError(409, "upload_offset", f"Continue at byte {st.st_size}.")
        view = memoryview(data)
        while view:
            n = os.pwrite(fd, view, at)
            at, view = at + n, view[n:]
        return at
    except OSError as exc:
        with contextlib.suppress(OSError):  # never leave half a piece
            os.ftruncate(fd, st.st_size)
        raise StudioError(507, "storage_low", "The piece could not be written.") from exc
    finally:
        os.close(fd)


async def _heard(body: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """The body, until its sender falls silent: a dead connection must not keep the file busy."""
    parts = aiter(body)
    while True:
        try:
            yield await asyncio.wait_for(anext(parts), SILENCE_S)
        except StopAsyncIteration:
            return
        except TimeoutError:
            raise StudioError(408, "upload_silent", "The piece stopped arriving.") from None


async def completed(redis: Redis, upload_id: str, rec: dict[str, Any], job: str) -> None:
    """Keep the record, so that asking again finds the job; no further piece is taken."""
    whole = bool(rec.get("pieces"))
    await redis.set(_key(upload_id, whole), json.dumps({**rec, "job": job}), ex=TTL_S)
    await _forget(redis, upload_id, rec)


async def close(redis: Redis, upload_id: str, rec: dict[str, Any]) -> None:
    await redis.delete(_key(upload_id, bool(rec.get("pieces"))))
    await _forget(redis, upload_id, rec)


async def _forget(redis: Redis, upload_id: str, rec: dict[str, Any]) -> None:
    await redis.delete(_pieces_key(upload_id))
    await redis.zrem(_open_key(rec), f"{upload_id}:{rec['bytes']}")


def waiting(files: StudioFiles, upload_id: str) -> bool:
    """The sent file is still there, so its check can run again."""
    return _file(files, upload_id).exists()


def _adopt(files: StudioFiles, temp: Path, path: str) -> Hashed:
    """Take over a finished upload once the last request that still writes to it has ended."""
    fd = os.open(temp, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        for _ in range(10):
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(0.2)
        else:  # come back later: other people's new files wait behind this one
            raise RetryLater("upload_busy", "The upload is still being written.", ADOPT_AGAIN_S)
        return files.adopt(temp, path)
    finally:
        os.close(fd)


def discard(files: StudioFiles, upload_id: str) -> None:
    _file(files, upload_id).unlink(missing_ok=True)


def wants_proxy(facts: dict[str, Any]) -> bool:
    """Would a browser start, play or seek this video badly over the internet?"""
    if facts.get("kind") != "video":
        return False
    return (
        min(facts["width"], facts["height"]) > 720
        or facts.get("codec") != "h264"
        or facts.get("pixelFormat") not in ("yuv420p", "yuvj420p")
        or not facts.get("constantRate")
        or not facts.get("faststart")
    )


async def _same(
    run: JobRun, brand: str, project: str, sha256: str, p: dict[str, Any], kind: str
) -> str | None:
    """Another asset of the project that already is this file, for the same use and with the same
    source notes."""
    async with run.maker() as db:
        for a in await db.scalars(
            select(StudioAsset)
            .where(
                StudioAsset.brand_id == brand, StudioAsset.project_id == project,
                StudioAsset.id != p["asset_id"],
                StudioAsset.sha256 == sha256, StudioAsset.role == p["role"],
                StudioAsset.media_type == kind, StudioAsset.license == p["license"],
                StudioAsset.attribution == p["attribution"],
            )
            .order_by(StudioAsset.id)
        ):  # fmt: skip
            if await asyncio.to_thread(run.files.present, a):
                return str(a.id)
    return None


async def run_asset(run: JobRun) -> Outcome:
    """Hash, probe and register one uploaded or already present file."""
    p, brand, pid = run.job.payload, run.job.brand_id, str(run.job.project_id)
    async with run.maker() as db:
        project = await projects.get_project(db, brand, pid, active=True)
        folder = project.folder
        asset_id = str(p["asset_id"])
        uploaded = p.get("upload") is not None
        # The id belongs to this one upload: an earlier run of the job registered its file. From
        # here on nothing may touch that file.
        if uploaded and await db.get(StudioAsset, (brand, pid, asset_id)) is not None:
            return Outcome({"asset_id": asset_id})
    kind = check_file(p["filename"], p["role"])
    if uploaded:
        path = f"generated/{brand}/{pid}/{asset_id}{PurePosixPath(p['filename']).suffix.lower()}"
        temp = _file(run.files, p["upload"])
        # A retry after a crash may find the file moved already.
        if await asyncio.to_thread(temp.exists):
            found: Hashed = await asyncio.to_thread(_adopt, run.files, temp, path)
        elif not await asyncio.to_thread((run.files.root / path).exists) and (
            p.get("sha256") and (same := await _same(run, brand, pid, p["sha256"], p, kind))
        ):  # an earlier run found the same file and removed this copy, and its answer was lost
            return Outcome({"asset_id": same, "reused": True})
        else:
            found = await asyncio.to_thread(run.files.hash, path)
    else:
        if folder is None:
            raise StudioError(409, "no_folder", "This project has no folder on the disk.")
        path = f"projects/{brand}/{folder}/{p['filename']}"
        found = await asyncio.to_thread(run.files.hash, path)
    try:
        if p.get("sha256") and p["sha256"] != found.sha256:
            raise StudioError(422, "checksum_mismatch", "The file does not match its checksum.")
        if found.identity.size == 0:
            raise StudioError(422, "empty_asset", "The file is empty.")
        facts: dict[str, Any] = {}
        if kind.startswith(PROBED):
            facts = await run.tools.probe(run.files.path(path), kind)
    except StudioError as exc:
        if uploaded and exc.status < 500:
            (run.files.root / path).unlink(missing_ok=True)
        raise

    if uploaded and (same := await _same(run, brand, pid, found.sha256, p, kind)):
        await asyncio.to_thread(run.files.remove, path)
        return Outcome({"asset_id": same, "reused": True})

    async def apply(db: AsyncSession) -> dict[str, Any]:
        await projects.get_project(db, brand, pid, lock=True, active=True)
        if await db.get(StudioAsset, (brand, pid, asset_id)) is not None:
            raise StudioError(409, "duplicate_asset", f"Asset {asset_id} already exists.")
        db.add(
            StudioAsset(
                brand_id=brand, project_id=pid, id=asset_id, path=path, role=p["role"],
                origin="upload" if uploaded else "import", media_type=kind, sha256=found.sha256,
                bytes=found.identity.size, mtime_ns=found.identity.mtime_ns,
                inode=found.identity.inode, license=p["license"], attribution=p["attribution"],
                meta={"media": facts} if facts else {}, created_by=run.job.created_by,
            )
        )  # fmt: skip
        audit.record(
            db, "studio.asset_added", ClientInfo(), actor_user_id=run.job.created_by,
            details={"brand": brand, "project": pid, "asset": asset_id, "sha256": found.sha256,
                     "job": str(run.job.id)},
        )  # fmt: skip
        if run.studio.STUDIO_AUTO_PROXY and wants_proxy(facts):
            await db.flush()
            copy = {"asset_id": asset_id}  # the key a person's request for it has too
            await jobs.submit(
                db, brand=brand, project_id=pid, kind="proxy", payload=copy,
                idempotency_key=hash_obj([pid, copy]), created_by=run.job.created_by,
            )  # fmt: skip
        if overview.wanted(facts):  # the timeline's small pictures and loudness, after the copy
            await db.flush()
            look = {"asset_id": asset_id}
            await jobs.submit(
                db, brand=brand, project_id=pid, kind="overview", payload=look,
                idempotency_key=hash_obj([pid, look]), created_by=run.job.created_by,
                priority=overview.PRIORITY, max_attempts=overview.ATTEMPTS,
            )  # fmt: skip
        return {"asset_id": asset_id}

    return Outcome({}, apply)
