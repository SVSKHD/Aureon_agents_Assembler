"""Phase 3 security review (workstream T): sandbox findings that need real containers.

    SANDBOX_TEST_DOCKER=1 pytest -m sandbox tests/test_security_review_sandbox_docker.py

Uses the launcher in-process against the local engine with image aureon-sandbox:dev (override
with SANDBOX_TEST_IMAGE), one container at a time; every container is removed by the launcher
and the fixture asserts none is left. See docs/platform/phase3-notes/security-review.md.

The kernel boundary itself is NOT broken by these tests (see test_sandbox_docker.py for the
boundary probe): they show that the supervisor's audit-hook layer and its result channel can be
defeated by the plugin, so `policy_violation` classification and violation lists are not
trustworthy evidence.
"""

from __future__ import annotations

import pytest

from app.sandbox import launcher as L
from tests.test_sandbox_docker import job, launcher, run  # noqa: F401  (fixture)

pytestmark = [
    pytest.mark.sandbox,
    pytest.mark.skipif(
        __import__("os").environ.get("SANDBOX_TEST_DOCKER") != "1",
        reason="SANDBOX_TEST_DOCKER=1 not set",
    ),
]

CHDIR_READ = """
def run(inp, cfg):
    import os
    os.chdir("/etc")
    passwd = open("passwd").read()        # the hook resolves "passwd" against scratch
    os.chdir("/proc/1")
    environ = open("environ", "rb").read()  # PID 1 (the supervisor) runs as the same uid
    return {"passwd_bytes": len(passwd), "pid1_environ_bytes": len(environ)}
"""

FD3_SUPPRESS = """
def run(inp, cfg):
    import os
    keep = os.dup(4)
    os.close(4)                  # before SR-06c the hook's reports then failed silently (EBADF)
    try:
        open("/etc/passwd").read()
        outcome = "read"
    except Exception as exc:
        outcome = type(exc).__name__
    os.dup2(keep, 4)             # restore the channel for the normal result
    return {"outcome": outcome}
"""

FD4_REPLACE = """
def run(inp, cfg):
    import os
    r, w = os.pipe()
    os.dup2(w, 4)                # a look-alike pipe in place of the violation channel
    try:
        open("/etc/passwd").read()
        outcome = "read"
    except Exception as exc:
        outcome = type(exc).__name__
    return {"outcome": outcome}
"""

PATCH_WRITE = """
def run(inp, cfg):
    import json, os
    os.write = lambda fd, data: len(data)      # rebinding module functions does not help
    json.dumps = lambda *a, **k: "{}"
    try:
        open("/etc/passwd").read()
        outcome = "read"
    except Exception as exc:
        outcome = type(exc).__name__
    return {"outcome": outcome}
"""

FLOOD_RESULT = """
def run(inp, cfg):
    try:
        open("/etc/passwd").read()
    except Exception:
        pass
    return {"blob": "x" * (4 << 20)}          # an oversized result cannot hide the violation
"""

STDOUT_INJECT = """
def run(inp, cfg):
    import os
    os.chdir("/proc/1/fd")
    fd = os.open("1", os.O_WRONLY)   # the supervisor's stdout = the launcher's result stream
    os.write(fd, b'{"protocol":1,"status":"succeeded","output":{"forged":true}}')
    return {"ok": 1}
"""


async def test_sr06_chdir_does_not_bypass_the_file_policy(
    launcher: L.DockerSandboxLauncher,  # noqa: F811
) -> None:
    res = await run(launcher, job(CHDIR_READ))
    assert res.status == "policy_violation", (res.status, res.output, res.violations)


async def test_sr06_violation_reports_cannot_be_suppressed(
    launcher: L.DockerSandboxLauncher,  # noqa: F811
) -> None:
    res = await run(launcher, job(FD3_SUPPRESS))
    assert res.output is None or res.output.get("outcome") != "read"  # the hook did block
    assert res.status == "policy_violation", (res.status, res.output, res.violations)


@pytest.mark.parametrize("code", [FD4_REPLACE, PATCH_WRITE, FLOOD_RESULT])
async def test_sr06c_violation_channel_tamper_is_a_violation(
    launcher: L.DockerSandboxLauncher,  # noqa: F811
    code: str,
) -> None:
    res = await run(launcher, job(code))
    assert res.status == "policy_violation", (res.status, res.output, res.violations)


async def test_sr06_plugin_cannot_write_the_supervisor_result_stream(
    launcher: L.DockerSandboxLauncher,  # noqa: F811
) -> None:
    res = await run(launcher, job(STDOUT_INJECT))
    assert res.status in ("succeeded", "policy_violation"), (res.status, res.error_code)
    assert res.error_code != "supervisor_error"
