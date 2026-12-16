"""MOCK Freefall service, for development and contract tests only.

This is NOT Freefall. It implements the proposed API (docs/43) in memory so Aureon's adapter can
be built and tested before the real service exists. Every response that describes the service
says `"mock": true`. Nothing here is production connectivity, and nothing here should be deployed
as if it were.

What it enforces, the same way the real service must:

- every request carries an Aureon-issued token for audience `freefall`, verified with
  `app/orchestrator/tokens.verify` (signature, issuer, audience, expiry, revocation);
- each operation needs its scope (403 `insufficient_scope` otherwise);
- every write is single-use per token `jti` (replay guard, 401 `replayed`);
- devices, sessions and tasks belong to the person who paired the device (403 `not_owner`);
- a device the local user has locked (`/mock/devices/{id}/local-lock`, test hooks only) refuses
  every new session, authorization and task with 423 `device_locked_locally`, and locking stops
  its sessions. The orchestrator cannot unlock a device; only the local hook can.

Run standalone (trusting the keys published by a running Aureon):

    python -m app.orchestrator.freefall.mock --issuer https://aureon.example/api/v1/orchestrator \
        --jwks-url https://aureon.example/api/v1/orchestrator/jwks --port 8099 --test-hooks
"""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import time
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx
import uvicorn
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from app.orchestrator import tokens
from app.orchestrator.revocation import MemoryRevocationStore, RevocationStore

MOCK_VERSION = "mock-0.1.0"
SESSION_MODES = ("observe", "control", "background")
SESSION_SCOPES = ("observe", "control", "background")
PAIRING_TTL_SECONDS = 600
MAX_AUTHORIZE_SECONDS = 3600
MIN_AUTHORIZE_SECONDS = 60
# What this mock implements. Screen observation is NOT in the proposed contract, so it is listed
# as unsupported rather than faked.
CAPABILITIES = (
    "device.pair",
    "device.session",
    "device.revoke",
    "session.authorize",
    "task.submit",
    "task.cancel",
    "task.background",
    "task.events",
    "emergency_stop",
)
NOT_SUPPORTED = ("screen.observe",)


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str = "") -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message


class PairingBody(BaseModel):
    pairing_code: str = Field(min_length=4, max_length=64)
    user_id: str = Field(min_length=1, max_length=64)


class DeviceSessionBody(BaseModel):
    device_id: str = Field(min_length=1, max_length=64)
    mode: str = Field(pattern="^(observe|control|background)$")


class AuthorizeBody(BaseModel):
    duration_seconds: int = Field(ge=MIN_AUTHORIZE_SECONDS, le=MAX_AUTHORIZE_SECONDS)
    scopes: list[str] = Field(min_length=1, max_length=3)


class StopBody(BaseModel):
    reason: str = Field(default="stopped", max_length=200)


class TaskBody(BaseModel):
    session_id: str = Field(min_length=1, max_length=64)
    instruction: str = Field(min_length=1, max_length=2000)
    background: bool = False


class LockBody(BaseModel):
    locked: bool


class PairingHookBody(BaseModel):
    user_id: str = Field(min_length=1, max_length=64)
    device_name: str = Field(default="office-pc", max_length=80)


@dataclass
class _State:
    devices: dict[str, dict[str, Any]] = field(default_factory=dict)
    pairings: dict[str, dict[str, Any]] = field(default_factory=dict)
    sessions: dict[str, dict[str, Any]] = field(default_factory=dict)
    tasks: dict[str, dict[str, Any]] = field(default_factory=dict)
    events: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    idempotent: dict[tuple[str, str], str] = field(default_factory=dict)


