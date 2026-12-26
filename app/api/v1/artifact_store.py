"""/api/v1/artifact-store: large agent artifacts on the HDD (Phase 5, Workstream E;
docs/platform/PHASE_5_ARTIFACT_STORE.md).

Reads are owner-scoped (an admin sees all; anything else is 404). Uploads are admin-only over
HTTP; agents inside the app call app/artifacts/store.py directly. Every route that touches
bytes answers 503 `artifact_store_unavailable` when the store refuses (disabled, HDD not
mounted, root outside the HDD, low space): there is no fallback location.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import func, select

from app.api.ui import ui_meta, ui_module
from app.artifacts import store
from app.artifacts.config import StoreConfig, store_config
from app.auth.deps import CsrfProtected, Current, DbSession, SettingsDep
from app.models.ai import BlobObject
from app.schemas.common import Page
from app.services import audit
from app.services.audit import ClientInfo

UI_MODULE = ui_module(
    "artifact_store", label="Artifact store", group="platform", icon="hard-drive", order=65
)
router = APIRouter(prefix="/v1/artifact-store", tags=["artifact-store"])


def get_store_config(settings: SettingsDep) -> StoreConfig:
    """The store's settings (app/artifacts/config.py) on this process's data disk."""
    return store_config(settings)


StoreCfg = Annotated[StoreConfig, Depends(get_store_config)]
NOT_FOUND = {"code": "not_found"}


class BlobOut(BaseModel):
    id: uuid.UUID
    agent_id: str
    owner_user_id: uuid.UUID | None
    name: str
    content_type: str
    state: Literal["writing", "stored", "deleted"]
    size_bytes: int | None  # None until stored
    reserved_bytes: int
    sha256: str | None
    created_at: datetime
    stored_at: datetime | None
    expires_at: datetime
    deleted_at: datetime | None
    delete_reason: str | None
    last_verified_at: datetime | None
    verify_ok: bool | None


class AgentUsageOut(BaseModel):
    agent_id: str
    stored_objects: int
    stored_bytes: int
    writing_objects: int
    reserved_bytes: int
    quota_bytes: int
    verify_failed: int


class StoreStatusOut(BaseModel):
    enabled: bool
    available: bool
    code: str
    message: str
    root: str | None  # admins only
    free_bytes: int | None  # None = unknown (store unavailable or not an admin)
    total_bytes: int | None
    max_object_bytes: int
    quota_bytes_per_agent: int
    retention_days: int
    usage: list[AgentUsageOut]


class VerifyOut(BaseModel):
    id: uuid.UUID
    verify_ok: bool


def _admin(current: Current) -> bool:
    return bool(current.user.role.name == "admin")


def _out(r: BlobObject) -> BlobOut:
    return BlobOut.model_validate(r, from_attributes=True)


def _unavailable(exc: store.StoreUnavailable) -> HTTPException:
    return HTTPException(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        {"code": "artifact_store_unavailable", "reason": exc.code, "message": str(exc)},
    )


async def _visible(db: DbSession, current: Current, oid: uuid.UUID) -> BlobObject:
    row = await db.get(BlobObject, oid)
    if row is None or (not _admin(current) and row.owner_user_id != current.user.id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND)
    return row


@router.get("/status", response_model=StoreStatusOut)
async def get_status(current: Current, db: DbSession, cfg: StoreCfg) -> StoreStatusOut:
    """Whether the store can be used, free space on the HDD, and usage per agent against its
    quota (a user sees only their own objects)."""
    admin = _admin(current)
    s = store.root_status(cfg)
    use = await store.usage(db, cfg, owner_user_id=None if admin else current.user.id)
    return StoreStatusOut(
        enabled=cfg.ARTIFACT_STORE_ENABLED,
        available=s.available,
        code=s.code,
        message=s.message if admin else ("available" if s.available else "unavailable"),
        root=s.root if admin else None,
        free_bytes=s.free_bytes if admin else None,
        total_bytes=s.total_bytes if admin else None,
        max_object_bytes=cfg.ARTIFACT_STORE_MAX_OBJECT_MB * store.MB,
        quota_bytes_per_agent=cfg.ARTIFACT_STORE_QUOTA_MB_PER_AGENT * store.MB,
        retention_days=cfg.ARTIFACT_STORE_RETENTION_DAYS,
        usage=[AgentUsageOut(**u.__dict__) for u in use],
    )


@router.get("/objects", response_model=Page[BlobOut])
async def list_objects(
    current: Current,
    db: DbSession,
    agent_id: Annotated[str | None, Query(max_length=64)] = None,
    state: Literal["writing", "stored", "deleted"] | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[BlobOut]:
    conds = []
    if not _admin(current):
        conds.append(BlobObject.owner_user_id == current.user.id)
    if agent_id is not None:
        conds.append(BlobObject.agent_id == agent_id)
    if state is not None:
        conds.append(BlobObject.state == state)
    total = await db.scalar(select(func.count()).select_from(BlobObject).where(*conds))
    rows = await db.scalars(
        select(BlobObject)
        .where(*conds)
        .order_by(BlobObject.created_at.desc(), BlobObject.id)
        .limit(limit)
        .offset(offset)
    )
    return Page(items=[_out(r) for r in rows], total=int(total or 0), limit=limit, offset=offset)


@router.get("/objects/{object_id}", response_model=BlobOut)
async def get_object(object_id: uuid.UUID, current: Current, db: DbSession) -> BlobOut:
    return _out(await _visible(db, current, object_id))


@router.get("/objects/{object_id}/content")
async def get_content(
    object_id: uuid.UUID, current: Current, db: DbSession, cfg: StoreCfg
) -> StreamingResponse:
    """The bytes, with their recorded sha256 in `X-Content-SHA256`."""
    row = await _visible(db, current, object_id)
    try:
        path = store.open_path(cfg, row)
    except store.StoreUnavailable as exc:
        raise _unavailable(exc) from None
    except FileNotFoundError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, {"code": "content_missing"}) from None
    return StreamingResponse(
        store.iter_file(path),
        media_type=row.content_type,
        headers={
            "Content-Length": str(row.size_bytes),
            "X-Content-SHA256": row.sha256 or "",
            "Content-Disposition": "attachment",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post(
    "/objects",
    response_model=BlobOut,
    status_code=201,
    openapi_extra=ui_meta(label="Store artifact", kind="action"),
)
async def upload(
    request: Request,
    current: CsrfProtected,
    db: DbSession,
    cfg: StoreCfg,
    agent_id: Annotated[str, Query(max_length=64)],
    name: Annotated[str, Query(min_length=1, max_length=200)],
    content_type: Annotated[str, Query(max_length=100)] = "application/octet-stream",
) -> BlobOut:
    """Admin only. The body is the raw bytes; Content-Length is required and must match."""
    if not _admin(current):
        raise HTTPException(status.HTTP_403_FORBIDDEN, {"code": "admin_required"})
    length = request.headers.get("content-length")
    if length is None or not length.isdigit():
        raise HTTPException(status.HTTP_411_LENGTH_REQUIRED, {"code": "length_required"})

    async def body() -> AsyncIterator[bytes]:
        async for chunk in request.stream():
            if chunk:
                yield chunk

    try:
        row = await store.put(
            request.app.state.sessionmaker, cfg, agent_id=agent_id,
            owner_user_id=current.user.id, name=name, content_type=content_type,
            size=int(length), chunks=body(), now=datetime.now(UTC),
        )  # fmt: skip
    except store.StoreUnavailable as exc:
        raise _unavailable(exc) from None
    except store.StoreRefused as exc:
        code = {"too_large": 413, "quota_exceeded": 409}.get(exc.code, 422)
        raise HTTPException(code, {"code": exc.code, "message": str(exc)}) from None
    audit.record(
        db, "artifact_store_put", ClientInfo.from_request(request), actor_user_id=current.user.id,
        details={"object_id": str(row.id), "agent_id": agent_id, "size_bytes": row.size_bytes,
                 "sha256": row.sha256},
    )  # fmt: skip
    await db.commit()
    return _out(row)


@router.post("/objects/{object_id}/verify", response_model=VerifyOut)
async def verify_object(
    object_id: uuid.UUID,
    request: Request,
    current: CsrfProtected,
    db: DbSession,
    cfg: StoreCfg,
) -> VerifyOut:
    """Re-hash the file and record whether it still matches its sha256."""
    row = await _visible(db, current, object_id)
    if row.state != "stored":
        raise HTTPException(status.HTTP_409_CONFLICT, {"code": "not_stored"})
    try:
        store.check_root(cfg)
        ok = await store.verify(request.app.state.sessionmaker, cfg, row, now=datetime.now(UTC))
    except store.StoreUnavailable as exc:
        raise _unavailable(exc) from None
    return VerifyOut(id=row.id, verify_ok=ok)


@router.delete(
    "/objects/{object_id}",
    response_model=BlobOut,
    openapi_extra=ui_meta(label="Delete artifact", kind="action", danger="confirm"),
)
async def delete_object(
    object_id: uuid.UUID,
    request: Request,
    current: CsrfProtected,
    db: DbSession,
    cfg: StoreCfg,
) -> BlobOut:
    """Remove the file and keep a tombstone row. Refused while the HDD is unavailable."""
    row = await _visible(db, current, object_id)
    if row.state == "deleted":
        return _out(row)
    try:
        await store.delete(
            request.app.state.sessionmaker, cfg, row, reason="user", now=datetime.now(UTC)
        )
    except store.StoreUnavailable as exc:
        raise _unavailable(exc) from None
    audit.record(
        db, "artifact_store_delete", ClientInfo.from_request(request),
        actor_user_id=current.user.id,
        details={"object_id": str(row.id), "agent_id": row.agent_id},
    )  # fmt: skip
    await db.commit()
    await db.refresh(row)  # the store settled it in its own transaction
    return _out(row)
