"""Storage Manager (docs/52-storage.md; contract: docs/storage-api.md). Prefix /api/v1/storage.

Admin session on every route, CSRF on every write, the admin's password for every change. The
API never changes files: it files a request that the host agent checks again and carries out.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.api.ui import ui_module
from app.auth.deps import AdminRequired, DbSession
from app.auth.security import verify_password
from app.services import audit
from app.services import storage_manager as svc
from app.services.audit import ClientInfo
from app.storage_settings import StorageSettingsDep

UI_MODULE = ui_module("storage", label="Storage", group="admin", icon="hard-drive", order=80)
router = APIRouter(prefix="/v1/storage", tags=["storage"])

Action = Literal["trash", "move", "remove_image", "restore", "purge"]
ItemId = Annotated[str, Field(pattern=r"^[0-9a-f]{24,32}$")]
PREVIEW_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "sandbox; default-src 'none'",
    "Cache-Control": "private, no-store",
    "Content-Disposition": "inline",
}


class PlanIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Action
    ids: list[ItemId] = Field(min_length=1, max_length=200)


class ExecuteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: str = Field(min_length=1, max_length=1024)
    confirm: Literal[True]


class ConfigIO(BaseModel):
    model_config = ConfigDict(extra="forbid")
    warn_percent: int = Field(ge=50, le=98)
    critical_percent: int = Field(le=99)
    retention_days: int = Field(ge=1, le=365)

    @model_validator(mode="after")
    def ordered(self) -> ConfigIO:
        if self.critical_percent <= self.warn_percent:
            raise ValueError("critical_percent must be above warn_percent")
        return self


def http_error(exc: svc.StorageError) -> HTTPException:
    return HTTPException(exc.status, {"code": exc.code, "message": exc.message})


def redis_of(request: Request) -> Any:
    redis = getattr(request.app.state, "redis", None)
    if redis is None:
        raise HTTPException(503, {"code": "unavailable", "message": "Redis is not available"})
    return redis


@router.get("/overview")
async def overview(_: AdminRequired, cfg: StorageSettingsDep) -> dict[str, Any]:
    """Disks, consumers, growth history, alerts and the agent's state."""
    return await asyncio.to_thread(svc.overview, cfg)


