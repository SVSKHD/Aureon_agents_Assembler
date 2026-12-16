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
import hashlib
import json
import time
import uuid
from collections.abc import Awaitable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.exc import IntegrityError

from app.api.ui import ui_module
from app.auth.deps import AdminRequired, CsrfProtected, Current, DbSession
from app.models.agents import AgentRun
from app.models.orch import OrchEvent, OrchStep, OrchTask
from app.orchestrator import task_store, tokens
from app.orchestrator.freefall.client import EVENT_SCHEMA, FreefallClient, FreefallError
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


# --- Freefall (docs/43): admin-only relay of the Freefall adapter ------------------------------


def _freefall_or_503(request: Request) -> FreefallClient:
    client: FreefallClient | None = getattr(request.app.state, "freefall", None)
    if client is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "freefall adapter is off (set FREEFALL_BASE_URL and ORCH_SIGNING_KEY)",
        )
    return client


FreefallDep = Annotated[FreefallClient, Depends(_freefall_or_503)]
FF_UPSTREAM_STATUS = {"unreachable": 502, "timeout": 504, "bad_response": 502, "invalid_id": 422}


async def _relay[T](call: Awaitable[T]) -> T:
    """Await a Freefall call and turn its failures into honest HTTP answers. Never the URL."""
    try:
        return await call
    except FreefallError as exc:
        if exc.status is not None and 400 <= exc.status < 500:
            raise HTTPException(
                exc.status, detail={"code": exc.code, "message": exc.message}
            ) from exc
        code = FF_UPSTREAM_STATUS.get(exc.code, 502)
        raise HTTPException(code, detail={"code": exc.code}) from exc


def _audit_ff(db: Any, request: Request, admin: Any, event: str, details: dict[str, Any]) -> None:
    audit.record(
        db,
        event,
        ClientInfo.from_request(request),
        actor_user_id=admin.user.id,
        details=details,
    )


