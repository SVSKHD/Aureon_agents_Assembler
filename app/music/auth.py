"""Authentication of the music machine API (/api/v1/music, docs/46-music.md).

Callers are external applications (Aquakart, ...) holding a scoped API key, or an Aureon
orchestrator token (audience "aureon") that carries music:* scopes.

    API key:  amk_<8 lowercase alnum>_<43 url-safe chars>   (256 bits from secrets.token_urlsafe)

Safety rules:
- The key itself is never stored or logged: the table keeps SHA-256(key) and the public
  prefix ("amk_" + 8 chars), which is what lists, logs and audit rows show.
- Every refusal is the same generic 401 ("invalid or expired API key"): a caller never learns
  whether a key exists, was revoked, expired, or belongs to a disabled client.
- Failed attempts are counted per client IP; past MUSIC_FAILED_AUTH_PER_MINUTE the caller
  gets 429 before any credential is looked at.
- A key's effective scopes are its own scopes intersected with its client's current scopes,
  so narrowing a client narrows every key at once.
- Every authenticated caller is rate limited per client (Redis, fixed one-minute window).
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
import uuid
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.trading.ratelimit import BrokerRateLimiter, RateLimitExceeded, Window
from app.auth.deps import DbSession, SettingsDep
from app.core.config import Settings
from app.core.logging import get_logger
from app.models.music import MusicApiKey, MusicClient
from app.music.contracts import MusicError, Viewer
from app.music.scopes import ALL_SCOPES
from app.orchestrator import tokens
from app.orchestrator.identity import Identity, verify_bearer
from app.schemas.music import ClientCreateIn, ClientUpdateIn, KeyCreateIn, KeyRegenerateIn
from app.services.audit import ClientInfo, record

log = get_logger(__name__)

KEY_PREFIX = "amk_"
PREFIX_CHARS = 8
_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"
KEY_RE = re.compile(r"^amk_[a-z0-9]{8}_[A-Za-z0-9_-]{43}$")
LAST_USED_EVERY = timedelta(minutes=1)
ORCH_AUDIENCE = "aureon"
ORCH_SUBJECT_PREFIX = "user:"
INVALID = "invalid or expired API key"


# --- keys ----------------------------------------------------------------------------------


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def generate_key() -> tuple[str, str, str]:
    """(full key, public prefix, sha256 hex). The full key is shown to the admin once."""
    public = KEY_PREFIX + "".join(secrets.choice(_ALPHABET) for _ in range(PREFIX_CHARS))
    full = f"{public}_{secrets.token_urlsafe(32)}"
    return full, public, hash_key(full)


def effective_scopes(key_scopes: list[str], client_scopes: list[str]) -> frozenset[str]:
    """What a key may do now: its own scopes, limited by its client's, limited to known ones."""
    return frozenset(key_scopes) & frozenset(client_scopes) & ALL_SCOPES


# --- errors and limiters -------------------------------------------------------------------


def _err(code: int, key: str, message: str, headers: dict[str, str] | None = None) -> HTTPException:
    return HTTPException(code, detail={"code": key, "message": message}, headers=headers)


def _unauthorized() -> HTTPException:
    return _err(401, "unauthorized", INVALID, {"WWW-Authenticate": "Bearer"})


def _retry_after(wait_s: float) -> dict[str, str]:
    return {"Retry-After": str(max(1, int(wait_s + 0.999)))}


def _ip_bucket(request: Request) -> str:
    ip = ClientInfo.from_request(request).ip or "unknown"
    return hashlib.sha256(ip.encode()).hexdigest()[:24]


def _failed_limiter(request: Request, settings: Settings) -> BrokerRateLimiter:
    return BrokerRateLimiter(
        request.app.state.redis,
        "ratelimit:music:authfail",
        {_ip_bucket(request): [Window(60, settings.MUSIC_FAILED_AUTH_PER_MINUTE)]},
    )


