"""AI artifacts: documents kept from a chat, with every version (docs/48-ai-workspace-api.md).

GET    /api/ai/artifacts?conversation_id&limit&offset   the caller's artifacts, newest first
POST   /api/ai/artifacts                                create (version 1)
GET    /api/ai/artifacts/{id}                           current content + version list
GET    /api/ai/artifacts/{id}/versions/{version}        one version's content
POST   /api/ai/artifacts/{id}/versions                  a new current version
POST   /api/ai/artifacts/{id}/restore {version}         a new current version copied from it
PATCH  /api/ai/artifacts/{id} {title}                   rename
DELETE /api/ai/artifacts/{id}                           delete with every version

Owner-scoped (another user's id is 404), CSRF on every write. Content is at most
ARTIFACT_MAX_BYTES (UTF-8) per version and an artifact holds at most ARTIFACT_MAX_VERSIONS
versions: the next write answers 409 `too_many_versions` (nothing is pruned silently).
Content is stored and returned as text; it is never executed or rendered by the server.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import func, select, update

from app.api.ui import ui_module
from app.auth.deps import CsrfProtected, Current, DbSession
from app.core.logging import get_logger
from app.models.ai import Artifact, ArtifactVersion, Conversation, Message
from app.schemas.common import Page

UI_MODULE = ui_module("artifacts", label="Artifacts", group="ai", icon="file-code", order=41)
router = APIRouter(prefix="/ai/artifacts", tags=["ai"])
log = get_logger("api.ai_artifacts")

ARTIFACT_MAX_BYTES = 1024 * 1024
ARTIFACT_MAX_VERSIONS = 100

Kind = Literal[
    "code", "html", "vue", "react", "markdown", "table", "mermaid", "chart", "json", "svg",
    "document",
]  # fmt: skip
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
Language = Annotated[
    str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Za-z0-9#+._-]{1,40}$")
]
# Characters are capped here; the UTF-8 byte cap (1 MB) is checked after.
Content = Annotated[str, StringConstraints(max_length=ARTIFACT_MAX_BYTES)]


def _err(code: int, key: str, message: str) -> HTTPException:
    return HTTPException(code, {"code": key, "message": message})


def _size(content: str) -> int:
    size = len(content.encode("utf-8"))
    if size > ARTIFACT_MAX_BYTES:
        raise _err(413, "content_too_large", "an artifact version is at most 1 MB")
    return size


class ArtifactOut(BaseModel):
    id: uuid.UUID
    kind: Kind
    title: str
    language: str | None
    conversation_id: uuid.UUID | None
    message_id: int | None
    version: int
    size: int
    created_at: datetime
    updated_at: datetime


class VersionMeta(BaseModel):
    version: int
    created_at: datetime
    source: Literal["ai", "user"]
    note: str | None
    size: int


class ArtifactDetail(ArtifactOut):
    content: str
    versions: list[VersionMeta]


class VersionOut(VersionMeta):
    artifact_id: uuid.UUID
    content: str


class ArtifactIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Kind
    title: Title
    language: Language | None = None
    content: Content
    conversation_id: uuid.UUID | None = None
    message_id: int | None = Field(default=None, ge=1)


class VersionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: Content
    source: Literal["ai", "user"]
    note: Note | None = None


class RestoreIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = Field(ge=1)


class ArtifactPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Title | None = None


async def _owned(
    db: DbSession, user_id: uuid.UUID, artifact_id: uuid.UUID, *, lock: bool = False
) -> Artifact:
    q = select(Artifact).where(Artifact.id == artifact_id, Artifact.user_id == user_id)
    if lock:
        q = q.with_for_update()
    art = await db.scalar(q)
    if art is None:
        raise _err(404, "not_found", "artifact not found")
    return art


async def _current(db: DbSession, art: Artifact) -> ArtifactVersion:
    row = await db.scalar(
        select(ArtifactVersion).where(
            ArtifactVersion.artifact_id == art.id, ArtifactVersion.version == art.current_version
        )
    )
    assert row is not None
    return row


def _out(art: Artifact, size: int) -> ArtifactOut:
    return ArtifactOut(
        id=art.id, kind=art.kind, title=art.title, language=art.language,
        conversation_id=art.conversation_id, message_id=art.message_id,
        version=art.current_version, size=size, created_at=art.created_at,
        updated_at=art.updated_at,
    )  # fmt: skip


async def _detail(db: DbSession, art: Artifact) -> ArtifactDetail:
    rows = (
        await db.scalars(
            select(ArtifactVersion)
            .where(ArtifactVersion.artifact_id == art.id)
            .order_by(ArtifactVersion.version)
        )
    ).all()
    cur = next(v for v in rows if v.version == art.current_version)
    return ArtifactDetail(
        **_out(art, cur.size).model_dump(),
        content=cur.content,
        versions=[
            VersionMeta(
                version=v.version,
                created_at=v.created_at,
                source=v.source,
                note=v.note,
                size=v.size,
            )
            for v in rows
        ],
    )


@router.get("", response_model=Page[ArtifactOut])
async def list_artifacts(
    db: DbSession,
    current: Current,
    conversation_id: uuid.UUID | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> Page[ArtifactOut]:
    where = [Artifact.user_id == current.user.id]
    if conversation_id is not None:
        where.append(Artifact.conversation_id == conversation_id)
    total = await db.scalar(select(func.count()).select_from(Artifact).where(*where))
    rows = (
        await db.execute(
            select(Artifact, ArtifactVersion.size)
            .join(
                ArtifactVersion,
                (ArtifactVersion.artifact_id == Artifact.id)
                & (ArtifactVersion.version == Artifact.current_version),
            )
            .where(*where)
            .order_by(Artifact.updated_at.desc(), Artifact.id)
            .limit(limit)
            .offset(offset)
        )
    ).all()
    return Page(
        items=[_out(a, size) for a, size in rows], total=int(total or 0), limit=limit,
        offset=offset,
    )  # fmt: skip


@router.post(
    "",
    response_model=ArtifactDetail,
    status_code=status.HTTP_201_CREATED,
    responses={404: {}, 413: {}, 422: {}},
)
async def create_artifact(
    body: ArtifactIn, db: DbSession, current: CsrfProtected
) -> ArtifactDetail:
    """Version 1 of a new artifact. A conversation (and a message of it) may be linked: only
    the caller's own."""
    if body.message_id is not None and body.conversation_id is None:
        raise _err(422, "conversation_required", "message_id needs its conversation_id")
    if body.conversation_id is not None:
        conv = await db.scalar(
            select(Conversation.id).where(
                Conversation.id == body.conversation_id, Conversation.user_id == current.user.id
            )
        )
        if conv is None:
            raise _err(404, "conversation_not_found", "conversation not found")
        if body.message_id is not None:
            msg = await db.scalar(
                select(Message.id).where(
                    Message.id == body.message_id, Message.conversation_id == body.conversation_id
                )
            )
            if msg is None:
                raise _err(404, "message_not_found", "message not found in this conversation")
    size = _size(body.content)
    art = Artifact(
        user_id=current.user.id, conversation_id=body.conversation_id,
        message_id=body.message_id, kind=body.kind, title=body.title, language=body.language,
        current_version=1,
    )  # fmt: skip
    db.add(art)
    await db.flush()
    db.add(ArtifactVersion(artifact_id=art.id, version=1, content=body.content, size=size,
                           source="ai" if body.message_id else "user"))  # fmt: skip
    await db.commit()
    await db.refresh(art)
    log.info("ai_artifact_created", kind=art.kind, size=size)  # never the content
    return await _detail(db, art)


