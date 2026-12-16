"""Central orchestrator identity routes (docs/41-identity-contract.md).

    GET  /api/v1/orchestrator/jwks            public: Ed25519 public keys (no private material)
    POST /api/v1/orchestrator/tokens            signed-in user + CSRF: mint an access token
    POST /api/v1/orchestrator/tokens/revoke   revoke one token (admin) or a subject's tokens
    GET  /api/v1/orchestrator/whoami           any valid Aureon token for audience `aureon`

A user's token is minted for the user's own identity (`sub` = `user:<uuid>`) and can carry only
the scopes the user's role allows (app/orchestrator/scopes.py). The signed-in session is still
the only way a user gets a token; no password or second login is added.

All endpoints answer 503 while ORCH_SIGNING_KEY is unset. Writes are audited without the token.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.api.ui import ui_module
from app.auth.deps import CsrfProtected, Current, DbSession
from app.models.agents import AgentRun
from app.orchestrator import tokens
from app.orchestrator.identity import Identity, verify_bearer
from app.orchestrator.registry import CentralRegistry, Manifest
from app.orchestrator.revocation import MAX_TOKEN_LIFETIME_SECONDS
from app.orchestrator.scopes import scopes_for_role
from app.services import audit
from app.services.audit import ClientInfo

# Machine and identity routes: the safety floor in app/api/ui.py keeps them off the UI.
UI_MODULE = ui_module("orchestrator", label="Orchestrator", group="ai", icon="cpu", order=48)
router = APIRouter(prefix="/v1/orchestrator", tags=["orchestrator"])
SUBJECT_PREFIX = "user:"


def _identity_or_503(request: Request) -> Identity:
    identity: Identity | None = getattr(request.app.state, "identity", None)
    if identity is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "orchestrator identity is off")
    return identity


IdentityDep = Annotated[Identity, Depends(_identity_or_503)]


class TokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    audience: str = Field(min_length=1, max_length=32)
    scopes: list[str] = Field(min_length=1, max_length=16)
    ttl_seconds: int | None = Field(default=None, ge=60, le=MAX_TOKEN_LIFETIME_SECONDS)
    device_id: str | None = Field(default=None, min_length=1, max_length=64)


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "Bearer"  # noqa: S105 - OAuth field name, not a credential
    expires_in: int
    audience: str
    scope: str
    jti: str


class RevokeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    jti: str | None = Field(default=None, min_length=1, max_length=64)
    subject: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def _exactly_one(self) -> RevokeRequest:
        if (self.jti is None) == (self.subject is None):
            raise ValueError("give exactly one of jti or subject")
        return self


def _token_error(exc: tokens.TokenError) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail={"code": exc.code})


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


@router.get("/jwks")
async def jwks(request: Request, response: Response) -> dict[str, Any]:
    """Public keys for verifiers. Empty while the identity is off, never a private key."""
    identity: Identity | None = getattr(request.app.state, "identity", None)
    response.headers["Cache-Control"] = "public, max-age=300"
    if identity is None:
        return {"keys": []}
    return identity.jwks


@router.post("/tokens", response_model=TokenOut, status_code=status.HTTP_201_CREATED)
async def mint_token(
    body: TokenRequest,
    request: Request,
    response: Response,
    current: CsrfProtected,
    db: DbSession,
    identity: IdentityDep,
) -> TokenOut:
    _no_store(response)
    user = current.user
    allowed = scopes_for_role(user.role.name)
    refused = sorted(set(body.scopes) - allowed)
    if refused:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, detail={"code": "scope_not_allowed", "scopes": refused}
        )
    ttl = body.ttl_seconds or identity.ttl_seconds
    try:
        token, principal = tokens.issue(
            identity.signing,
            issuer=identity.issuer,
            subject=f"{SUBJECT_PREFIX}{user.id}",
            audience=body.audience,
            scopes=body.scopes,
            ttl_seconds=ttl,
            device_id=body.device_id,
            session_id=str(current.session.id),
        )
    except tokens.TokenError as exc:
        raise _token_error(exc) from exc
    audit.record(
        db,
        "orchestrator_token_issued",
        ClientInfo.from_request(request),
        actor_user_id=user.id,
        details={
            "jti": principal.jti,
            "audience": principal.audience,
            "scope": sorted(principal.scopes),
            "expires_at": principal.expires_at,
            "device_id": principal.device_id,
        },
    )
    await db.commit()
    return TokenOut(
        access_token=token,
        expires_in=ttl,
        audience=principal.audience,
        scope=" ".join(sorted(principal.scopes)),
        jti=principal.jti,
    )


@router.post("/tokens/revoke", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_token(
    body: RevokeRequest,
    request: Request,
    current: CsrfProtected,
    db: DbSession,
    identity: IdentityDep,
) -> Response:
    user = current.user
    is_admin = user.role.name == "admin"
    now = int(time.time())
    if body.jti is not None:
        if not is_admin:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "admin role required to revoke a jti")
        await identity.revocations.revoke_token(
            body.jti, now + MAX_TOKEN_LIFETIME_SECONDS + identity.leeway_seconds
        )
        target = {"jti": body.jti}
    else:
        assert body.subject is not None
        if not is_admin and body.subject != f"{SUBJECT_PREFIX}{user.id}":
            raise HTTPException(status.HTTP_403_FORBIDDEN, "may only revoke your own tokens")
        await identity.revocations.revoke_subject(body.subject, now)
        target = {"subject": body.subject}
    audit.record(
        db,
        "orchestrator_token_revoked",
        ClientInfo.from_request(request),
        actor_user_id=user.id,
        details=target,
    )
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/whoami")
async def whoami(
    request: Request,
    response: Response,
    identity: IdentityDep,
    authorization: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    """Echo the verified principal of a bearer token. Used by clients to check a token works."""
    _no_store(response)
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "bearer token required")
    try:
        principal = await verify_bearer(identity, token.strip(), audience="aureon")
    except tokens.TokenError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail={"code": exc.code}) from exc
    return {
        "subject": principal.subject,
        "audience": principal.audience,
        "scope": sorted(principal.scopes),
        "expires_at": principal.expires_at,
        "device_id": principal.device_id,
    }


# --- agent registry (docs/42) -----------------------------------------------------------------


def _registry_or_503(request: Request) -> CentralRegistry:
    registry: CentralRegistry | None = getattr(request.app.state, "orch_registry", None)
    if registry is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "agent registry is not ready")
    return registry


RegistryDep = Annotated[CentralRegistry, Depends(_registry_or_503)]


def _manifest_out(m: Manifest, *, admin: bool) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": m.id,
        "name": m.name,
        "description": m.description,
        "version": m.version,
        "capabilities": list(m.capabilities),
        "actions": list(m.actions),
        "required_scopes": list(m.required_scopes),
        "required_role": m.required_role,
        "adapter": m.adapter,
        "auth": m.auth,
        "audience": m.audience,
        "constraints": m.constraints.model_dump(),
        "enabled": m.enabled,
        "builtin": m.builtin,
        "internal_ids": list(m.internal_ids),
        # The address of a service is operational detail: admins only.
        "endpoint": m.endpoint if admin else None,
    }
    return out


def _health_out(report: Any) -> dict[str, Any]:
    return {
        "status": report.status,
        "checked_at": report.checked_at.isoformat(),
        "latency_ms": report.latency_ms,
        "detail": report.detail,
        "members": [{"id": mid, "status": st} for mid, st in report.members],
    }


async def _runs_last_day(db: Any, ids: list[str]) -> dict[str, dict[str, int]]:
    """Run counts in the last 24 h per internal agent. Counts only; no run content."""
    if not ids:
        return {}
    from sqlalchemy import func, select

    since = datetime.now(UTC) - timedelta(days=1)
    rows = await db.execute(
        select(AgentRun.agent_id, AgentRun.status, func.count())
        .where(AgentRun.agent_id.in_(ids), AgentRun.started_at >= since)
        .group_by(AgentRun.agent_id, AgentRun.status)
    )
    usage: dict[str, dict[str, int]] = {}
    for agent_id, status_name, count in rows.all():
        bucket = usage.setdefault(agent_id, {"runs_24h": 0, "failed_24h": 0})
        bucket["runs_24h"] += int(count)
        if status_name == "failed":
            bucket["failed_24h"] += int(count)
    return usage


@router.get("/agents")
async def list_agents(
    request: Request,
    response: Response,
    current: Current,
    db: DbSession,
    registry: RegistryDep,
) -> dict[str, Any]:
    """Every registered agent with its health and 24-hour run counts. Read-only."""
    _no_store(response)
    admin = current.user.role.name == "admin"
    manifests = registry.list()
    reports = await asyncio.gather(*(registry.health(m.id) for m in manifests))
    usage = await _runs_last_day(db, [m.id for m in manifests if m.adapter == "internal"])
    items = []
    for m, report in zip(manifests, reports, strict=True):
        item = _manifest_out(m, admin=admin)
        item["health"] = _health_out(report)
        item["resource_usage"] = usage.get(m.id) if m.adapter == "internal" else None
        items.append(item)
    return {"items": items, "generated_at": datetime.now(UTC).isoformat()}


@router.get("/agents/{agent_id}")
async def get_agent(
    agent_id: str,
    request: Request,
    response: Response,
    current: Current,
    db: DbSession,
    registry: RegistryDep,
) -> dict[str, Any]:
    _no_store(response)
    manifest = registry.get(agent_id)
    if manifest is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    admin = current.user.role.name == "admin"
    report = await registry.health(agent_id)
    item = _manifest_out(manifest, admin=admin)
    item["health"] = _health_out(report)
    usage = await _runs_last_day(db, [agent_id] if manifest.adapter == "internal" else [])
    item["resource_usage"] = usage.get(agent_id)
    return item


@router.get("/agents/{agent_id}/health")
async def agent_health(
    agent_id: str,
    response: Response,
    current: Current,
    registry: RegistryDep,
    fresh: bool = False,
) -> dict[str, Any]:
    """Health only. `fresh=true` bypasses the 15-second cache."""
    _no_store(response)
    if registry.get(agent_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    return _health_out(await registry.health(agent_id, fresh=fresh)) | {"agent_id": agent_id}
