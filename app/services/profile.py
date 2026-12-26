"""Profile service (docs/53-profile.md): draft/publish documents and their images.

Reads for the public go through `public_view()` only. Owner writes are version-checked: a save
or publish naming another version than the stored one is refused with 409 (`stale`) and the
caller reloads, so nothing is overwritten silently.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.finance import portfolio_profiles
from app.models.profile import Profile, ProfileImage
from app.profile.document import Document, from_legacy, images_in, public_view

LEGACY_ID = "hithesh"  # the id the dev01 app used for its portfolio row
LEGACY_DEFAULT = Path(__file__).resolve().parent.parent / "profile" / "legacy_default.json"
IMAGE_DIR = "profile-images"
IMAGE_MAX_BYTES = 5 * 1024 * 1024
IMAGES_PER_PROFILE = 300
CHUNK = 64 * 1024


class ProfileError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class Readable(Protocol):
    async def read(self, size: int = -1) -> bytes: ...


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass
class Owned:
    handle: str
    is_primary: bool
    draft: dict[str, Any]
    published: dict[str, Any] | None
    version: int
    source: str
    updated_at: datetime
    published_at: datetime | None

    @property
    def has_unpublished(self) -> bool:
        return self.published != self.draft


def _owned(row: Profile) -> Owned:
    return Owned(
        row.handle,
        row.is_primary,
        row.draft,
        row.published,
        row.version,
        row.source,
        row.updated_at,
        row.published_at,
    )


# --- first read: bring the old portfolio over ------------------------------------------------


async def ensure_primary(db: AsyncSession) -> None:
    """With no profile yet, convert the old portfolio (finance row, else the copy the dev01 app
    bundled) into the primary profile. It was public there, so it is published as it was."""
    if (await db.execute(select(func.count()).select_from(Profile))).scalar():
        return
    t = portfolio_profiles
    try:
        async with db.begin_nested():
            row = (await db.execute(select(t.c.content).where(t.c.id == LEGACY_ID))).first()
    except Exception:  # the legacy table is absent on a fresh database
        row = None
    if row is not None and isinstance(row.content, dict):
        content, source = row.content, "legacy"
    else:
        content, source = json.loads(LEGACY_DEFAULT.read_text("utf-8")), "bundled"
    doc = from_legacy(content)
    now = _now()
    await db.execute(
        pg_insert(Profile)
        .values(
            handle=LEGACY_ID,
            is_primary=True,
            draft=doc,
            published=doc,
            version=1,
            source=source,
            created_at=now,
            updated_at=now,
            published_at=now,
        )
        .on_conflict_do_nothing()
    )
    await db.commit()


async def _get(db: AsyncSession, handle: str | None, *, lock: bool = False) -> Profile:
    q = select(Profile)
    q = q.where(Profile.handle == handle) if handle else q.where(Profile.is_primary.is_(True))
    if lock:
        q = q.with_for_update()
    row = (await db.execute(q)).scalar_one_or_none()
    if row is None:
        raise ProfileError(404, "not_found", "profile not found")
    return row


# --- public ----------------------------------------------------------------------------------


async def public(db: AsyncSession, handle: str | None) -> dict[str, Any]:
    await ensure_primary(db)
    row = await _get(db, handle)
    if row.published is None:
        raise ProfileError(404, "not_found", "profile not found")
    return {
        "handle": row.handle,
        "document": public_view(row.published),
        "published_at": row.published_at,
    }


# --- owner -----------------------------------------------------------------------------------


async def list_owned(db: AsyncSession) -> list[Owned]:
    await ensure_primary(db)
    rows = (
        await db.execute(select(Profile).order_by(Profile.is_primary.desc(), Profile.handle))
    ).scalars()
    return [_owned(r) for r in rows]


async def get_owned(db: AsyncSession, handle: str) -> Owned:
    await ensure_primary(db)
    return _owned(await _get(db, handle))


def validate(document: dict[str, Any]) -> dict[str, Any]:
    try:
        return Document.model_validate(document).dump()
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(p) for p in first.get("loc", ()))
        msg = str(first.get("msg", "invalid")).removeprefix("Value error, ")
        raise ProfileError(422, "invalid_document", f"{where}: {msg}" if where else msg) from exc


async def save_draft(
    db: AsyncSession, handle: str, version: int, document: dict[str, Any], user_id: uuid.UUID
) -> Owned:
    doc = validate(document)
    row = await _get(db, handle, lock=True)
    if row.version != version:
        raise ProfileError(409, "stale", "the profile changed elsewhere; reload it")
    missing = images_in(doc) - await _image_ids(db, handle)
    if missing:
        raise ProfileError(422, "unknown_image", "an image in the profile was not uploaded")
    row.draft = doc
    row.version = row.version + 1
    row.updated_at = _now()
    row.updated_by = user_id
    await db.flush()
    return _owned(row)


async def publish(db: AsyncSession, handle: str, version: int, user_id: uuid.UUID) -> Owned:
    row = await _get(db, handle, lock=True)
    if row.version != version:
        raise ProfileError(409, "stale", "the profile changed elsewhere; reload it")
    row.published = validate(row.draft)
    row.published_at = _now()
    row.updated_by = user_id
    await db.flush()
    return _owned(row)


async def unpublish(db: AsyncSession, handle: str, user_id: uuid.UUID) -> Owned:
    row = await _get(db, handle, lock=True)
    row.published = None
    row.published_at = None
    row.updated_by = user_id
    await db.flush()
    return _owned(row)


async def preview(db: AsyncSession, handle: str) -> dict[str, Any]:
    """The draft as the public would see it once published."""
    row = await _get(db, handle)
    return {"handle": row.handle, "document": public_view(row.draft), "published_at": None}


# --- images ----------------------------------------------------------------------------------


def sniff(head: bytes) -> str | None:
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return None


async def _image_ids(db: AsyncSession, handle: str) -> set[str]:
    rows = await db.execute(select(ProfileImage.sha256).where(ProfileImage.handle == handle))
    return set(rows.scalars())


def image_path(settings: Settings, handle: str, sha: str) -> Path:
    return settings.DATA_ROOT / IMAGE_DIR / handle / sha


async def read_image(upload: Readable) -> tuple[bytes, str, str]:
    """At most IMAGE_MAX_BYTES (413), PNG/JPEG/WebP/GIF by magic bytes (415), and its sha256."""
    buf = bytearray()
    while chunk := await upload.read(CHUNK):
        buf += chunk
        if len(buf) > IMAGE_MAX_BYTES:
            raise ProfileError(413, "too_large", "images are limited to 5 MB")
    if not buf:
        raise ProfileError(422, "empty", "the file is empty")
    ctype = sniff(bytes(buf[:16]))
    if ctype is None:
        raise ProfileError(415, "unsupported_type", "use a PNG, JPEG, WebP or GIF image")
    return bytes(buf), ctype, hashlib.sha256(buf).hexdigest()


def write_image(settings: Settings, handle: str, sha: str, data: bytes) -> None:
    path = image_path(settings, handle, sha)
    if path.is_file():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{sha}.{uuid.uuid4().hex}.part")
    try:
        with tmp.open("xb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()


async def add_image(
    db: AsyncSession, handle: str, sha: str, ctype: str, size: int
) -> dict[str, Any]:
    await _get(db, handle)
    ids = await _image_ids(db, handle)
    if sha not in ids and len(ids) >= IMAGES_PER_PROFILE:
        raise ProfileError(409, "too_many", f"at most {IMAGES_PER_PROFILE} images per profile")
    await db.execute(
        pg_insert(ProfileImage)
        .values(handle=handle, sha256=sha, content_type=ctype, size_bytes=size)
        .on_conflict_do_nothing()
    )
    return {"id": sha, "content_type": ctype, "size": size}


async def image_for(
    db: AsyncSession, settings: Settings, handle: str | None, sha: str, *, public_only: bool
) -> tuple[Path, str]:
    """The stored file for an image. For the public, only one the published document shows."""
    row = await _get(db, handle)
    if public_only:
        if row.published is None or sha not in images_in(public_view(row.published)):
            raise ProfileError(404, "not_found", "image not found")
    img = await db.get(ProfileImage, (row.handle, sha))
    if img is None:
        raise ProfileError(404, "not_found", "image not found")
    path = image_path(settings, row.handle, sha)
    if not path.is_file():
        raise ProfileError(404, "not_found", "image not found")
    return path, img.content_type