@router.get("/{artifact_id}", response_model=ArtifactDetail, responses={404: {}})
async def get_artifact(artifact_id: uuid.UUID, db: DbSession, current: Current) -> ArtifactDetail:
    return await _detail(db, await _owned(db, current.user.id, artifact_id))


@router.get("/{artifact_id}/versions/{version}", response_model=VersionOut, responses={404: {}})
async def get_version(
    artifact_id: uuid.UUID, version: int, db: DbSession, current: Current
) -> VersionOut:
    art = await _owned(db, current.user.id, artifact_id)
    row = await db.scalar(
        select(ArtifactVersion).where(
            ArtifactVersion.artifact_id == art.id, ArtifactVersion.version == version
        )
    )
    if row is None:
        raise _err(404, "version_not_found", "no such version")
    return VersionOut(
        artifact_id=art.id, version=row.version, created_at=row.created_at,
        source=row.source, note=row.note, size=row.size, content=row.content,
    )  # fmt: skip


async def _add_version(
    db: DbSession, art: Artifact, content: str, source: str, note: str | None
) -> None:
    """`art` must be locked (FOR UPDATE): versions are numbered one after another."""
    if art.current_version >= ARTIFACT_MAX_VERSIONS:
        raise _err(
            409, "too_many_versions", f"an artifact keeps at most {ARTIFACT_MAX_VERSIONS} versions"
        )
    size = _size(content)
    nxt = art.current_version + 1
    db.add(ArtifactVersion(artifact_id=art.id, version=nxt, content=content, size=size,
                           source=source, note=note or None))  # fmt: skip
    await db.execute(
        update(Artifact)
        .where(Artifact.id == art.id)
        .values(current_version=nxt, updated_at=func.now())
    )
    await db.commit()
    await db.refresh(art)


