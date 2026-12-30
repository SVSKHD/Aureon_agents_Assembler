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
from typing import Any, BinaryIO

from app.core.heartbeat import touch_heartbeat_file
from app.studio.spool import Spool

POLL_S = 2.0
RESULT_CAP = 512 * 1024
LINE_CAP = 4 * 1024 * 1024
STREAM_CAP = 256 * 1024 * 1024
ALIVE_S = 15.0
REFUSALS = 2  # answers "login refused" in a row; the CLI itself would try for minutes
STDERR_CAP = 4 * 1024
RUN_ID = re.compile(r"^[0-9a-f]{32}$")
# Commands run inside this container only; what they could reach is the whole point of it.
TOOLS = "Read,Write,Edit,Glob,Grep,Bash"
LOGINS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")


def mcp_servers(config: str | None) -> list[str]:
    """The names of the servers in an MCP configuration file."""
    if not config:
        return []
    names = list(json.loads(Path(config).read_text())["mcpServers"])
    if not all(re.fullmatch(r"[A-Za-z0-9_-]{1,40}", n) for n in names):
        raise ValueError("MCP server names: letters, digits, - and _")
    return names


def argv_for(
    request: dict[str, Any], binary: str, mcp_config: str | None, servers: list[str]
) -> list[str]:
    """Every limit is explicit; no MCP server except those the operator listed."""
    argv = [
        binary, "-p", "--output-format", "stream-json", "--verbose",
        "--model", str(request["model"]),
        "--max-turns", str(int(request["max_turns"])),
        "--max-budget-usd", str(request["max_usd"]),
        "--tools", TOOLS,
        "--allowedTools", ",".join([TOOLS, *(f"mcp__{s}" for s in servers)]),
        "--permission-mode", "dontAsk",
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


def _count(v: Any) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0


class Stream:
    """Follows `claude -p --output-format stream-json`: one JSON event per line, `result` last.
    Counts only; what the model writes or runs is never passed on."""

    def __init__(self, f: BinaryIO) -> None:
        self.f, self.read, self.rest, self.skip = f, 0, b"", False
        self.result = ""
        self.tools = 0
        self.last_tool: str | None = None
        self.refused = 0
        self.usage: dict[str, tuple[int, int]] = {}  # per message; its later events repeat it

    def poll(self) -> bool:
        """Read what is new. True when something was counted."""
        changed = False
        while True:
            self.f.seek(self.read)
            chunk = self.f.read(1024 * 1024)
            if not chunk:
                return changed
            self.read += len(chunk)
            *lines, self.rest = (self.rest + chunk).split(b"\n")
            for line in lines:
                if self.skip:
                    self.skip = False
                elif line.strip():
                    changed |= self._line(line)
            if len(self.rest) > LINE_CAP:
                self.rest, self.skip = b"", True

    def close(self) -> None:
        self.poll()
        if self.rest and not self.skip:
            self._line(self.rest)

    def _line(self, line: bytes) -> bool:
        try:
            e = json.loads(line)
        except (ValueError, RecursionError):
            return False
        if not isinstance(e, dict):
            return False
        if e.get("type") == "result" and len(line) <= RESULT_CAP:
            self.result = line.decode("utf-8", "replace")
        if e.get("error") == "authentication_failed":  # system/api_retry, or the last message
            self.refused += 1
            return False
        m = e.get("message")
        if e.get("type") != "assistant" or not isinstance(m, dict):
            return False
        self.refused = 0
        u = m.get("usage")
        if isinstance(u, dict):
            self.usage[str(m.get("id"))[:80]] = (
                _count(u.get("input_tokens")) + _count(u.get("cache_read_input_tokens"))
                + _count(u.get("cache_creation_input_tokens")),
                _count(u.get("output_tokens")),
            )  # fmt: skip
        content = m.get("content")
        for part in content if isinstance(content, list) else []:
            if isinstance(part, dict) and part.get("type") == "tool_use":
                self.tools += 1
                name = str(part.get("name"))
                self.last_tool = name if name in TOOLS.split(",") else "other"
        return True

    def activity(self) -> dict[str, Any]:
        return {
            "turns": len(self.usage), "tools": self.tools, "last_tool": self.last_tool,
            "input_tokens": sum(i for i, _ in self.usage.values()),
            "output_tokens": sum(o for _, o in self.usage.values()),
            "at": time.time(),
        }  # fmt: skip


class Runner:
    def __init__(self, spool: Spool, env: dict[str, str], binary: str = "claude") -> None:
        self.spool, self.binary = spool, binary
        self.path = env.get("PATH", os.defpath)
        self.login = {k: env[k] for k in LOGINS if env.get(k)}
        self.mcp = env.get("CREATIVE_MCP_CONFIG") or None
        self.servers = mcp_servers(self.mcp)
        self.stopping = False
        self.version = self._version()
        self._alive = 0.0

    def _version(self) -> str:
        """The CLI's own answer, without the login. Empty = it does not start."""
        with tempfile.TemporaryDirectory(prefix="home-") as home:
            try:
                r = subprocess.run(  # noqa: S603
                    [self.binary, "--version"], capture_output=True, timeout=60, check=True,
                    env={"PATH": self.path, "HOME": home, "DISABLE_AUTOUPDATER": "1"},
                )  # fmt: skip
            except (OSError, subprocess.SubprocessError):
                return ""
        found = re.search(rb"\d+\.\d+\.\d+", r.stdout)
        return found.group().decode() if found else ""

    def alive(self, busy: bool = False, now: bool = False) -> None:
        touch_heartbeat_file()
        if now or time.monotonic() - self._alive > ALIVE_S:
            self._alive = time.monotonic()
            with contextlib.suppress(OSError):  # a full disk must not end a job
                self.spool.alive(self.version, busy, self.servers)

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
        self.alive(busy=True, now=True)
        try:
            with (home / "stdout").open("w+b") as out, (home / "stderr").open("w+b") as err:
                proc = subprocess.Popen(  # noqa: S603
                    argv_for(request, self.binary, self.mcp, self.servers), cwd=work, env=env,
                    stdin=subprocess.PIPE, stdout=out, stderr=err, start_new_session=True,
                    preexec_fn=lambda: _limits(max_bytes),
                )  # fmt: skip
                stream, reported = Stream(out), 0.0
                try:
                    assert proc.stdin is not None
                    with contextlib.suppress(BrokenPipeError), proc.stdin:
                        proc.stdin.write(request["prompt"].encode())
                    checked = began
                    while proc.poll() is None:
                        self.alive(busy=True)
                        now = time.monotonic()
                        if stream.poll() and now - reported > 3:
                            reported = now
                            with contextlib.suppress(OSError):
                                self.spool.report(run, stream.activity())
                        if self.stopping:
                            reason = "runner_stopped"
                        elif (job / "cancel").exists():
                            reason = "cancelled"
                        elif stream.refused >= REFUSALS:
                            reason = "login_refused"
                        elif now - began > int(request["max_seconds"]):
                            reason = "timeout"
                        elif now - checked > 15:
                            checked = now
                            if tree_bytes(self.spool.root) > max_bytes or stream.read > STREAM_CAP:
                                reason = "output_too_large"
                        if reason:
                            break
                        time.sleep(0.5)
                finally:
                    _kill(proc)
                stream.close()
                if not reason and proc.returncode and stream.refused >= REFUSALS:
                    reason = "login_refused"
                err.seek(0)
                return {
                    "reason": reason,
                    "exit": None if reason else proc.returncode,
                    "ms": int((time.monotonic() - began) * 1000),
                    "stdout": stream.result,
                    "activity": stream.activity(),
                    "stderr": err.read(STDERR_CAP).decode("utf-8", "replace"),
                }
        finally:
            shutil.rmtree(home, ignore_errors=True)


def main() -> int:
    root = Path(os.environ.get("CREATIVE_DIR", "/creative"))
    if not root.is_dir():
        print(f"the spool folder {root} is not mounted", file=sys.stderr)
        return 1
    try:
        runner = Runner(Spool(root), dict(os.environ))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"CREATIVE_MCP_CONFIG is not usable: {type(exc).__name__}", file=sys.stderr)
        return 1
    if len(runner.login) != 1:
        print(f"set exactly one of {', '.join(LOGINS)} in .env.creative", file=sys.stderr)
        return 1

    def stop(*_: Any) -> None:
        runner.stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    if not runner.version:
        print("the claude command does not start", file=sys.stderr)
        return 1
    runner.recover()
    while not runner.stopping:
        runner.alive()
        if not runner.once():
            time.sleep(POLL_S)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