async def _refuse_if_blocked(request: Request, settings: Settings) -> None:
    """429 when this IP already spent its failed-auth allowance (checked, not counted)."""
    limiter = _failed_limiter(request, settings)
    bucket = _ip_bucket(request)
    keys, _ = limiter._keys(bucket, time.time())
    try:
        raw = await limiter.redis.get(keys[0])
        ttl_ms = await limiter.redis.pttl(keys[0]) if raw is not None else 0
    except Exception as exc:  # Redis down: the credential check below still applies
        log.warning("music_auth_limiter_unavailable", error=type(exc).__name__)
        return
    if raw is not None and int(raw) >= settings.MUSIC_FAILED_AUTH_PER_MINUTE:
        raise _err(
            429,
            "too_many_failed_attempts",
            "too many failed authentication attempts; retry later",
            _retry_after(max(ttl_ms, 1000) / 1000),
        )


async def _count_failure(request: Request, settings: Settings) -> None:
    limiter = _failed_limiter(request, settings)
    try:
        await limiter.acquire(_ip_bucket(request), max_wait=0)
    except RateLimitExceeded:
        pass  # already over: the next request is refused up front
    except Exception as exc:
        log.warning("music_auth_limiter_unavailable", error=type(exc).__name__)


async def _client_rate_limit(
    request: Request, settings: Settings, bucket: str, per_minute: int | None
) -> None:
    limiter = BrokerRateLimiter(
        request.app.state.redis,
        "ratelimit:music",
        {bucket: [Window(60, per_minute or settings.MUSIC_RATE_PER_MINUTE)]},
    )
    try:
        await limiter.acquire(bucket, max_wait=0)
    except RateLimitExceeded as exc:
        raise _err(
            429, "rate_limited", "too many requests for this client", _retry_after(exc.wait_s)
        ) from exc
    except Exception as exc:  # Redis down: serve rather than fail; render queues have own caps
        log.warning("music_rate_limit_unavailable", error=type(exc).__name__)


# --- credential checks ---------------------------------------------------------------------


async def _viewer_from_key(
    db: AsyncSession, token: str, now: datetime
) -> tuple[Viewer, MusicClient, MusicApiKey] | None:
    if not KEY_RE.match(token):
        return None
    digest = hash_key(token)
    row = (
        await db.execute(
            select(MusicApiKey, MusicClient)
            .join(MusicClient, MusicClient.id == MusicApiKey.client_id)
            .where(MusicApiKey.key_hash == digest)
        )
    ).first()
    if row is None:
        return None
    key, client = row
    if not hmac.compare_digest(key.key_hash, digest):
        return None
    if key.revoked_at is not None or (key.expires_at is not None and key.expires_at <= now):
        return None
    if not client.active:
        return None
    scopes = effective_scopes(key.scopes, client.scopes)
    if not scopes:
        return None
    return Viewer(client_id=client.id, client_slug=client.slug, scopes=scopes), client, key


async def _touch_key(db: AsyncSession, key_id: uuid.UUID, now: datetime) -> None:
    """last_used_at, written at most once a minute per key (a cheap conditional UPDATE)."""
    cutoff = now - LAST_USED_EVERY
    await db.execute(
        update(MusicApiKey)
        .where(MusicApiKey.id == key_id)
        .where((MusicApiKey.last_used_at.is_(None)) | (MusicApiKey.last_used_at < cutoff))
        .values(last_used_at=now)
    )
    await db.commit()


def viewer_from_principal(principal: tokens.Principal) -> Viewer | None:
    """An orchestrator token counts only for its music:* scopes. music:admin needs a user."""
    scopes = frozenset(s for s in principal.scopes if s in ALL_SCOPES)
    if not scopes:
        return None
    user_id: uuid.UUID | None = None
    if principal.subject.startswith(ORCH_SUBJECT_PREFIX):
        try:
            user_id = uuid.UUID(principal.subject.removeprefix(ORCH_SUBJECT_PREFIX))
        except ValueError:
            user_id = None
    if "music:admin" in scopes and user_id is None:
        return None
    return Viewer(client_id=None, client_slug=None, scopes=scopes, user_id=user_id)