@router.get("/items")
async def items(
    _: AdminRequired,
    cfg: StorageSettingsDep,
    q: Annotated[str | None, Query(max_length=200)] = None,
    category: Annotated[str | None, Query(max_length=40)] = None,
    disk: Literal["ssd", "hdd"] | None = None,
    root: Annotated[str | None, Query(max_length=200)] = None,
    service: Annotated[str | None, Query(max_length=100)] = None,
    state: Literal["eligible", "protected"] | None = None,
    unused_days: Annotated[int | None, Query(ge=0, le=3650)] = None,
    min_bytes: Annotated[int | None, Query(ge=0)] = None,
    sort: Literal["size", "modified", "name"] = "size",
    order: Literal["asc", "desc"] = "desc",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    """The library, filtered and paged."""
    f = {
        "q": q, "category": category, "disk": disk, "root": root, "service": service,
        "state": state, "unused_days": unused_days, "min_bytes": min_bytes, "sort": sort,
        "order": order, "limit": limit, "offset": offset,
    }  # fmt: skip
    return await asyncio.to_thread(svc.items, cfg, f)


@router.get("/folders")
async def folders(
    _: AdminRequired,
    cfg: StorageSettingsDep,
    root: Annotated[str | None, Query(max_length=200)] = None,
    path: Annotated[str, Query(max_length=2000)] = "",
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    """One folder of the last scan, or the libraries when no root is given."""
    try:
        return await asyncio.to_thread(svc.folder, cfg, root, path, limit, offset)
    except svc.StorageError as exc:
        raise http_error(exc) from None


@router.get("/items/{item_id}/preview", response_class=Response)
async def preview(
    _: AdminRequired,
    request: Request,
    cfg: StorageSettingsDep,
    item_id: Annotated[str, Path(pattern=r"^[0-9a-f]{24}$")],
) -> Response:
    """The file itself (Range supported); text is the first 64 KiB as plain text."""
    try:
        fd, st, item = await asyncio.to_thread(svc.open_preview, cfg, item_id)
    except svc.StorageError as exc:
        raise http_error(exc) from None
    if item["preview"] == "text":
        try:
            data = await asyncio.to_thread(os.pread, fd, svc.TEXT_PREVIEW_BYTES, 0)
        finally:
            os.close(fd)
        text = data.decode("utf-8", errors="replace")
        return Response(text, media_type="text/plain; charset=utf-8", headers=PREVIEW_HEADERS)
    try:
        span = svc.parse_range(request.headers.get("range"), st.st_size)
    except svc.StorageError as exc:
        os.close(fd)
        raise HTTPException(
            416, {"code": exc.code, "message": exc.message},
            headers={"Content-Range": f"bytes */{st.st_size}"},
        ) from None  # fmt: skip
    start, end = span or (0, st.st_size - 1)
    headers = PREVIEW_HEADERS | {"Accept-Ranges": "bytes", "Content-Length": str(end - start + 1)}
    if span:
        headers["Content-Range"] = f"bytes {start}-{end}/{st.st_size}"

    def body() -> Iterator[bytes]:
        with open(fd, "rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0 and (chunk := f.read(min(1 << 20, left))):
                left -= len(chunk)
                yield chunk

    return StreamingResponse(
        body(), status_code=206 if span else 200, media_type=item["media_type"], headers=headers
    )


@router.get("/duplicates")
async def duplicates(_: AdminRequired, cfg: StorageSettingsDep) -> dict[str, Any]:
    """Files with identical content (SHA-256), largest waste first."""
    return await asyncio.to_thread(svc.duplicates, cfg)


@router.get("/trash")
async def trash(_: AdminRequired, cfg: StorageSettingsDep) -> dict[str, Any]:
    """Recoverable files. Nothing here is ever purged automatically."""
    return await asyncio.to_thread(svc.trash, cfg)


@router.post("/plans")
async def plan(
    admin: AdminRequired, request: Request, cfg: StorageSettingsDep, body: PlanIn
) -> dict[str, Any]:
    """What an action would do. Changes nothing."""
    out = await asyncio.to_thread(svc.build_plan, cfg, body.action, body.ids)
    key = f"storage:plan:{admin.user.id}:{out['plan_id']}"
    await redis_of(request).set(key, json.dumps(out), ex=cfg.STORAGE_PLAN_TTL_SECONDS)
    return out


@router.post("/plans/{plan_id}/execute", status_code=202)
async def execute(
    admin: AdminRequired, request: Request, db: DbSession, cfg: StorageSettingsDep,
    plan_id: uuid.UUID, body: ExecuteIn,
) -> dict[str, Any]:  # fmt: skip
    """Run a plan once: the password, then a request for the agent. Audited either way."""
    client, user = ClientInfo.from_request(request), admin.user
    if not await asyncio.to_thread(verify_password, user.password_hash, body.password):
        audit.record(db, "storage_execute_refused", client, actor_user_id=user.id,
                     details={"plan_id": str(plan_id)})  # fmt: skip
        await db.commit()
        raise HTTPException(403, {"code": "reauth_failed", "message": "the password is not right"})
    raw = await redis_of(request).getdel(f"storage:plan:{user.id}:{plan_id}")
    if raw is None:
        raise HTTPException(404, {"code": "plan_not_found", "message": "the plan has expired"})
    p = json.loads(raw)
    rows = [{k: i[k] for k in ("id", "name", "path")} for i in p["items"] if i["ok"]]
    if not rows:
        raise HTTPException(409, {"code": "nothing_to_do", "message": "every item is blocked"})
    req = {
        "id": str(uuid.uuid4()), "action": p["action"], "requested_by": user.email,
        "created_at": datetime.now(UTC).isoformat(timespec="milliseconds"),
        "estimated_bytes": p["estimated_bytes"], "items": rows,
    }  # fmt: skip
    # The audit row is committed first: a change can never happen without one.
    audit.record(db, f"storage_{p['action']}", client, actor_user_id=user.id,
                 details={"operation_id": req["id"], "count": len(rows),
                          "estimated_bytes": p["estimated_bytes"],
                          "paths": [r["path"][:300] for r in rows]})  # fmt: skip
    await db.commit()
    try:
        await asyncio.to_thread(svc.submit, cfg, req)
    except svc.StorageError as exc:
        audit.record(db, "storage_submit_failed", client, actor_user_id=user.id,
                     details={"operation_id": req["id"], "code": exc.code})  # fmt: skip
        await db.commit()
        raise http_error(exc) from None
    return svc.queued(req)


@router.get("/operations")
async def operations(
    _: AdminRequired, cfg: StorageSettingsDep, limit: Annotated[int, Query(ge=1, le=200)] = 50
) -> dict[str, Any]:
    """The newest operations with their estimated and actual reclaimed space."""
    return {"items": await asyncio.to_thread(svc.operations, cfg, limit)}


@router.get("/operations/{operation_id}")
async def operation(
    _: AdminRequired, cfg: StorageSettingsDep, operation_id: uuid.UUID
) -> dict[str, Any]:
    out = await asyncio.to_thread(svc.operation, cfg, operation_id)
    if out is None:
        raise HTTPException(404, {"code": "not_found", "message": "no such operation"})
    return out


@router.put("/config")
async def put_config(
    admin: AdminRequired, request: Request, db: DbSession, cfg: StorageSettingsDep, body: ConfigIO
) -> ConfigIO:
    """Alert thresholds and how long trash is kept before it is offered for purging."""
    audit.record(db, "storage_config_changed", ClientInfo.from_request(request),
                 actor_user_id=admin.user.id, details=body.model_dump())  # fmt: skip
    await db.commit()
    req = {"id": str(uuid.uuid4()), "action": "config", "config": body.model_dump(),
           "requested_by": admin.user.email, "items": [], "estimated_bytes": 0,
           "created_at": datetime.now(UTC).isoformat(timespec="milliseconds")}  # fmt: skip
    try:
        await asyncio.to_thread(svc.submit, cfg, req)
    except svc.StorageError as exc:
        raise http_error(exc) from None
    return body
