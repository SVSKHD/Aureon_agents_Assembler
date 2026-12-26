"""Profile owner API (docs/53-profile.md). Prefix /api/v1/profile. Admin only, CSRF on writes.

GET    /                               the profiles (the primary first)
GET    /{handle}                       draft, published, version, has_unpublished
PUT    /{handle}/draft                 save the draft {version, document} (409 stale, 422 invalid)
POST   /{handle}/publish               publish the draft {version}
POST   /{handle}/unpublish             take the public page down
GET    /{handle}/preview               the draft as the public would see it
POST   /{handle}/images                upload an image (multipart `file`; PNG/JPEG/WebP/GIF, 5 MB)
GET    /{handle}/images/{id}           an uploaded image (owner; drafts included)

The public read is GET /api/public/profile[/{handle}] (app/api/v1/public.py): published
document only, private parts removed server-side by app/profile/document.py `public_view`.
Every write is audited (handle and version only, never the document).
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, File, HTTPException, Path, Request, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict

from app.api.ui import ui_module
from app.auth.deps import AdminRequired, DbSession, SettingsDep
from app.models.profile import HANDLE_RE
from app.services import audit
from app.services import profile as svc
from app.services.audit import ClientInfo
from app.services.health import check_data_root

UI_MODULE = ui_module("profile", label="Profile", group="personal", icon="person", order=38)
router = APIRouter(prefix="/v1/profile", tags=["profile"])
Handle = Annotated[str, Path(pattern=HANDLE_RE)]
ImageId = Annotated[str, Path(pattern=r"^[0-9a-f]{64}$")]
ERRORS: dict[int | str, dict[str, Any]] = {403: {}, 404: {}, 409: {}, 413: {}, 415: {}, 422: {}}


class OwnedOut(BaseModel):
    handle: str
    is_primary: bool
    draft: dict[str, Any]
    published: dict[str, Any] | None
    version: int
    source: str
    has_unpublished: bool
    updated_at: datetime
    published_at: datetime | None


class DraftIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int
    document: dict[str, Any]


class VersionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int


class PublicOut(BaseModel):
    handle: str
    document: dict[str, Any]
    published_at: datetime | None


class ImageOut(BaseModel):
    id: str
    content_type: str
    size: int


def _fail(exc: svc.ProfileError) -> HTTPException:
    return HTTPException(exc.status, {"code": exc.code, "detail": exc.message})


def _out(o: svc.Owned) -> OwnedOut:
    return OwnedOut(
        handle=o.handle,
        is_primary=o.is_primary,
        draft=o.draft,
        published=o.published,
        version=o.version,
        source=o.source,
        has_unpublished=o.has_unpublished,
        updated_at=o.updated_at,
        published_at=o.published_at,
    )


def _audit(db: Any, request: Request, admin: Any, event: str, **details: Any) -> None:
    audit.record(
        db, event, ClientInfo.from_request(request), actor_user_id=admin.user.id, details=details
    )


@router.get("", response_model=list[OwnedOut], responses=ERRORS)
async def list_profiles(db: DbSession, _: AdminRequired) -> list[OwnedOut]:
    return [_out(o) for o in await svc.list_owned(db)]


@router.get("/{handle}", response_model=OwnedOut, responses=ERRORS)
async def get_profile(handle: Handle, db: DbSession, _: AdminRequired) -> OwnedOut:
    try:
        return _out(await svc.get_owned(db, handle))
    except svc.ProfileError as exc:
        raise _fail(exc) from exc


@router.put("/{handle}/draft", response_model=OwnedOut, responses=ERRORS)
async def save_draft(
    handle: Handle, body: DraftIn, request: Request, db: DbSession, admin: AdminRequired
) -> OwnedOut:
    try:
        out = await svc.save_draft(db, handle, body.version, body.document, admin.user.id)
    except svc.ProfileError as exc:
        raise _fail(exc) from exc
    _audit(db, request, admin, "profile_draft_saved", profile=handle, version=out.version)
    await db.commit()
    return _out(out)


@router.post("/{handle}/publish", response_model=OwnedOut, responses=ERRORS)
async def publish(
    handle: Handle, body: VersionIn, request: Request, db: DbSession, admin: AdminRequired
) -> OwnedOut:
    try:
        out = await svc.publish(db, handle, body.version, admin.user.id)
    except svc.ProfileError as exc:
        raise _fail(exc) from exc
    _audit(db, request, admin, "profile_published", profile=handle, version=out.version)
    await db.commit()
    return _out(out)


@router.post("/{handle}/unpublish", response_model=OwnedOut, responses=ERRORS)
async def unpublish(
    handle: Handle, request: Request, db: DbSession, admin: AdminRequired
) -> OwnedOut:
    try:
        out = await svc.unpublish(db, handle, admin.user.id)
    except svc.ProfileError as exc:
        raise _fail(exc) from exc
    _audit(db, request, admin, "profile_unpublished", profile=handle)
    await db.commit()
    return _out(out)


@router.get("/{handle}/preview", response_model=PublicOut, responses=ERRORS)
async def preview(handle: Handle, db: DbSession, _: AdminRequired) -> PublicOut:
    try:
        return PublicOut(**await svc.preview(db, handle))
    except svc.ProfileError as exc:
        raise _fail(exc) from exc


@router.post("/{handle}/images", response_model=ImageOut, status_code=201, responses=ERRORS)
async def upload_image(
    handle: Handle,
    request: Request,
    db: DbSession,
    admin: AdminRequired,
    settings: SettingsDep,
    file: Annotated[UploadFile, File()],
) -> ImageOut:
    try:
        await asyncio.to_thread(check_data_root, settings)
    except RuntimeError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "image storage is not mounted"
        ) from exc
    try:
        data, ctype, sha = await svc.read_image(file)
        out = await svc.add_image(db, handle, sha, ctype, len(data))
    except svc.ProfileError as exc:
        raise _fail(exc) from exc
    await asyncio.to_thread(svc.write_image, settings, handle, sha, data)
    _audit(db, request, admin, "profile_image_uploaded", profile=handle, image=sha)
    await db.commit()
    return ImageOut(**out)


@router.get("/{handle}/images/{image_id}", response_class=FileResponse, responses=ERRORS)
async def owner_image(
    handle: Handle, image_id: ImageId, db: DbSession, _: AdminRequired, settings: SettingsDep
) -> FileResponse:
    try:
        path, ctype = await svc.image_for(db, settings, handle, image_id, public_only=False)
    except svc.ProfileError as exc:
        raise _fail(exc) from exc
    return FileResponse(
        path,
        media_type=ctype,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=86400, immutable",
        },
    )
