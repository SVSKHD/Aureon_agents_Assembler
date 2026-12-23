"""The sandbox launcher service (compose service `sandbox-launcher`, profile `sandbox`).

    python -m app.workers.sandbox_launcher

The only Aureon process with container-engine access (the Docker socket is mounted into
this service alone). It serves app/sandbox/service.py on the internal `aureon-sandbox`
network (no published ports) and reaps orphaned sandbox containers every minute.

It reads ONLY its own settings from the environment (no `.env`, no database, no other
secret): SANDBOX_LAUNCHER_TOKEN, SANDBOX_IMAGE, SANDBOX_RUNTIME, SANDBOX_DOCKER_SOCKET,
SANDBOX_MAX_CONCURRENCY, SANDBOX_LAUNCHER_PORT, LOG_LEVEL. It refuses to start without a
token (>= 32 characters) or an image.
"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import Literal

import uvicorn
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.logging import configure_logging, get_logger
from app.sandbox.launcher import DEFAULT_SECCOMP, DockerSandboxLauncher, LauncherConfig
from app.sandbox.service import create_app

log = get_logger("worker.sandbox_launcher")

REAP_INTERVAL_SECONDS = 60


class LauncherSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=None, extra="ignore")

    LOG_LEVEL: str = "INFO"
    SANDBOX_LAUNCHER_TOKEN: SecretStr
    SANDBOX_IMAGE: str = Field(min_length=1)
    SANDBOX_RUNTIME: Literal["runc", "runsc"] = "runsc"
    SANDBOX_DOCKER_SOCKET: str = "/var/run/docker.sock"
    SANDBOX_MAX_CONCURRENCY: int = Field(default=2, ge=1, le=16)
    SANDBOX_LAUNCHER_PORT: int = Field(default=8088, ge=1024, le=65535)
    SANDBOX_SECCOMP_PROFILE: Path = DEFAULT_SECCOMP


async def _reaper(launcher: DockerSandboxLauncher, stopping: asyncio.Event) -> None:
    while not stopping.is_set():
        try:
            n = await launcher.reap_orphans()
            if n:
                log.warning("sandbox_orphans_reaped", count=n)
        except Exception as exc:  # the reaper must never stop the service
            log.error("sandbox_reaper_failed", error=type(exc).__name__)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stopping.wait(), REAP_INTERVAL_SECONDS)


async def main() -> int:
    settings = LauncherSettings()  # type: ignore[call-arg]
    configure_logging(settings.LOG_LEVEL)
    launcher = DockerSandboxLauncher(
        LauncherConfig(
            image=settings.SANDBOX_IMAGE,
            docker_socket=settings.SANDBOX_DOCKER_SOCKET,
            runtime=settings.SANDBOX_RUNTIME,
            max_concurrency=settings.SANDBOX_MAX_CONCURRENCY,
            seccomp_path=settings.SANDBOX_SECCOMP_PROFILE,
        )
    )
    app = create_app(launcher, settings.SANDBOX_LAUNCHER_TOKEN.get_secret_value())
    iso = await launcher.available_isolation()
    log.info(
        "sandbox_launcher_started",
        image=settings.SANDBOX_IMAGE,
        isolation=iso.value if iso else None,
        problem=launcher.last_probe_problem,
    )
    stopping = asyncio.Event()
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="0.0.0.0",  # noqa: S104  (the internal aureon-sandbox network only; no ports)
            port=settings.SANDBOX_LAUNCHER_PORT,
            log_level="warning",
            access_log=False,
            server_header=False,
        )
    )
    reaper = asyncio.create_task(_reaper(launcher, stopping))
    try:
        await server.serve()  # handles SIGINT/SIGTERM itself
    finally:
        stopping.set()
        reaper.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await reaper
        await launcher.aclose()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
