"""Music API administration (docs/46-music.md): clients and their API keys.

    GET/POST  /api/v1/music/admin/clients
    PATCH     /api/v1/music/admin/clients/{client_id}
    GET/POST  /api/v1/music/admin/clients/{client_id}/keys
    DELETE    /api/v1/music/admin/clients/{client_id}/keys/{key_id}     revoke
    POST      /api/v1/music/admin/clients/{client_id}/keys/{key_id}/regenerate

Signed-in Aureon admins only (session cookie + CSRF). A new key is returned in plaintext exactly
once, with Cache-Control: no-store; afterwards only its prefix is ever shown. Regenerating
issues a replacement with the same name and scopes and revokes the old key in one commit.
`GET .../keys?active=true` lists only keys that authenticate now (neither revoked nor expired).
A key's scopes must be within its client's (422). Every write is audited (music_client_*,
music_key_*).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.ui import ui_module
from app.auth.deps import AdminRequired, DbSession
from app.models.music import MusicApiKey, MusicClient
from app.music import auth as music_auth
from app.music.contracts import MusicError
from app.schemas.music import (
    ClientCreateIn,
    ClientList,
    ClientOut,
    ClientUpdateIn,
    KeyCreatedOut,
    KeyCreateIn,
    KeyList,
    KeyOut,
    KeyRegenerateIn,
)

UI_MODULE = ui_module("music-admin", label="Music clients", group="admin", icon="key", order=47)
router = APIRouter(prefix="/v1/music/admin", tags=["music"])


def _music_error(exc: MusicError) -> HTTPException:
    return HTTPException(exc.status, detail={"code": exc.code, "message": exc.message})


def client_out(c: MusicClient) -> ClientOut:
    return ClientOut(
        id=c.id,
        slug=c.slug,
        name=c.name,
        scopes=sorted(c.scopes),
        rate_limit_per_minute=c.rate_limit_per_minute,
        max_active_renders=c.max_active_renders,
        active=c.active,
        created_at=c.created_at,
        updated_at=c.updated_at,
    )


def key_out(k: MusicApiKey) -> KeyOut:
    return KeyOut(
        id=k.id,
        client_id=k.client_id,
        name=k.name,
        prefix=k.prefix,
        scopes=sorted(k.scopes),
        expires_at=k.expires_at,
        revoked_at=k.revoked_at,
        last_used_at=k.last_used_at,
        created_at=k.created_at,
        active=music_auth.key_is_active(k),
    )


async def _client(db: AsyncSession, client_id: uuid.UUID) -> MusicClient:
    client = await db.get(MusicClient, client_id)
    if client is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such client"})
    return client


@router.get("/clients", response_model=ClientList)
async def list_clients(current: AdminRequired, db: DbSession) -> ClientList:
    rows = (await db.scalars(select(MusicClient).order_by(MusicClient.slug))).all()
    return ClientList(items=[client_out(c) for c in rows])


@router.post("/clients", response_model=ClientOut, status_code=status.HTTP_201_CREATED)
async def create_client(
    body: ClientCreateIn, request: Request, current: AdminRequired, db: DbSession
) -> ClientOut:
    try:
        client = await music_auth.create_client(db, body, current.user.id)
    except MusicError as exc:
        raise _music_error(exc) from exc
    music_auth.audit(
        db,
        request,
        None,
        "music_client_created",
        actor_user_id=current.user.id,
        client=client.slug,
        client_id=client.id,
        scopes=sorted(client.scopes),
    )
    await db.commit()
    return client_out(client)


@router.patch("/clients/{client_id}", response_model=ClientOut)
async def update_client(
    client_id: uuid.UUID,
    body: ClientUpdateIn,
    request: Request,
    current: AdminRequired,
    db: DbSession,
) -> ClientOut:
    client = await _client(db, client_id)
    client = await music_auth.update_client(db, client, body)
    music_auth.audit(
        db,
        request,
        None,
        "music_client_updated",
        actor_user_id=current.user.id,
        client=client.slug,
        client_id=client.id,
        changed=sorted(body.model_dump(exclude_unset=True)),
    )
    await db.commit()
    return client_out(client)


@router.get("/clients/{client_id}/keys", response_model=KeyList)
async def list_keys(
    client_id: uuid.UUID,
    current: AdminRequired,
    db: DbSession,
    active: bool | None = Query(default=None, description="true: only usable keys"),
) -> KeyList:
    await _client(db, client_id)
    q = select(MusicApiKey).where(MusicApiKey.client_id == client_id)
    if active:
        now = datetime.now(UTC)
        q = q.where(
            MusicApiKey.revoked_at.is_(None),
            (MusicApiKey.expires_at.is_(None)) | (MusicApiKey.expires_at > now),
        )
    rows = (await db.scalars(q.order_by(MusicApiKey.created_at.desc()))).all()
    return KeyList(items=[key_out(k) for k in rows])


async def _key(db: AsyncSession, client: MusicClient, key_id: uuid.UUID) -> MusicApiKey:
    key = await db.get(MusicApiKey, key_id)
    if key is None or key.client_id != client.id:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such key"})
    return key


@router.post(
    "/clients/{client_id}/keys",
    response_model=KeyCreatedOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_key(
    client_id: uuid.UUID,
    body: KeyCreateIn,
    request: Request,
    response: Response,
    current: AdminRequired,
    db: DbSession,
) -> KeyCreatedOut:
    """The plaintext key is in this response only; store it in the client's secret store."""
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    client = await _client(db, client_id)
    try:
        key, plaintext = await music_auth.create_key(db, client, body, current.user.id)
    except MusicError as exc:
        raise _music_error(exc) from exc
    music_auth.audit(
        db,
        request,
        None,
        "music_key_created",
        actor_user_id=current.user.id,
        client=client.slug,
        client_id=client.id,
        key_id=key.id,
        key_prefix=key.prefix,
        scopes=sorted(key.scopes),
        expires_at=key.expires_at,
    )
    await db.commit()
    return KeyCreatedOut(key=key_out(key), api_key=plaintext)