async def music_key(request: Request, settings: SettingsDep, db: DbSession) -> Viewer:
    """The music API's auth dependency (name pinned by tests/test_route_auth.py)."""
    if not settings.MUSIC_ENABLED:
        raise _err(503, "music_disabled", "the music service is off (MUSIC_ENABLED=false)")
    await _refuse_if_blocked(request, settings)
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    token = token.strip()
    now = datetime.now(UTC)
    viewer: Viewer | None = None
    bucket = ""
    per_minute: int | None = None
    key_prefix: str | None = None
    if scheme.lower() == "bearer" and token.startswith(KEY_PREFIX):
        found = await _viewer_from_key(db, token, now)
        if found is not None:
            viewer, client, key = found
            bucket, per_minute, key_prefix = (
                str(client.id),
                client.rate_limit_per_minute,
                key.prefix,
            )
            await _touch_key(db, key.id, now)
    elif scheme.lower() == "bearer" and token:
        identity: Identity | None = getattr(request.app.state, "identity", None)
        if identity is not None:
            try:
                principal = await verify_bearer(identity, token, ORCH_AUDIENCE)
            except tokens.TokenError:
                principal = None
            if principal is not None:
                viewer = viewer_from_principal(principal)
                bucket = "sub:" + hashlib.sha256(principal.subject.encode()).hexdigest()[:24]
    if viewer is None:
        await _count_failure(request, settings)
        raise _unauthorized()
    await _client_rate_limit(request, settings, bucket, per_minute)
    request.state.music_viewer = viewer
    request.state.music_key_prefix = key_prefix
    return viewer


def require(scope: str) -> Callable[..., Coroutine[Any, Any, Viewer]]:
    """`Depends(require("music:read"))`: music_key, then 403 unless the caller holds `scope`."""
    if scope not in ALL_SCOPES:
        raise ValueError(f"unknown music scope {scope!r}")

    async def music_scope(viewer: Annotated[Viewer, Depends(music_key)]) -> Viewer:
        if not viewer.has(scope):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "insufficient_scope",
                    "required": scope,
                    "message": f"this key lacks {scope}",
                },
            )
        return viewer

    music_scope.__name__ = f"music_scope_{scope.replace(':', '_')}"
    return music_scope


# --- audit ---------------------------------------------------------------------------------


def audit(
    db: AsyncSession,
    request: Request,
    viewer: Viewer | None,
    event_type: str,
    *,
    actor_user_id: uuid.UUID | None = None,
    **details: Any,
) -> None:
    """Add a `music_*` audit row to the current transaction (the caller commits). Details name
    the client slug and the key prefix, never the key."""
    if not event_type.startswith("music_"):
        raise ValueError("music audit events are prefixed music_")
    base: dict[str, Any] = {}
    if viewer is not None:
        base["client"] = viewer.client_slug
        base["client_id"] = str(viewer.client_id) if viewer.client_id else None
    prefix = getattr(request.state, "music_key_prefix", None)
    if prefix:
        base["key_prefix"] = prefix
    record(
        db,
        event_type,
        ClientInfo.from_request(request),
        actor_user_id=actor_user_id or (viewer.user_id if viewer else None),
        details={**base, **{k: _jsonable(v) for k, v in details.items()}},
    )


def _jsonable(v: Any) -> Any:
    if isinstance(v, uuid.UUID | datetime):
        return str(v)
    if isinstance(v, list | tuple | set | frozenset):
        return [_jsonable(x) for x in v]
    return v


# --- admin services (clients and keys) -----------------------------------------------------


