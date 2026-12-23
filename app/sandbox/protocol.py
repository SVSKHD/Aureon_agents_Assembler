"""The sandbox job/result protocol (Phase 3, docs/platform/PHASE_3_CONTRACTS.md section 3).

The executor sends a `SandboxJob` to a `SandboxRunner` (in production: the HTTP client of the
separate sandbox-launcher service; in tests: the launcher in-process). The launcher is the
only component that talks to the container engine; it builds the container configuration
itself from the job's limits; callers never pass container options.

Everything here is data: no container flags, no host paths, no environment variables.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from app.runtime.policy import Isolation

SandboxStatus = Literal[
    "succeeded",
    "failed",  # the plugin raised / exited non-zero (error_code says why)
    "timed_out",  # wall deadline or CPU limit: the container was killed
    "cancelled",  # cancelled by the engine: the container was killed
    "resource_exhausted",  # memory (OOM), pids or output-size hard limit
    "policy_violation",  # the workload attempted something its policy forbids
    "refused",  # not started (isolation unavailable, integrity failure, launcher refusal)
]


class SandboxLimits(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    timeout_seconds: int = Field(ge=1, le=900)
    cpu_seconds: int = Field(ge=1, le=900)
    cpus: float = Field(gt=0, le=4)
    memory_mb: int = Field(ge=16, le=4096)
    pids: int = Field(ge=4, le=512)
    tmpfs_mb: int = Field(ge=1, le=1024)
    max_output_bytes: int = Field(ge=1024, le=8_000_000)


class SandboxNetwork(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Literal["none", "allowlist"] = "none"
    hosts: tuple[str, ...] = ()


class SandboxJob(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: uuid.UUID  # = the plugin execution id
    plugin_ref: str  # id@version
    artifact_sha256: str = Field(min_length=64, max_length=64)
    bundle: bytes  # the verified artifact content (the launcher re-verifies the sha256)
    entrypoint: str  # "module:function" inside the bundle
    input: dict[str, Any] = Field(default_factory=dict)
    config: dict[str, Any] = Field(default_factory=dict)
    limits: SandboxLimits
    network: SandboxNetwork = Field(default_factory=SandboxNetwork)
    isolation_required: Isolation
    # Granted secret NAMES -> values. Delivered inside the job payload on stdin, never as
    # container environment; never logged; redacted from every trace.
    secrets: dict[str, SecretStr] = Field(default_factory=dict)
    labels: dict[str, str] = Field(default_factory=dict)  # run_id, step_id, execution_id


class SandboxResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: SandboxStatus
    output: dict[str, Any] | None = None
    error_code: str | None = None
    error_message: str | None = None  # safe text only
    isolation: Isolation | None = None  # what actually ran (None if not started)
    sandbox_id: str | None = None  # container id (short)
    exit_code: int | None = None
    oom_killed: bool = False
    wall_ms: int | None = None
    # Measured, never estimated: None = unknown. resource_source says where they came from.
    cpu_ms: int | None = None
    peak_memory_bytes: int | None = None
    resource_source: Literal["rusage", "cgroup", "unknown"] = "unknown"
    violations: list[str] = Field(default_factory=list)
    stderr_tail: str = ""  # bounded and redacted
    # Workstream A additions (optional, compatible). failure_kind tells the executor how to
    # classify a `failed` result: "plugin" (the plugin reported a domain error: final),
    # "exception" (uncaught exception: retryable when idempotent, like in-process),
    # "invalid_output" (the plugin broke its output contract), "internal" (supervisor or
    # launcher failure). timings: launcher-measured phases in ms (create, start, run, remove).
    failure_kind: Literal["plugin", "exception", "invalid_output", "internal"] | None = None
    timings: dict[str, int] = Field(default_factory=dict)


class SandboxRunner(Protocol):
    async def available_isolation(self) -> Isolation | None:
        """The strongest isolation this runner can provide now (None = no sandbox)."""
        ...

    async def run(
        self, job: SandboxJob, *, cancelled: asyncio.Event | None = None
    ) -> SandboxResult:
        """Run one job to completion. Never raises for workload failures: every outcome is a
        SandboxResult. The container is always removed before this returns."""
        ...


__all__ = [
    "SandboxJob",
    "SandboxLimits",
    "SandboxNetwork",
    "SandboxResult",
    "SandboxRunner",
    "SandboxStatus",
]
