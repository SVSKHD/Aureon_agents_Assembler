"""New files for an existing project: resumable uploads, or a file already in its folder.

An upload is sent in pieces of at most 1 MiB, which every proxy in front of the API lets through,
to a private file on the HDD. The `asset` job then hashes and probes the whole file and registers
it. Redis holds only the open upload (24 hours); its size on disk is the offset to go on from.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import os
import stat
import uuid
from pathlib import Path, PurePosixPath
from typing import Any

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.studio import StudioAsset
from app.services import audit
from app.services.audit import ClientInfo
from app.studio import projects
from app.studio.errors import StudioError
from app.studio.files import MEDIA_TYPES, Hashed, StudioFiles, media_type_for
from app.studio.media import PROBED
from app.studio.run import JobRun, Outcome

PIECE_BYTES = 1024 * 1024
TTL_S = 24 * 3600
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


def _key(upload_id: str) -> str:
    return f"aureon:studio:upload:{upload_id}"


def _file(files: StudioFiles, upload_id: str) -> Path:
    files.require_mount()
    return files.root / "temp" / f"upload-{upload_id}"


def _start(files: StudioFiles, upload_id: str, size: int) -> None:
    files.require_space(size)
    (files.root / "temp").mkdir(mode=0o750, exist_ok=True)
    fd = os.open(
        _file(files, upload_id), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
    )
    os.close(fd)


async def begin(
    redis: Redis, files: StudioFiles, owner: dict[str, str], body: dict[str, Any]
) -> str:
    """`owner`: brand, project and person. Returns the upload's id."""
    if body["bytes"] > files.upload_max:
        raise StudioError(413, "upload_too_large", "The file exceeds the upload limit.")
    check_file(body["filename"], body["role"])
    upload_id = uuid.uuid4().hex
    await asyncio.to_thread(_start, files, upload_id, body["bytes"])
    await redis.set(_key(upload_id), json.dumps({**owner, **body}), ex=TTL_S)
    return upload_id


async def find(redis: Redis, upload_id: str, owner: dict[str, str]) -> dict[str, Any]:
    raw = await redis.get(_key(upload_id))
    rec: dict[str, Any] = json.loads(raw) if raw else {}
    if not rec or any(rec.get(k) != v for k, v in owner.items()):
        raise StudioError(404, "upload_not_found", "This upload does not exist or has expired.")
    return rec


def offset(files: StudioFiles, upload_id: str) -> int:
    try:
        return _file(files, upload_id).lstat().st_size
    except FileNotFoundError:
        raise StudioError(404, "upload_not_found", "This upload's file is gone.") from None


def append(files: StudioFiles, upload_id: str, at: int, data: bytes, total: int) -> int:
    """Add one piece at the current end. Returns the new offset."""
    if not data or len(data) > PIECE_BYTES or at + len(data) > total:
        raise StudioError(413, "invalid_piece", "A piece has 1 byte to 1 MiB, within the file.")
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


async def close(redis: Redis, upload_id: str) -> None:
    await redis.delete(_key(upload_id))


def discard(files: StudioFiles, upload_id: str) -> None:
    _file(files, upload_id).unlink(missing_ok=True)


async def run_asset(run: JobRun) -> Outcome:
    """Hash, probe and register one uploaded or already present file."""
    p, brand, pid = run.job.payload, run.job.brand_id, str(run.job.project_id)
    async with run.maker() as db:
        project = await projects.get_project(db, brand, pid, active=True)
        folder = project.folder
    asset_id = str(p["asset_id"])
    kind = check_file(p["filename"], p["role"])
    uploaded = p.get("upload") is not None
    if uploaded:
        path = f"generated/{brand}/{pid}/{asset_id}{PurePosixPath(p['filename']).suffix.lower()}"
        temp = _file(run.files, p["upload"])
        # A retry after a crash may find the file moved already.
        if await asyncio.to_thread(temp.exists):
            found: Hashed = await asyncio.to_thread(run.files.adopt, temp, path)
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
        return {"asset_id": asset_id}

    return Outcome({}, apply)