class FfPairing(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pairing_code: str = Field(min_length=4, max_length=64)


class FfSession(BaseModel):
    model_config = ConfigDict(extra="forbid")
    device_id: str = Field(min_length=1, max_length=64)
    mode: Literal["observe", "control", "background"]


class FfAuthorize(BaseModel):
    model_config = ConfigDict(extra="forbid")
    duration_seconds: int = Field(ge=60, le=3600)
    scopes: list[Literal["observe", "control", "background"]] = Field(min_length=1, max_length=3)


class FfStop(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(default="stopped by an admin", max_length=200)


class FfTask(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(min_length=1, max_length=64)
    instruction: str = Field(min_length=1, max_length=2000)
    background: bool = False


class FfEmergencyStop(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_ids: list[str] = Field(min_length=1, max_length=50)
    reason: str = Field(default="emergency stop", max_length=200)


@router.get("/freefall/health")
async def ff_health(_: AdminRequired, adapter: FreefallDep) -> dict[str, Any]:
    return await _relay(adapter.health())


@router.get("/freefall/capabilities")
async def ff_capabilities(admin: AdminRequired, adapter: FreefallDep) -> dict[str, Any]:
    return await _relay(adapter.capabilities(on_behalf_of=str(admin.user.id)))


@router.get("/freefall/devices")
async def ff_devices(admin: AdminRequired, adapter: FreefallDep) -> dict[str, Any]:
    return await _relay(adapter.list_devices(on_behalf_of=str(admin.user.id)))


@router.post("/freefall/devices/pairing/approve")
async def ff_approve(
    body: FfPairing,
    request: Request,
    admin: AdminRequired,
    db: DbSession,
    adapter: FreefallDep,
) -> dict[str, Any]:
    out = await _relay(
        adapter.approve_pairing(
            body.pairing_code, user_id=str(admin.user.id), on_behalf_of=str(admin.user.id)
        )
    )
    _audit_ff(db, request, admin, "freefall_pairing_approved", {"device_id": out.get("id")})
    await db.commit()
    return out


@router.delete("/freefall/devices/{device_id}", status_code=204)
async def ff_revoke_device(
    device_id: str,
    request: Request,
    admin: AdminRequired,
    db: DbSession,
    adapter: FreefallDep,
) -> Response:
    await _relay(adapter.revoke_device(device_id, on_behalf_of=str(admin.user.id)))
    _audit_ff(db, request, admin, "freefall_device_revoked", {"device_id": device_id})
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/freefall/sessions", status_code=201)
async def ff_create_session(
    body: FfSession,
    request: Request,
    admin: AdminRequired,
    db: DbSession,
    adapter: FreefallDep,
) -> dict[str, Any]:
    out = await _relay(
        adapter.create_session(body.device_id, mode=body.mode, on_behalf_of=str(admin.user.id))
    )
    _audit_ff(
        db,
        request,
        admin,
        "freefall_session_created",
        {"device_id": body.device_id, "session_id": out.get("id"), "mode": body.mode},
    )
    await db.commit()
    return out


@router.get("/freefall/sessions/{session_id}")
async def ff_get_session(
    session_id: str, admin: AdminRequired, adapter: FreefallDep
) -> dict[str, Any]:
    return await _relay(adapter.get_session(session_id, on_behalf_of=str(admin.user.id)))


@router.post("/freefall/sessions/{session_id}/authorize")
async def ff_authorize(
    session_id: str,
    body: FfAuthorize,
    request: Request,
    admin: AdminRequired,
    db: DbSession,
    adapter: FreefallDep,
) -> dict[str, Any]:
    out = await _relay(
        adapter.authorize_session(
            session_id,
            duration_seconds=body.duration_seconds,
            scopes=list(body.scopes),
            on_behalf_of=str(admin.user.id),
        )
    )
    _audit_ff(
        db,
        request,
        admin,
        "freefall_session_authorized",
        {
            "session_id": session_id,
            "scopes": list(body.scopes),
            "duration_seconds": body.duration_seconds,
        },
    )
    await db.commit()
    return out


@router.post("/freefall/sessions/{session_id}/stop")
async def ff_stop_session(
    session_id: str,
    body: FfStop,
    request: Request,
    admin: AdminRequired,
    db: DbSession,
    adapter: FreefallDep,
) -> dict[str, Any]:
    out = await _relay(
        adapter.stop_session(session_id, reason=body.reason, on_behalf_of=str(admin.user.id))
    )
    _audit_ff(db, request, admin, "freefall_session_stopped", {"session_id": session_id})
    await db.commit()
    return out


@router.post("/freefall/tasks", status_code=201)
async def ff_submit_task(
    body: FfTask,
    request: Request,
    admin: AdminRequired,
    db: DbSession,
    adapter: FreefallDep,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)],
) -> dict[str, Any]:
    out = await _relay(
        adapter.submit_task(
            body.session_id,
            instruction=body.instruction,
            background=body.background,
            idempotency_key=idempotency_key,
            on_behalf_of=str(admin.user.id),
        )
    )
    # The instruction is the person's words: audited by length and digest, never by content.
    digest = hashlib.sha256(body.instruction.encode()).hexdigest()[:16]
    _audit_ff(
        db,
        request,
        admin,
        "freefall_task_submitted",
        {
            "session_id": body.session_id,
            "task_id": out.get("id"),
            "background": body.background,
            "instruction_sha256_16": digest,
        },
    )
    await db.commit()
    return out


@router.get("/freefall/tasks/{task_id}")
async def ff_get_task(task_id: str, admin: AdminRequired, adapter: FreefallDep) -> dict[str, Any]:
    return await _relay(adapter.get_task(task_id, on_behalf_of=str(admin.user.id)))


@router.post("/freefall/tasks/{task_id}/cancel")
async def ff_cancel_task(
    task_id: str,
    request: Request,
    admin: AdminRequired,
    db: DbSession,
    adapter: FreefallDep,
) -> dict[str, Any]:
    out = await _relay(adapter.cancel_task(task_id, on_behalf_of=str(admin.user.id)))
    _audit_ff(db, request, admin, "freefall_task_cancelled", {"task_id": task_id})
    await db.commit()
    return out


@router.get("/freefall/tasks/{task_id}/events")
async def ff_task_events(
    task_id: str, admin: AdminRequired, adapter: FreefallDep
) -> StreamingResponse:
    """Structured events as server-sent events. Each event is `aureon.freefall.event/v1`."""
    events = adapter.stream_task_events(task_id, on_behalf_of=str(admin.user.id))

    async def relay() -> Any:
        try:
            async for event in events:
                payload = json.dumps(event.as_dict(), separators=(",", ":"))
                yield f"id: {event.seq}\nevent: {event.type}\ndata: {payload}\n\n"
        except FreefallError as exc:
            payload = json.dumps({"schema": EVENT_SCHEMA, "error": exc.code})
            yield f"event: error\ndata: {payload}\n\n"

    return StreamingResponse(
        relay(), media_type="text/event-stream", headers={"Cache-Control": "no-store"}
    )


@router.post("/freefall/emergency-stop")
async def ff_emergency_stop(
    body: FfEmergencyStop,
    request: Request,
    admin: AdminRequired,
    db: DbSession,
    adapter: FreefallDep,
) -> dict[str, Any]:
    """Stop every listed session. One failure never stops the rest; each result is reported.

    Freefall's local safety controls still apply: a session it refuses stays refused here.
    """
    results: list[dict[str, Any]] = []
    for session_id in dict.fromkeys(body.session_ids):  # de-duplicated, order kept
        try:
            out = await adapter.stop_session(
                session_id, reason=body.reason, on_behalf_of=str(admin.user.id)
            )
            results.append({"session_id": session_id, "ok": True, "status": out.get("status")})
        except FreefallError as exc:
            results.append({"session_id": session_id, "ok": False, "code": exc.code})
    _audit_ff(
        db,
        request,
        admin,
        "freefall_emergency_stop",
        {
            "requested": len(results),
            "stopped": sum(r["ok"] for r in results),
            "failed": sum(not r["ok"] for r in results),
        },
    )
    await db.commit()
    return {"results": results}


@router.get("/freefall/screen")
async def ff_screen(_: AdminRequired) -> dict[str, Any]:
    """Screen observation is not in the proposed Freefall contract (docs/43), so it is refused
    explicitly instead of faked."""
    raise HTTPException(
        status.HTTP_501_NOT_IMPLEMENTED,
        detail={
            "code": "not_in_contract",
            "message": "Freefall does not expose screen observation yet",
        },
    )


# --- persistent task engine (docs/45) ------------------------------------------------------
# Owners see and change their own tasks. Admins see all. Anyone else gets 404, not 403, so the
# existence of another person's task is not revealed. Steps and events never carry tokens.


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _task_out(
    task: OrchTask,
    steps: list[OrchStep] | None = None,
    events: list[OrchEvent] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": str(task.id),
        "title": task.title,
        "status": task.status,
        "trigger": task.trigger,
        "run_at": _iso(task.run_at),
        "next_run_at": _iso(task.next_run_at),
        "paused": task.paused,
        "cancel_requested": task.cancel_requested,
        "created_at": _iso(task.created_at),
        "updated_at": _iso(task.updated_at),
        "finished_at": _iso(task.finished_at),
    }
    if steps is not None:
        out["steps"] = [
            {
                "id": str(s.id),
                "ordinal": s.ordinal,
                "name": s.name,
                "agent_id": s.agent_id,
                "action": s.action,
                "input": s.input,
                "status": s.status,
                "attempt": s.attempt,
                "max_attempts": s.max_attempts,
                "approval_required": s.approval_required,
                "approved": s.approved,
                "approval_request_id": str(s.approval_request_id)
                if s.approval_request_id
                else None,
                "error_code": s.error_code,
                "output": s.output,
                "started_at": _iso(s.started_at),
                "finished_at": _iso(s.finished_at),
            }
            for s in steps
        ]
    if events is not None:
        out["events"] = [
            {
                "id": e.id,
                "event": e.event,
                "actor": e.actor,
                "step_id": str(e.step_id) if e.step_id else None,
                "detail": e.detail,
                "created_at": _iso(e.created_at),
            }
            for e in events
        ]
    return out


async def _own_task(db: DbSession, current: Current, task_id: uuid.UUID) -> OrchTask:
    task = await task_store.get_task(db, task_id)
    is_admin = current.user.role.name == "admin"
    if task is None or (not is_admin and task.owner_user_id != current.user.id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, {"code": "not_found"})
    return task


def _store_http(exc: task_store.TaskError) -> HTTPException:
    return HTTPException(exc.status, {"code": exc.code, "detail": exc.message})


@router.post("/tasks")
async def create_task(
    body: task_store.TaskIn,
    request: Request,
    response: Response,
    current: CsrfProtected,
    db: DbSession,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)],
) -> dict[str, Any]:
    """Create a task (202-style: it runs later, in the worker). Replaying the same key with
    the same body returns the existing task (200); a new task is 201."""
    _no_store(response)
    settings = request.app.state.settings
    scopes = scopes_for_role(current.user.role.name)
    try:
        task, created = await task_store.create_task(
            db,
            owner_user_id=current.user.id,
            actor=f"user:{current.user.id}",
            body=body,
            idempotency_key=idempotency_key,
            scopes=scopes,
            settings=settings,
        )
    except task_store.TaskError as exc:
        await db.rollback()
        raise _store_http(exc) from exc
    except IntegrityError as exc:
        # Two identical requests raced past the lookup: the unique key decides.
        await db.rollback()
        raise HTTPException(409, {"code": "idempotency_conflict"}) from exc
    if created:
        audit.record(
            db,
            "orch_task_created",
            ClientInfo.from_request(request),
            actor_user_id=current.user.id,
            details={"task_id": str(task.id), "steps": len(body.steps), "trigger": body.trigger},
        )
    await db.commit()
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    steps = await task_store.list_steps(db, task.id)
    return _task_out(task, steps)


