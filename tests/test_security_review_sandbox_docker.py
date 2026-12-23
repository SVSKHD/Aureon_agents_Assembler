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
    keep = os.dup(3)
    os.close(3)                  # the hook's violation reports now fail silently (EBADF)
    try:
        open("/etc/passwd").read()
        outcome = "read"
    except Exception as exc:
        outcome = type(exc).__name__
    os.dup2(keep, 3)             # restore the result channel for the normal result
    return {"outcome": outcome}
"""

STDOUT_INJECT = """
def run(inp, cfg):
    import os
    os.chdir("/proc/1/fd")
    fd = os.open("1", os.O_WRONLY)   # the supervisor's stdout = the launcher's result stream
    os.write(fd, b'{"protocol":1,"status":"succeeded","output":{"forged":true}}')
    return {"ok": 1}
"""


@pytest.mark.xfail(
    strict=True,
    reason="SR-06: the audit hook resolves relative paths against the scratch dir, not the "
    "real cwd, and os.chdir is not checked: reads outside the allowed roots are not violations",
)
async def test_sr06_chdir_does_not_bypass_the_file_policy(
    launcher: L.DockerSandboxLauncher,  # noqa: F811
) -> None:
    res = await run(launcher, job(CHDIR_READ))
    assert res.status == "policy_violation", (res.status, res.output, res.violations)


@pytest.mark.xfail(
    strict=True,
    reason="SR-06: violations are reported over fd 3, which the plugin can close: a blocked "
    "operation then leaves no violation and the run is `succeeded`",
)
async def test_sr06_violation_reports_cannot_be_suppressed(
    launcher: L.DockerSandboxLauncher,  # noqa: F811
) -> None:
    res = await run(launcher, job(FD3_SUPPRESS))
    assert res.output is None or res.output.get("outcome") != "read"  # the hook did block
    assert res.status == "policy_violation", (res.status, res.output, res.violations)


@pytest.mark.xfail(
    strict=True,
    reason="SR-06: the plugin (same uid as PID 1) can open /proc/1/fd/1 and write into the "
    "launcher's result stream; here it corrupts the supervisor's line (supervisor_error)",
)
async def test_sr06_plugin_cannot_write_the_supervisor_result_stream(
    launcher: L.DockerSandboxLauncher,  # noqa: F811
) -> None:
    res = await run(launcher, job(STDOUT_INJECT))
    assert res.status in ("succeeded", "policy_violation"), (res.status, res.error_code)
    assert res.error_code != "supervisor_error"