@router.post(
    "/{artifact_id}/versions",
    response_model=ArtifactDetail,
    status_code=status.HTTP_201_CREATED,
    responses={404: {}, 409: {}, 413: {}},
)
async def add_version(
    artifact_id: uuid.UUID, body: VersionIn, db: DbSession, current: CsrfProtected
) -> ArtifactDetail:
    art = await _owned(db, current.user.id, artifact_id, lock=True)
    await _add_version(db, art, body.content, body.source, body.note)
    return await _detail(db, art)


@router.post(
    "/{artifact_id}/restore",
    response_model=ArtifactDetail,
    status_code=status.HTTP_201_CREATED,
    responses={404: {}, 409: {}},
)
async def restore_version(
    artifact_id: uuid.UUID, body: RestoreIn, db: DbSession, current: CsrfProtected
) -> ArtifactDetail:
    """A new current version with the content of an older one (history is never rewritten)."""
    art = await _owned(db, current.user.id, artifact_id, lock=True)
    old = await db.scalar(
        select(ArtifactVersion).where(
            ArtifactVersion.artifact_id == art.id, ArtifactVersion.version == body.version
        )
    )
    if old is None:
        raise _err(404, "version_not_found", "no such version")
    await _add_version(db, art, old.content, "user", f"restored from version {body.version}")
    return await _detail(db, art)


@router.patch("/{artifact_id}", response_model=ArtifactOut, responses={404: {}, 422: {}})
async def patch_artifact(
    artifact_id: uuid.UUID, body: ArtifactPatch, db: DbSession, current: CsrfProtected
) -> ArtifactOut:
    art = await _owned(db, current.user.id, artifact_id, lock=True)
    if body.title is not None:
        art.title = body.title
        art.updated_at = func.now()
    await db.commit()
    await db.refresh(art)
    return _out(art, (await _current(db, art)).size)


@router.delete("/{artifact_id}", status_code=status.HTTP_204_NO_CONTENT, responses={404: {}})
async def delete_artifact(artifact_id: uuid.UUID, db: DbSession, current: CsrfProtected) -> None:
    art = await _owned(db, current.user.id, artifact_id)
    await db.delete(art)
    await db.commit()


__all__ = ["ARTIFACT_MAX_BYTES", "ARTIFACT_MAX_VERSIONS", "router"]
