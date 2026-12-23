"""The sandbox-launcher HTTP API (internal network only, bearer token).

    POST /v1/run                  body: wire job (app/sandbox/wire.py) -> SandboxResult
    POST /v1/jobs/{job_id}/cancel kills the job's container (the run call then returns
                                  `cancelled`)
    GET  /v1/health               {"ok", "isolation", "problem", "active"}

Every route needs `Authorization: Bearer <SANDBOX_LAUNCHER_TOKEN>` (constant-time compare).
A client that disconnects mid-run cancels its job. The body is size-capped before parsing.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import uuid
from typing import Any

from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.core.logging import get_logger
from app.sandbox.launcher import DockerSandboxLauncher
from app.sandbox.protocol import SandboxRunner
from app.sandbox.wire import MAX_BODY_BYTES, WireError, job_from_wire, result_to_wire

log = get_logger("sandbox.service")


def _err(status: int, code: str) -> JSONResponse:
    return JSONResponse({"error": code}, status_code=status)


def create_app(runner: SandboxRunner, token: str) -> Starlette:
    if not token or len(token) < 32:
        raise ValueError("SANDBOX_LAUNCHER_TOKEN must be set (at least 32 characters)")
    expected = f"Bearer {token}".encode()
    running: dict[uuid.UUID, asyncio.Event] = {}

    def authorized(request: Request) -> bool:
        got = request.headers.get("authorization", "").encode()
        return hmac.compare_digest(got, expected)

    async def health(request: Request) -> JSONResponse:
        if not authorized(request):
            return _err(401, "unauthorized")
        iso = await runner.available_isolation()
        problem = getattr(runner, "last_probe_problem", None)
        return JSONResponse(
            {
                "ok": iso is not None,
                "isolation": iso.value if iso else None,
                "problem": problem,
                "active": getattr(runner, "active", len(running)),
            }
        )

    async def run(request: Request) -> JSONResponse:
        if not authorized(request):
            return _err(401, "unauthorized")
        declared = request.headers.get("content-length")
        if declared is not None and (not declared.isdigit() or int(declared) > MAX_BODY_BYTES):
            return _err(413, "body_too_large")
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY_BYTES:
                return _err(413, "body_too_large")
        try:
            job = job_from_wire(json.loads(bytes(body)))
        except (ValueError, WireError, ValidationError):
            return _err(422, "bad_job")
        if job.job_id in running:
            return _err(409, "job_running")
        cancelled = asyncio.Event()
        running[job.job_id] = cancelled

        async def watch_disconnect() -> None:
            while not cancelled.is_set():
                if await request.is_disconnected():
                    cancelled.set()
                    return
                await asyncio.sleep(0.5)

        watcher = asyncio.create_task(watch_disconnect())
        try:
            result = await runner.run(job, cancelled=cancelled)
        finally:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher
            running.pop(job.job_id, None)
        return JSONResponse(result_to_wire(result))

    async def cancel(request: Request) -> JSONResponse:
        if not authorized(request):
            return _err(401, "unauthorized")
        try:
            job_id = uuid.UUID(request.path_params["job_id"])
        except ValueError:
            return _err(404, "unknown_job")
        event = running.get(job_id)
        if event is None:
            return _err(404, "unknown_job")
        event.set()
        return JSONResponse({"cancelled": True})

    async def not_found(request: Request, exc: Any) -> JSONResponse:
        return _err(404, "not_found")

    return Starlette(
        routes=[
            Route("/v1/health", health, methods=["GET"]),
            Route("/v1/run", run, methods=["POST"]),
            Route("/v1/jobs/{job_id}/cancel", cancel, methods=["POST"]),
        ],
        exception_handlers={404: not_found},
    )


def create_launcher_app(launcher: DockerSandboxLauncher, token: str) -> Starlette:
    return create_app(launcher, token)