def _now() -> float:
    return time.time()


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def create_mock_app(
    *,
    issuer: str,
    keys: Mapping[str, Ed25519PublicKey] | Callable[[], Mapping[str, Ed25519PublicKey]],
    test_hooks: bool = False,
    audience: str = "freefall",
    revocations: RevocationStore | None = None,
) -> FastAPI:
    """Build the mock. `keys` may be a mapping or a callable that returns the current keys.

    `revocations` is the store consulted for revoked tokens. Pass the store Aureon writes to
    (the same Redis, in a shared deployment) for revocation to take effect at once. Without it,
    a revoked token keeps working here until it expires (at most 120 seconds)."""
    state = _State()
    revocations = revocations if revocations is not None else MemoryRevocationStore()
    replay = MemoryRevocationStore()  # consume_once is the replay guard
    app = FastAPI(
        title="Freefall MOCK (not production)",
        version=MOCK_VERSION,
        description="Development mock of the proposed Freefall API. Not Freefall.",
    )
    app.state.mock = state

    def trusted() -> Mapping[str, Ed25519PublicKey]:
        return keys() if callable(keys) else keys

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status,
            content={"error": {"code": exc.code, "message": exc.message}, "mock": True},
        )

    async def auth(request: Request, scope: str | None, *, write: bool) -> tokens.Principal | None:
        if scope is None:
            return None
        header = request.headers.get("authorization", "")
        scheme, _, raw = header.partition(" ")
        if scheme.lower() != "bearer" or not raw:
            raise ApiError(401, "unauthenticated", "bearer token required")
        try:
            principal = await tokens.verify(
                raw.strip(),
                keys=dict(trusted()),
                issuer=issuer,
                audience=audience,
                revocations=revocations,
            )
        except tokens.TokenError as exc:
            raise ApiError(401, exc.code) from exc
        if scope not in principal.scopes:
            raise ApiError(403, "insufficient_scope", f"needs {scope}")
        if write and not await replay.consume_once(
            "jti", principal.jti, max(1, principal.expires_at - int(_now()) + 60)
        ):
            raise ApiError(401, "replayed", "this token was already used for a write")
        return principal

    def owner_of(device_id: str) -> dict[str, Any]:
        device = state.devices.get(device_id)
        if device is None or device["status"] != "paired":
            raise ApiError(404, "not_found", "device not found")
        return device

    def check_owner(owner: str, principal: tokens.Principal | None) -> None:
        if principal is not None and principal.subject != owner:
            raise ApiError(403, "not_owner")

    def session_of(session_id: str) -> dict[str, Any]:
        session = state.sessions.get(session_id)
        if session is None:
            raise ApiError(404, "not_found", "session not found")
        return session

    def record(task_id: str, event_type: str, data: dict[str, Any] | None = None) -> None:
        log = state.events.setdefault(task_id, [])
        log.append(
            {"seq": len(log) + 1, "type": event_type, "data": data or {}, "at": _iso(_now())}
        )

    def stop_session_now(session: dict[str, Any], reason: str) -> None:
        session["status"] = "stopped"
        session["stop_reason"] = reason
        for task in state.tasks.values():
            if task["session_id"] == session["id"] and task["status"] == "running":
                task["status"] = "cancelled"
                record(task["id"], "cancelled", {"reason": reason})

    def locked(device: dict[str, Any]) -> None:
        if device["local_lock"]:
            raise ApiError(423, "device_locked_locally", "the local user locked this device")

    # --- health and discovery -----------------------------------------------------------------

    @app.get("/v1/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "service": "freefall", "mock": True, "version": MOCK_VERSION}

    @app.get("/v1/capabilities")
    async def capabilities(request: Request) -> dict[str, Any]:
        await auth(request, "freefall:read", write=False)
        return {
            "service": "freefall",
            "mock": True,
            "version": MOCK_VERSION,
            "capabilities": list(CAPABILITIES),
            "not_supported": list(NOT_SUPPORTED),
            "session_modes": list(SESSION_MODES),
        }

    # --- devices ------------------------------------------------------------------------------

    @app.get("/v1/devices")
    async def list_devices(request: Request) -> dict[str, Any]:
        principal = await auth(request, "freefall:read", write=False)
        owner = principal.subject if principal else None
        items = [
            {k: v for k, v in d.items() if k != "owner"}
            for d in state.devices.values()
            if d["status"] == "paired" and d["owner"] == owner
        ]
        return {"items": items, "mock": True}

    @app.post("/v1/devices/pairing/approve")
    async def approve_pairing(body: PairingBody, request: Request) -> dict[str, Any]:
        principal = await auth(request, "freefall:devices:manage", write=True)
        pairing = state.pairings.pop(body.pairing_code, None)  # single use
        if pairing is None or pairing["expires_at"] < _now():
            raise ApiError(404, "pairing_not_found", "unknown or expired pairing code")
        if principal is not None and (
            principal.subject != f"user:{body.user_id}" or pairing["user_id"] != body.user_id
        ):
            raise ApiError(403, "not_owner", "only the person who started pairing may approve")
        device_id = f"dev_{secrets.token_hex(6)}"
        state.devices[device_id] = {
            "id": device_id,
            "name": pairing["device_name"],
            "owner": f"user:{body.user_id}",
            "status": "paired",
            "local_lock": False,
            "paired_at": _iso(_now()),
        }
        return {k: v for k, v in state.devices[device_id].items() if k != "owner"}

    @app.delete("/v1/devices/{device_id}", status_code=204)
    async def revoke_device(device_id: str, request: Request) -> None:
        principal = await auth(request, "freefall:devices:manage", write=True)
        device = owner_of(device_id)
        check_owner(device["owner"], principal)
        device["status"] = "revoked"
        for session in list(state.sessions.values()):
            if session["device_id"] == device_id and session["status"] in ("created", "authorized"):
                stop_session_now(session, "device_revoked")

    # --- sessions -----------------------------------------------------------------------------

    @app.post("/v1/sessions", status_code=201)
    async def create_session(body: DeviceSessionBody, request: Request) -> dict[str, Any]:
        principal = await auth(request, "freefall:sessions:manage", write=True)
        device = owner_of(body.device_id)
        check_owner(device["owner"], principal)
        locked(device)
        session_id = f"ses_{secrets.token_hex(6)}"
        state.sessions[session_id] = {
            "id": session_id,
            "device_id": body.device_id,
            "owner": device["owner"],
            "mode": body.mode,
            "status": "created",
            "scopes": [],
            "expires_at": None,
            "created_at": _iso(_now()),
        }
        return _public_session(state.sessions[session_id])

    @app.get("/v1/sessions/{session_id}")
    async def get_session(session_id: str, request: Request) -> dict[str, Any]:
        principal = await auth(request, "freefall:read", write=False)
        session = session_of(session_id)
        check_owner(session["owner"], principal)
        if session["status"] == "authorized" and session["expires_at"] < _now():
            session["status"] = "expired"
        return _public_session(session)

    @app.post("/v1/sessions/{session_id}/authorize")
    async def authorize_session(
        session_id: str, body: AuthorizeBody, request: Request
    ) -> dict[str, Any]:
        principal = await auth(request, "freefall:sessions:manage", write=True)
        session = session_of(session_id)
        check_owner(session["owner"], principal)
        locked(state.devices[session["device_id"]])
        if session["status"] not in ("created", "authorized"):
            raise ApiError(409, "invalid_state", f"session is {session['status']}")
        bad = [s for s in body.scopes if s not in SESSION_SCOPES]
        if bad:
            raise ApiError(422, "unknown_session_scope", ",".join(bad))
        session["status"] = "authorized"
        session["scopes"] = sorted(set(body.scopes))
        session["expires_at"] = _now() + body.duration_seconds
        return _public_session(session)

    @app.post("/v1/sessions/{session_id}/stop")
    async def stop_session(session_id: str, body: StopBody, request: Request) -> dict[str, Any]:
        principal = await auth(request, "freefall:sessions:manage", write=True)
        session = session_of(session_id)
        check_owner(session["owner"], principal)
        if session["status"] != "stopped":
            stop_session_now(session, body.reason)
        return _public_session(session)

    # --- tasks --------------------------------------------------------------------------------

    @app.post("/v1/tasks", status_code=201)
    async def submit_task(
        body: TaskBody,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, Any]:
        principal = await auth(request, "freefall:tasks:manage", write=True)
        session = session_of(body.session_id)
        check_owner(session["owner"], principal)
        if idempotency_key:
            key = (session["id"], idempotency_key)
            if key in state.idempotent:
                return _public_task(state.tasks[state.idempotent[key]])
        locked(state.devices[session["device_id"]])
        if session["status"] != "authorized" or (session["expires_at"] or 0) < _now():
            raise ApiError(409, "session_not_authorized", "authorize the session first")
        if (
            body.background
            and "background" not in session["scopes"]
            and (session["mode"] != "background")
        ):
            raise ApiError(409, "mode_forbids_background", "session lacks the background scope")
        task_id = f"tsk_{secrets.token_hex(6)}"
        state.tasks[task_id] = {
            "id": task_id,
            "session_id": session["id"],
            "instruction": body.instruction,
            "background": body.background,
            "status": "running",
            "owner": session["owner"],
            "created_at": _iso(_now()),
        }
        state.events[task_id] = []
        record(task_id, "created", {"background": body.background})
        record(task_id, "started")
        if idempotency_key:
            state.idempotent[(session["id"], idempotency_key)] = task_id
        return _public_task(state.tasks[task_id])

    @app.get("/v1/tasks/{task_id}")
    async def get_task(task_id: str, request: Request) -> dict[str, Any]:
        principal = await auth(request, "freefall:read", write=False)
        task = _task_of(state, task_id)
        check_owner(task["owner"], principal)
        return _public_task(task)

    @app.post("/v1/tasks/{task_id}/cancel")
    async def cancel_task(task_id: str, request: Request) -> dict[str, Any]:
        principal = await auth(request, "freefall:tasks:manage", write=True)
        task = _task_of(state, task_id)
        check_owner(task["owner"], principal)
        if task["status"] != "running":
            raise ApiError(409, "already_finished", f"task is {task['status']}")
        task["status"] = "cancelled"
        record(task_id, "cancelled", {"reason": "requested"})
        return _public_task(task)

    @app.get("/v1/tasks/{task_id}/events")
    async def task_events(task_id: str, request: Request) -> StreamingResponse:
        principal = await auth(request, "freefall:read", write=False)
        task = _task_of(state, task_id)
        check_owner(task["owner"], principal)

        async def stream() -> AsyncIterator[str]:
            for event in state.events.get(task_id, []):
                payload = {
                    "seq": event["seq"],
                    "type": event["type"],
                    "data": event["data"],
                    "at": event["at"],
                    "mock": True,
                }
                yield f"id: {event['seq']}\nevent: {event['type']}\ndata: {json.dumps(payload)}\n\n"
                await asyncio.sleep(0)

        return StreamingResponse(stream(), media_type="text/event-stream")

    # --- test hooks (local user actions; never reachable with the production config) ----------

    if test_hooks:

        @app.post("/mock/pairings", status_code=201)
        async def start_pairing(body: PairingHookBody) -> dict[str, Any]:
            code = f"MOCK-{secrets.token_hex(3).upper()}"
            state.pairings[code] = {
                "user_id": body.user_id,
                "device_name": body.device_name,
                "expires_at": _now() + PAIRING_TTL_SECONDS,
            }
            return {"pairing_code": code, "mock": True}

        @app.post("/mock/devices/{device_id}/local-lock")
        async def local_lock(device_id: str, body: LockBody) -> dict[str, Any]:
            device = state.devices.get(device_id)
            if device is None:
                raise ApiError(404, "not_found", "device not found")
            device["local_lock"] = body.locked
            if body.locked:
                for session in state.sessions.values():
                    if session["device_id"] == device_id and session["status"] in (
                        "created",
                        "authorized",
                    ):
                        stop_session_now(session, "locked_locally")
            return {"device_id": device_id, "local_lock": body.locked, "mock": True}

        @app.post("/mock/tasks/{task_id}/complete")
        async def complete_task(task_id: str) -> dict[str, Any]:
            task = _task_of(state, task_id)
            if task["status"] == "running":
                task["status"] = "succeeded"
                record(task_id, "finished", {"result": "ok"})
            return _public_task(task)

    app.state.revocations = revocations
    return app


def _task_of(state: _State, task_id: str) -> dict[str, Any]:
    task = state.tasks.get(task_id)
    if task is None:
        raise ApiError(404, "not_found", "task not found")
    return task


def _public_session(session: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in session.items() if k not in ("owner", "expires_at")}
    expires = session.get("expires_at")
    out["expires_at"] = _iso(expires) if expires else None
    out["mock"] = True
    return out


def _public_task(task: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in task.items() if k != "owner"} | {"mock": True}


def _load_keys(url: str) -> Callable[[], Mapping[str, Ed25519PublicKey]]:
    def fetch() -> Mapping[str, Ed25519PublicKey]:
        response = httpx.get(url, timeout=10)
        response.raise_for_status()
        return tokens.keys_from_jwks(response.json())

    return fetch


def main() -> None:  # pragma: no cover - exercised by hand, not in unit tests
    parser = argparse.ArgumentParser(description="MOCK Freefall (not production)")
    parser.add_argument("--issuer", required=True)
    parser.add_argument("--jwks-url", required=True)
    parser.add_argument("--port", type=int, default=8099)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--test-hooks", action="store_true")
    args = parser.parse_args()
    app = create_mock_app(
        issuer=args.issuer,
        keys=_load_keys(args.jwks_url),
        test_hooks=args.test_hooks,
    )
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":  # pragma: no cover
    main()
