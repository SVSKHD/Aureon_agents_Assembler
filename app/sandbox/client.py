"""HttpSandboxRunner: the orchestrator worker's `SandboxRunner`, a client of the
sandbox-launcher service (app/sandbox/service.py). The worker never sees the Docker socket.

Failure semantics (the executor maps them, app/plugins/executor.py):
- the launcher cannot be reached before the job is sent -> `refused/launcher_unavailable`
  (nothing ran);
- the connection breaks after the job was sent -> `failed/launcher_lost` with
  failure_kind `internal` (the job may have run; idempotent plugins may be retried);
- the `cancelled` event -> the cancel endpoint is called, then the run call returns the
  launcher's `cancelled` result (or a local `cancelled` if the launcher does not answer).
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import TYPE_CHECKING

import httpx

from app.core.logging import get_logger
from app.runtime.policy import Isolation
from app.sandbox.protocol import SandboxJob, SandboxResult, SandboxRunner
from app.sandbox.wire import job_to_wire, result_from_wire

if TYPE_CHECKING:
    from app.core.config import Settings

log = get_logger("sandbox.client")

HEALTH_CACHE_SECONDS = 10.0
RESPONSE_GRACE_SECONDS = 30  # on top of the job timeout (container start/stop)


class HttpSandboxRunner(SandboxRunner):
    def __init__(
        self, base_url: str, token: str, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        if not base_url or not token:
            raise ValueError("SANDBOX_LAUNCHER_URL and SANDBOX_LAUNCHER_TOKEN are required")
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {token}"},
            transport=transport,
            timeout=httpx.Timeout(10.0),
        )
        self._health: tuple[float, Isolation | None] | None = None

    @classmethod
    def from_settings(cls, settings: Settings) -> HttpSandboxRunner:
        token = settings.SANDBOX_LAUNCHER_TOKEN
        return cls(settings.SANDBOX_LAUNCHER_URL, token.get_secret_value() if token else "")

    async def aclose(self) -> None:
        await self._client.aclose()

    async def available_isolation(self) -> Isolation | None:
        now = time.monotonic()
        if self._health and now - self._health[0] < HEALTH_CACHE_SECONDS:
            return self._health[1]
        iso: Isolation | None = None
        try:
            r = await self._client.get("/v1/health")
            if r.status_code == 200:
                value = r.json().get("isolation")
                iso = Isolation(value) if value else None
        except (httpx.HTTPError, ValueError):
            iso = None
        self._health = (now, iso)
        return iso

    async def run(
        self, job: SandboxJob, *, cancelled: asyncio.Event | None = None
    ) -> SandboxResult:
        body = job_to_wire(job)
        timeout = httpx.Timeout(10.0, read=job.limits.timeout_seconds + RESPONSE_GRACE_SECONDS)
        call = asyncio.create_task(self._client.post("/v1/run", json=body, timeout=timeout))
        cancel_wait = asyncio.ensure_future(cancelled.wait()) if cancelled is not None else None
        try:
            waiters: set[asyncio.Future[object]] = {call}  # type: ignore[arg-type]
            if cancel_wait is not None:
                waiters.add(cancel_wait)  # type: ignore[arg-type]
            done, _ = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            if call not in done:
                with contextlib.suppress(httpx.HTTPError):
                    await self._client.post(f"/v1/jobs/{job.job_id}/cancel")
                try:
                    r = await asyncio.wait_for(call, 20)
                    if r.status_code == 200:
                        return result_from_wire(r.json())
                except (TimeoutError, httpx.HTTPError, ValueError):
                    call.cancel()  # the disconnect cancels the job on the launcher side
                return SandboxResult(status="cancelled", error_code="cancelled")
            try:
                r = call.result()
            except httpx.ConnectError:
                return SandboxResult(status="refused", error_code="launcher_unavailable")
            except httpx.HTTPError as exc:
                log.warning(
                    "sandbox_launcher_lost", job_id=str(job.job_id), error=type(exc).__name__
                )
                return SandboxResult(
                    status="failed", error_code="launcher_lost", failure_kind="internal"
                )
        finally:
            if cancel_wait is not None and not cancel_wait.done():
                cancel_wait.cancel()
        if r.status_code != 200:
            code = "launcher_unauthorized" if r.status_code == 401 else "launcher_refused"
            return SandboxResult(status="refused", error_code=code)
        try:
            return result_from_wire(r.json())
        except ValueError:
            return SandboxResult(status="failed", error_code="launcher_bad_response",
                                 failure_kind="internal")  # fmt: skip