@router.delete("/clients/{client_id}/keys/{key_id}", response_model=KeyOut)
async def revoke_key(
    client_id: uuid.UUID,
    key_id: uuid.UUID,
    request: Request,
    current: AdminRequired,
    db: DbSession,
) -> KeyOut:
    client = await _client(db, client_id)
    key = await music_auth.revoke_key(db, await _key(db, client, key_id))
    music_auth.audit(
        db,
        request,
        None,
        "music_key_revoked",
        actor_user_id=current.user.id,
        client=client.slug,
        client_id=client.id,
        key_id=key.id,
        key_prefix=key.prefix,
    )
    await db.commit()
    return key_out(key)


@router.post(
    "/clients/{client_id}/keys/{key_id}/regenerate",
    response_model=KeyCreatedOut,
    status_code=status.HTTP_201_CREATED,
)
async def regenerate_key(
    client_id: uuid.UUID,
    key_id: uuid.UUID,
    request: Request,
    response: Response,
    current: AdminRequired,
    db: DbSession,
    body: KeyRegenerateIn | None = None,
) -> KeyCreatedOut:
    """A replacement key (plaintext in this response only); the old key stops working now."""
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    client = await _client(db, client_id)
    old = await _key(db, client, key_id)
    try:
        key, plaintext = await music_auth.regenerate_key(
            db, client, old, body or KeyRegenerateIn(), current.user.id
        )
    except MusicError as exc:
        raise _music_error(exc) from exc
    music_auth.audit(
        db,
        request,
        None,
        "music_key_regenerated",
        actor_user_id=current.user.id,
        client=client.slug,
        client_id=client.id,
        key_id=key.id,
        key_prefix=key.prefix,
        replaced_key_id=old.id,
        replaced_key_prefix=old.prefix,
        scopes=sorted(key.scopes),
        expires_at=key.expires_at,
    )
    await db.commit()
    return KeyCreatedOut(key=key_out(key), api_key=plaintext)
