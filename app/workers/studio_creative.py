"""Isolated runner of Studio's creative Claude jobs: python -m app.workers.studio_creative

Runs in its own container (compose profile `studio-creative`, docs/54-studio.md) that has only
the spool folder and a Claude login: no .env, no database, no Redis, no other media. It takes one
job at a time from the spool (app/studio/spool.py), runs `claude -p` with the job's limits, and
writes what happened. It decides nothing: budgets, inputs and imports belong to the Studio worker.

A job is never started twice. One that was running when this process stopped is reported as
`runner_restarted`: its cost is unknown, and a person decides whether to ask again.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from app.core.heartbeat import touch_heartbeat_file
from app.studio.spool import Spool

POLL_S = 2.0
STDOUT_CAP = 512 * 1024
STDERR_CAP = 4 * 1024
RUN_ID = re.compile(r"^[0-9a-f]{32}$")
# Commands run inside this container only; what they could reach is the whole point of it.
TOOLS = "Read,Write,Edit,Glob,Grep,Bash"
LOGINS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")


def argv_for(request: dict[str, Any], binary: str, mcp_config: str | None) -> list[str]:
    """Every limit is explicit; no MCP server except those the operator listed."""
    argv = [
        binary, "-p", "--output-format", "json",
        "--model", str(request["model"]),
        "--max-turns", str(int(request["max_turns"])),
        "--max-budget-usd", str(request["max_usd"]),
        "--tools", TOOLS, "--allowedTools", TOOLS, "--permission-mode", "dontAsk",
        "--setting-sources", "user", "--strict-mcp-config", "--no-session-persistence",
    ]  # fmt: skip
    if mcp_config:
        argv += ["--mcp-config", mcp_config]
    return argv


def tree_bytes(root: Path) -> int:
    total = 0
    for base, _, names in os.walk(root):
        for name in names:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(base, name)).st_blocks * 512
    return total


def _limits(max_bytes: int) -> None:  # in the child, before exec
    resource.setrlimit(resource.RLIMIT_FSIZE, (max_bytes, max_bytes))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def _kill(proc: subprocess.Popen[bytes]) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()


def sweep() -> None:
    """End every process the job left behind, also one that left its process group. Only as the
    container's first process, where everything else belongs to the job."""
    if os.getpid() != 1:
        return
    with contextlib.suppress(ProcessLookupError):
        os.kill(-1, signal.SIGKILL)
    with contextlib.suppress(ChildProcessError):
        while os.waitpid(-1, os.WNOHANG)[0]:
            pass


class Runner:
    def __init__(self, spool: Spool, env: dict[str, str], binary: str = "claude") -> None:
        self.spool, self.binary = spool, binary
        self.path = env.get("PATH", os.defpath)
        self.login = {k: env[k] for k in LOGINS if env.get(k)}
        self.mcp = env.get("CREATIVE_MCP_CONFIG") or None
        self.stopping = False

    def recover(self) -> None:
        """Jobs that an earlier process of this container left running."""
        if not self.spool.jobs.is_dir():
            return
        for p in self.spool.jobs.iterdir():
            st = self.spool.state(p.name)
            if st and st["state"] == "running":
                self.spool.end(p.name, reason="runner_restarted")

    def once(self) -> bool:
        for run in self.spool.waiting():
            if RUN_ID.fullmatch(run) and self.spool.start(run):
                try:
                    result = self.run(run)
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    result = {"reason": "runner_error", "stderr": type(exc).__name__}
                finally:
                    sweep()  # before the result: nothing of the job may write after it
                # Studio submits one job at a time, so any other folder was made by this one.
                for other in self.spool.others(run):
                    self.spool.remove(other)
                self.spool.end(run, **result)
                return True
        return False

    def run(self, run: str) -> dict[str, Any]:
        job = self.spool.job(run)
        request = json.loads((job / "request.json").read_text())
        work, max_bytes = job / "work", int(request["max_bytes"])
        # A fresh home for every job: nothing one job leaves there can reach the next.
        home = Path(tempfile.mkdtemp(prefix="home-"))
        env = {"PATH": self.path, "HOME": str(home), "TMPDIR": str(home), "LANG": "C.UTF-8",
               "DISABLE_AUTOUPDATER": "1", **self.login}  # fmt: skip
        began = time.monotonic()
        reason = None
        try:
            with (home / "stdout").open("w+b") as out, (home / "stderr").open("w+b") as err:
                proc = subprocess.Popen(  # noqa: S603
                    argv_for(request, self.binary, self.mcp), cwd=work, env=env,
                    stdin=subprocess.PIPE, stdout=out, stderr=err, start_new_session=True,
                    preexec_fn=lambda: _limits(max_bytes),
                )  # fmt: skip
                try:
                    assert proc.stdin is not None
                    with contextlib.suppress(BrokenPipeError), proc.stdin:
                        proc.stdin.write(request["prompt"].encode())
                    checked = began
                    while proc.poll() is None:
                        touch_heartbeat_file()
                        now = time.monotonic()
                        if self.stopping:
                            reason = "runner_stopped"
                        elif (job / "cancel").exists():
                            reason = "cancelled"
                        elif now - began > int(request["max_seconds"]):
                            reason = "timeout"
                        elif now - checked > 15:
                            checked = now
                            if tree_bytes(self.spool.root) > max_bytes:
                                reason = "output_too_large"
                        if reason:
                            break
                        time.sleep(0.5)
                finally:
                    _kill(proc)
                out.seek(0)
                err.seek(0)
                return {
                    "reason": reason,
                    "exit": None if reason else proc.returncode,
                    "ms": int((time.monotonic() - began) * 1000),
                    "stdout": out.read(STDOUT_CAP).decode("utf-8", "replace"),
                    "stderr": err.read(STDERR_CAP).decode("utf-8", "replace"),
                }
        finally:
            shutil.rmtree(home, ignore_errors=True)


def main() -> int:
    root = Path(os.environ.get("CREATIVE_DIR", "/creative"))
    if not root.is_dir():
        print(f"the spool folder {root} is not mounted", file=sys.stderr)
        return 1
    runner = Runner(Spool(root), dict(os.environ))
    if len(runner.login) != 1:
        print(f"set exactly one of {', '.join(LOGINS)} in .env.creative", file=sys.stderr)
        return 1

    def stop(*_: Any) -> None:
        runner.stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    runner.recover()
    while not runner.stopping:
        touch_heartbeat_file()
        if not runner.once():
            time.sleep(POLL_S)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
