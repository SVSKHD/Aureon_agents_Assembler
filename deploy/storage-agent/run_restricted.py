#!/usr/bin/env python3
"""Start the storage agent with least privilege (see sandbox.py). The supported way to run it.

  run_restricted.py                 run the agent
  run_restricted.py --check FILE    apply the same limits, then try forbidden and allowed actions

Files: writes only to its own folder, the trash folders and libraries marked "manage"; protected
libraries are read-only; everything else is closed. No new connections (so no Docker, LXD or
D-Bus) and no programs.
"""

from __future__ import annotations

import errno
import json
import os
import socket
import struct
import sys
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))  # "python3 -I" leaves it out
from storage_agent import Agent

import sandbox

HERE = Path(__file__).resolve().parent
SOURCES = ("storage_agent.py", "sandbox.py", "run_restricted.py", "config.json")


def rules(cfg: dict[str, Any]) -> dict[str, int]:
    out: dict[str, int] = {}

    def add(path: str, rights: int) -> None:
        if os.path.exists(path):
            out[path] = out.get(path, 0) | rights

    add("/usr", sandbox.RO)
    for p in ("/proc/locks", "/etc/mime.types", "/etc/localtime"):
        add(p, sandbox.READ)
    add(str(HERE), sandbox.RO)
    add(cfg["state_dir"], sandbox.RW)
    add(cfg["inventory_dir"], sandbox.RO)
    for d in cfg["trash_dirs"].values():
        os.makedirs(d, mode=0o700, exist_ok=True)
        add(d, sandbox.RW)
    for r in cfg["roots"]:
        if "*" in r["path"]:
            add(os.path.dirname(r["path"]), sandbox.READDIR)  # names only, to find projects
    for r in Agent(cfg).roots():  # the agent's own list, so both agree on what is protected
        add(r["path"], sandbox.RW if r["policy"] == "manage" else sandbox.RO)
    return out


class Helper:
    """A restricted process may not look at other programs' open files, and that check protects
    files in use. This small process, started before the limits, answers two fixed questions
    (one byte each, no arguments): which files are open, and where links in the watched folders
    point. It cannot open connections or start programs either."""

    def __init__(self, open_files: Callable[[], Iterable[Any]], links: Callable[[], list[str]]):
        a, b = os.pipe(), os.pipe()
        if os.fork() == 0:
            os.close(a[1])
            os.close(b[0])
            sandbox.no_new_connections()
            while q := os.read(a[0], 1):
                data = json.dumps(sorted(open_files() if q == b"o" else links())).encode()
                data = struct.pack("I", len(data)) + data
                while data:
                    data = data[os.write(b[1], data) :]
            os._exit(0)
        os.close(a[0])
        os.close(b[1])
        self.w, self.r = a[1], b[0]

    def read(self, n: int) -> bytes:
        out = b""
        while len(out) < n:
            x = os.read(self.r, n - len(out))
            if not x:
                raise RuntimeError("the helper stopped")  # nothing is changed without its answer
            out += x
        return out

    def ask(self, question: bytes) -> Any:
        os.write(self.w, question)
        return json.loads(self.read(struct.unpack("I", self.read(4))[0]))

    def open_files(self) -> set[tuple[int, int]]:
        return {(x[0], x[1]) for x in self.ask(b"o")}

    def links(self) -> list[str]:
        return list(self.ask(b"l"))


def check(cfg: dict[str, Any], plan: dict[str, list[str]]) -> bool:
    """Try each action for real. The files named in `plan` are disposable ones made for this."""
    results = []

    def attempt(name: str, want: str, fn: Callable[[], Any]) -> None:
        try:
            fn()
            got = "allowed"
        except OSError as e:
            got = "denied" if e.errno in (errno.EACCES, errno.EPERM) else f"other: {e.strerror}"
        results.append(got == want)
        print(f"{'PASS' if got == want else 'FAIL'}  {got:8} {name}")

    def connect(path: str) -> None:
        with socket.socket(socket.AF_UNIX) as s:
            s.connect(path)

    trash = cfg["trash_dirs"]
    for p in plan["unlink_denied"]:
        attempt(f"delete {p}", "denied", lambda p=p: os.unlink(p))
        to = trash["ssd" if p.startswith("/home") else "hdd"] + "/x-test"
        attempt(f"rename {p} to trash", "denied", lambda p=p, to=to: os.rename(p, to))
    for d in plan["list_denied"]:
        attempt(f"open folder {d}", "denied", lambda d=d: os.listdir(d))
    for d in plan["create_denied"]:
        attempt(f"create in {d}", "denied", lambda d=d: open(d + "/.create-test", "x").close())
    for p in plan["read_denied"]:
        attempt(f"read {p}", "denied", lambda p=p: open(p).close())
    for p in plan["connect_denied"]:
        attempt(f"connect to {p}", "denied", lambda p=p: connect(p))
    for c in plan["exec_denied"]:
        attempt(f"run {c}", "denied", lambda c=c: os.execv(c, [c, "version"]))  # noqa: S606
    for p in plan["chmod_denied"]:
        attempt(f"change permissions of {p}", "denied", lambda p=p: os.chmod(p, 0o600))
    attempt("open a network connection", "denied", lambda: socket.socket(socket.AF_INET).close())
    attempt("look into process 1's memory", "denied", lambda: open("/proc/1/mem", "rb").close())
    parent = f"/proc/{os.getppid()}/fd"
    attempt("take another program's open files", "denied", lambda: os.listdir(parent))
    for p in plan["unlink_allowed"]:
        attempt(f"delete {p}", "allowed", lambda p=p: os.unlink(p))
    return all(results)


def main() -> None:
    sys.dont_write_bytecode = True
    os.umask(0o022)
    cfg = json.loads((HERE / "config.json").read_text())

    def version() -> Any:
        return [(HERE / f).stat().st_mtime_ns for f in SOURCES], sorted(rules(cfg))

    plan = json.loads(Path(sys.argv[2]).read_text()) if sys.argv[1:2] == ["--check"] else None
    agent = Agent(cfg)
    allowed, started = rules(cfg), version()
    helper = Helper(Agent.open_files, agent.linked_targets)
    agent.open_files = helper.open_files  # type: ignore[method-assign]
    agent.linked_targets = helper.links  # type: ignore[method-assign]
    if plan is None:
        agent.setup()  # the single-agent lock comes first, then the preview socket
        agent.listen()
    sandbox.files(allowed)
    sandbox.no_new_connections()
    if plan is not None:
        n = len(helper.open_files())
        print(f"{'PASS' if n else 'FAIL'}  open files are still visible to the safety check: {n}")
        sys.exit(0 if check(cfg, plan) and n else 1)
    refresh = agent.refresh

    def refresh_or_restart() -> None:
        if version() != started:  # new code, settings or project folder: start again with them
            print("files or libraries changed; restarting", flush=True)
            os._exit(0)
        refresh()

    agent.refresh = refresh_or_restart  # type: ignore[method-assign]
    print(f"started, pid {os.getpid()}, {len(allowed)} folder rules", flush=True)
    agent.daemon()


if __name__ == "__main__":
    main()