async def create_client(
    db: AsyncSession, body: ClientCreateIn, user_id: uuid.UUID | None
) -> MusicClient:
    exists = await db.scalar(select(MusicClient.id).where(MusicClient.slug == body.slug))
    if exists is not None:
        raise MusicError("client_exists", f"a client with slug {body.slug!r} exists", 409)
    client = MusicClient(
        slug=body.slug,
        name=body.name,
        scopes=sorted(body.scopes),
        rate_limit_per_minute=body.rate_limit_per_minute,
        max_active_renders=body.max_active_renders,
        active=True,
        created_by=user_id,
    )
    db.add(client)
    await db.flush()
    await db.refresh(client)
    return client


async def update_client(db: AsyncSession, client: MusicClient, body: ClientUpdateIn) -> MusicClient:
    patch = body.model_dump(exclude_unset=True)
    for field in ("name", "scopes", "rate_limit_per_minute", "max_active_renders", "active"):
        if field in patch:
            if field in ("name", "scopes", "active") and patch[field] is None:
                continue  # these columns are NOT NULL: null means "unchanged"
            setattr(client, field, patch[field])
    client.updated_at = datetime.now(UTC)
    await db.flush()
    await db.refresh(client)
    return client


async def create_key(
    db: AsyncSession, client: MusicClient, body: KeyCreateIn, user_id: uuid.UUID | None
) -> tuple[MusicApiKey, str]:
    """A new key for `client`: (row, plaintext key). Scopes must be within the client's."""
    wanted = set(client.scopes) if body.scopes is None else set(body.scopes)
    unknown = sorted(wanted - ALL_SCOPES)
    if unknown:
        raise MusicError("unknown_scope", f"unknown scopes: {unknown}", 422)
    outside = sorted(wanted - set(client.scopes))
    if outside:
        raise MusicError("scope_not_allowed", f"not granted to this client: {outside}", 422)
    if not wanted:
        raise MusicError("no_scopes", "a key needs at least one scope", 422)
    full, prefix, digest = generate_key()
    expires = (
        datetime.now(UTC) + timedelta(days=body.expires_in_days)
        if body.expires_in_days is not None
        else None
    )
    key = MusicApiKey(
        client_id=client.id,
        name=body.name,
        prefix=prefix,
        key_hash=digest,
        scopes=sorted(wanted),
        expires_at=expires,
        created_by=user_id,
    )
    db.add(key)
    await db.flush()
    await db.refresh(key)
    return key, full


async def revoke_key(db: AsyncSession, key: MusicApiKey) -> MusicApiKey:
    if key.revoked_at is None:
        key.revoked_at = datetime.now(UTC)
        await db.flush()
    return key


def key_is_active(key: MusicApiKey, now: datetime | None = None) -> bool:
    now = now or datetime.now(UTC)
    return key.revoked_at is None and (key.expires_at is None or key.expires_at > now)


async def regenerate_key(
    db: AsyncSession,
    client: MusicClient,
    old: MusicApiKey,
    body: KeyRegenerateIn,
    user_id: uuid.UUID | None,
) -> tuple[MusicApiKey, str]:
    """Replace `old` with a new key of the same name and scopes, then revoke `old`.

    Scopes the client no longer holds are dropped (422 if none are left). The replacement
    lives `body.expires_in_days` from now, else as long as the old key was issued for.
    """
    if old.revoked_at is not None:
        raise MusicError("key_revoked", "a revoked key cannot be regenerated", 409)
    scopes = sorted(set(old.scopes) & set(client.scopes))
    if not scopes:
        raise MusicError("no_scopes", "the client no longer grants any of this key's scopes", 422)
    days = body.expires_in_days
    if days is None:
        days = 365
        if old.expires_at is not None:
            lived = (old.expires_at - old.created_at).days
            days = min(max(lived, 1), 3650)
    new, plaintext = await create_key(
        db, client, KeyCreateIn(name=old.name, scopes=scopes, expires_in_days=days), user_id
    )
    await revoke_key(db, old)
    return new, plaintext
