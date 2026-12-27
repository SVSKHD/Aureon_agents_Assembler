"""The folder through which Studio and the isolated Claude runner exchange creative jobs.

    creative/new-<run>/     being prepared by the Studio worker; the runner ignores it
    creative/runner.json    the runner's sign of life
    creative/jobs/<run>/    request.json (limits and prompt), state.json, activity.json, cancel
                    work/   Claude's working directory: context.json, in/ (copies), out/ (results)

Standard library only: the runner (app/workers/studio_creative.py) has no settings, no database
and no secrets of Aureon. `state.json` is created with O_EXCL, so a job is either started by the
runner or withdrawn by Studio, never both, and never started twice.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from typing import Any

MAX_STATE_BYTES = 2 * 1024 * 1024


def _write(path: Path, data: dict[str, Any], flags: int) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | flags, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())


def _replace(path: Path, data: dict[str, Any]) -> None:
    temp = path.with_name(f".{path.name}-{os.getpid()}")
    temp.unlink(missing_ok=True)
    _write(temp, data, os.O_EXCL)
    os.replace(temp, path)


def _note(path: Path) -> dict[str, Any] | None:
    """A small optional file. A job runs as the same user as the runner and could forge it, so
    it is information for people, never a decision."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as f:
        try:
            data = json.loads(f.read(4096))
        except (OSError, ValueError, RecursionError):
            return None
    return data if isinstance(data, dict) else None


class Spool:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.jobs = root / "jobs"

    def job(self, run: str) -> Path:
        return self.jobs / run

    # --- Studio -------------------------------------------------------------------------------

    def prepare(self, run: str) -> Path:
        """An empty folder the runner does not see yet."""
        new = self.root / f"new-{run}"
        shutil.rmtree(new, ignore_errors=True)
        (new / "work" / "in").mkdir(parents=True, mode=0o750)
        (new / "work" / "out").mkdir(mode=0o750)
        return new

    def submit(self, run: str) -> bool:
        """Hand a prepared job to the runner. False when nothing is prepared."""
        self.jobs.mkdir(mode=0o750, exist_ok=True)
        try:
            os.rename(self.root / f"new-{run}", self.job(run))
        except FileNotFoundError:
            return False
        return True

    def withdraw(self, run: str) -> bool:
        """Take back a job the runner has not started. False when it has."""
        return self._claim(run, "withdrawn")

    def cancel(self, run: str) -> None:
        (self.job(run) / "cancel").touch()

    def others(self, run: str) -> list[str]:
        """Runs of other jobs that still have a folder."""
        found = {p.name for p in self.jobs.glob("*")} if self.jobs.is_dir() else set()
        found |= {p.name.removeprefix("new-") for p in self.root.glob("new-*")}
        return sorted(found - {run})

    def remove(self, run: str) -> None:
        for path in (self.job(run), self.root / f"new-{run}"):
            shutil.rmtree(path, ignore_errors=True)

    # --- both ---------------------------------------------------------------------------------

    def state(self, run: str) -> dict[str, Any] | None:
        """None = not started. An unreadable state counts as started."""
        try:
            fd = os.open(self.job(run) / "state.json", os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None
        except OSError:
            return {"state": "running"}
        with os.fdopen(fd, "rb") as f:
            try:
                data = json.loads(f.read(MAX_STATE_BYTES))
            except ValueError:  # being written
                return {"state": "running"}
        return data if isinstance(data, dict) else {"state": "running"}

    def activity(self, run: str) -> dict[str, Any] | None:
        return _note(self.job(run) / "activity.json")

    def runner(self) -> dict[str, Any] | None:
        return _note(self.root / "runner.json")

    def _claim(self, run: str, state: str) -> bool:
        try:
            _write(self.job(run) / "state.json", {"state": state, "at": time.time()}, os.O_EXCL)
        except FileExistsError:
            return False
        return True

    # --- the runner ---------------------------------------------------------------------------

    def start(self, run: str) -> bool:
        return self._claim(run, "running")

    def report(self, run: str, activity: dict[str, Any]) -> None:
        _replace(self.job(run) / "activity.json", activity)

    def alive(self, version: str, busy: bool, mcp: list[str]) -> None:
        _replace(
            self.root / "runner.json",
            {"at": time.time(), "version": version, "busy": busy, "mcp": mcp},
        )

    def waiting(self) -> list[str]:
        """Submitted runs without a state, oldest first."""
        if not self.jobs.is_dir():
            return []
        rows = [p for p in self.jobs.iterdir() if (p / "request.json").is_file()]
        rows = [p for p in rows if not os.path.lexists(p / "state.json")]
        return [p.name for p in sorted(rows, key=lambda p: p.stat().st_mtime)]

    def end(self, run: str, **result: Any) -> None:
        job = self.job(run)
        if not job.is_dir():
            return
        _replace(job / "state.json", {"state": "ended", "at": time.time(), **result})
