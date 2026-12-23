"""JSON wire format between the orchestrator worker (HttpSandboxRunner) and the
sandbox-launcher service: a `SandboxJob` with the bundle base64-encoded and the granted
secret values in clear (the hop is the internal `aureon-sandbox` network, authenticated with
SANDBOX_LAUNCHER_TOKEN; secrets are never logged on either side)."""

from __future__ import annotations

import base64
import binascii
from typing import Any

from pydantic import SecretStr

from app.sandbox.protocol import SandboxJob, SandboxResult

# The largest artifact is 2 MiB (plugins.artifacts), base64 4/3 of it, plus input/config.
MAX_BODY_BYTES = 16 * 1024 * 1024


class WireError(ValueError):
    pass


def job_to_wire(job: SandboxJob) -> dict[str, Any]:
    data = job.model_dump(mode="json", exclude={"bundle", "secrets"})
    data["bundle_b64"] = base64.b64encode(job.bundle).decode()
    data["secrets"] = {k: v.get_secret_value() for k, v in job.secrets.items()}
    return data


def job_from_wire(data: Any) -> SandboxJob:
    if not isinstance(data, dict):
        raise WireError("job must be an object")
    body = dict(data)
    b64 = body.pop("bundle_b64", None)
    if not isinstance(b64, str):
        raise WireError("bundle_b64 missing")
    try:
        bundle = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        raise WireError("bundle_b64 is not base64") from None
    secrets = body.pop("secrets", {}) or {}
    if not isinstance(secrets, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in secrets.items()
    ):
        raise WireError("secrets must map names to strings")
    return SandboxJob.model_validate(
        {**body, "bundle": bundle, "secrets": {k: SecretStr(v) for k, v in secrets.items()}}
    )


def result_to_wire(result: SandboxResult) -> dict[str, Any]:
    return result.model_dump(mode="json")


def result_from_wire(data: Any) -> SandboxResult:
    return SandboxResult.model_validate(data)