@router.get("/tasks")
async def list_tasks(
    response: Response,
    current: Current,
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    all_owners: Annotated[bool, Query(alias="all")] = False,
) -> dict[str, Any]:
    _no_store(response)
    admin = current.user.role.name == "admin"
    owner = None if (admin and all_owners) else current.user.id
    tasks = await task_store.list_tasks(db, owner_user_id=owner, limit=limit)
    return {"tasks": [_task_out(t) for t in tasks]}


@router.get("/tasks/{task_id}")
async def get_task(
    task_id: uuid.UUID, response: Response, current: Current, db: DbSession
) -> dict[str, Any]:
    _no_store(response)
    task = await _own_task(db, current, task_id)
    steps = await task_store.list_steps(db, task.id)
    events = await task_store.list_events(db, task.id)
    return _task_out(task, steps, events)


async def _task_control(
    task_id: uuid.UUID,
    request: Request,
    current: CsrfProtected,
    db: DbSession,
    action: str,
) -> dict[str, Any]:
    task = await _own_task(db, current, task_id)
    actor = f"user:{current.user.id}"
    try:
        if action == "cancel":
            task = await task_store.cancel_task(db, task.id, actor=actor)
        elif action == "pause":
            task = await task_store.pause_task(db, task.id, actor=actor)
        else:
            task = await task_store.resume_task(db, task.id, actor=actor)
    except task_store.TaskError as exc:
        await db.rollback()
        raise _store_http(exc) from exc
    audit.record(
        db,
        f"orch_task_{action}",
        ClientInfo.from_request(request),
        actor_user_id=current.user.id,
        details={"task_id": str(task.id)},
    )
    await db.commit()
    steps = await task_store.list_steps(db, task.id)
    return _task_out(task, steps)


@router.post("/tasks/{task_id}/cancel")
async def cancel_task(
    task_id: uuid.UUID, request: Request, current: CsrfProtected, db: DbSession
) -> dict[str, Any]:
    return await _task_control(task_id, request, current, db, "cancel")


@router.post("/tasks/{task_id}/pause")
async def pause_task(
    task_id: uuid.UUID, request: Request, current: CsrfProtected, db: DbSession
) -> dict[str, Any]:
    return await _task_control(task_id, request, current, db, "pause")


@router.post("/tasks/{task_id}/resume")
async def resume_task(
    task_id: uuid.UUID, request: Request, current: CsrfProtected, db: DbSession
) -> dict[str, Any]:
    return await _task_control(task_id, request, current, db, "resume")
