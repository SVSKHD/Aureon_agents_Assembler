# ruff: noqa: F811  (the shared `gctx` fixture is imported, then requested by name)
"""Demo D: failure and recovery with REAL process termination.

Workers are separate OS processes (tests/recovery_worker.py: the production GraphPool, lease
heartbeat, lease-expiry recovery and shutdown drain) against the test database.

1. SIGKILL a worker while a step that has checkpointed and committed a side effect is still
   working. A second worker recovers the expired lease, the step resumes from its checkpoint,
   the remaining steps complete, independent finished steps are not re-run, and the side
   effect exists exactly once (one line in the effect file, one committed ledger row).
2. SIGSTOP a worker mid-step until its lease expires and another worker finishes the step,
   then SIGCONT it: its late result is discarded by fencing.
3. SIGTERM a worker mid-step: after the grace period the step's lease is released (not
   counted as an attempt) and another worker completes it.

Measured timings are printed (`DEMO_D ...`) for docs/platform/phase3-notes/engine.md."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from app.models.orch import OrchTask
from app.models.plugins import PluginExecution
from app.orchestrator import side_effects as ledger
from tests.graph_kit import (
    GCtx,
    definition,
    events,
    exec_output,
    gctx,  # noqa: F401  (fixture)
    publish,
    start,
    step,
    steps_by_key,
)

pytestmark = pytest.mark.db

ROOT = Path(__file__).resolve().parents[1]
LEASE = 15  # the minimum ORCH_STEP_LEASE_SECONDS


IMAGE = "python:3.12-slim"
SITE = Path(sys.prefix) / "lib" / f"python{sys.version_info[0]}.{sys.version_info[1]}"


def _docker_ready() -> bool:
    try:
        r = subprocess.run(
            ["docker", "image", "inspect", IMAGE], capture_output=True, timeout=20, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and sys.version_info[:2] == (3, 12)


class Worker:
    """A worker process on the host, or (container=True) inside a throwaway, locked-down
    python:3.12-slim container created by this test: read-only root and source, no
    capabilities, no privilege escalation, non-root, CPU/memory capped. Only the test's tmp
    directory is writable (the effect file and data root live there)."""

    def __init__(
        self, ctx: GCtx, name: str, tmp: Path, *, container: bool = False, **env: str
    ) -> None:
        self.name = name
        self.log = tmp / f"worker-{name}.log"
        self.container = f"p3-engine-demo-d-{uuid.uuid4().hex[:8]}" if container else None
        argv = ["-m", "tests.recovery_worker", "--worker-id", name, "--data-root", str(tmp)]
        argv += ["--lease", str(LEASE)]
        if self.container:
            cmd = [
                "docker",
                "run",
                "--rm",
                "--name",
                self.container,
                "--network",
                "host",  # the test database listens on 127.0.0.1 only
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--user",
                f"{os.getuid()}:{os.getgid()}",
                "--memory",
                "256m",
                "--cpus",
                "0.5",
                "--pids-limit",
                "64",
                "-v",
                f"{ROOT}:/src:ro",
                "-v",
                f"{SITE / 'site-packages'}:/sp:ro",
                "-v",
                f"{tmp}:{tmp}",
                "-e",
                "PYTHONPATH=/src:/sp",
                "-e",
                "PYTHONDONTWRITEBYTECODE=1",
                "-e",
                f"TEST_DATABASE_URL={ctx.url}",
                *[a for k, v in env.items() for a in ("-e", f"{k}={v}")],
                "-w",
                "/src",
                IMAGE,
                "python",
                *argv,
            ]
            e = dict(os.environ)
        else:
            cmd = [sys.executable, *argv]
            e = {**os.environ, "PYTHONPATH": str(ROOT), "TEST_DATABASE_URL": ctx.url, **env}
        self.proc = subprocess.Popen(
            cmd, cwd=ROOT, env=e, stdout=self.log.open("w"), stderr=subprocess.STDOUT
        )

    def kill_container(self) -> None:
        assert self.container
        subprocess.run(["docker", "kill", self.container], check=True, timeout=30)

    @property
    def pid(self) -> int:
        return self.proc.pid

    def wait_ready(self, timeout: float = 30) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if "READY" in self.log.read_text():
                return
            assert self.proc.poll() is None, self.log.read_text()
            time.sleep(0.1)
        raise AssertionError(f"worker {self.name} not ready")

    def signal(self, sig: int) -> None:
        self.proc.send_signal(sig)

    def stop(self) -> None:
        if self.container:
            subprocess.run(
                ["docker", "rm", "-f", self.container], capture_output=True, timeout=30, check=False
            )
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=30)


@pytest.fixture
def workers(gctx: GCtx, tmp_path: Path) -> Iterator[Callable[..., Worker]]:
    started: list[Worker] = []

    def spawn(name: str, *, container: bool = False, **env: str) -> Worker:
        w = Worker(gctx, name, tmp_path, container=container, **env)
        started.append(w)
        w.wait_ready(90 if container else 30)
        return w

    yield spawn
    for w in started:  # only the processes this test started
        if w.proc.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(w.pid, signal.SIGCONT)
        w.stop()


async def _until(
    check: Callable[[], Awaitable[Any]], within: float, what: str, every: float = 0.1
) -> Any:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        got = await check()
        if got:
            return got
        await asyncio.sleep(every)
    raise AssertionError(f"timed out waiting for {what}")


async def _task(ctx: GCtx, task_id: uuid.UUID) -> OrchTask:
    async with ctx.maker() as db:
        t = await db.get(OrchTask, task_id, populate_existing=True)
        assert t is not None
        return t


async def _execs(ctx: GCtx, task_id: uuid.UUID) -> list[PluginExecution]:
    async with ctx.maker() as db:
        return list(
            await db.scalars(
                select(PluginExecution)
                .where(PluginExecution.run_id == task_id)
                .order_by(PluginExecution.started_at)
            )
        )


def _measure(name: str, **values: Any) -> None:
    print(f"DEMO_D {name} {json.dumps(values, sort_keys=True)}", flush=True)


RETRY = {"max_attempts": 3, "backoff_seconds": 0}


async def test_sigkill_mid_step_recovers_from_checkpoint(
    gctx: GCtx, workers: Callable[..., Worker], tmp_path: Path
) -> None:
    fx = tmp_path / "notify.log"
    defn = definition(
        "demo.d.recovery",
        [
            step("prep", "test.graph.add", inputs={"x": 1}),
            step("indep", "test.graph.sleep_echo", inputs={"seconds": 0.2, "value": 7}),
            step(
                "work",
                "test.graph.ckpt_effect",
                depends_on=["prep"],
                inputs={"effect_file": str(fx), "work_seconds": 6, "label": "notify"},
                retry=RETRY,
            ),
            step("after", "test.graph.add", depends_on=["work", "indep"], inputs={"x": 2}),
        ],
        max_parallel=4,
    )
    await publish(gctx, defn)
    task = await start(gctx, defn["id"])
    a = workers("A")

    async def effect_committed_and_working() -> bool:
        s = await steps_by_key(gctx, task.id)
        return (
            s["work"].status == "running"
            and s["work"].checkpoint_seq >= 2
            and s["indep"].status == "succeeded"
        )

    await _until(effect_committed_and_working, 60, "the side effect to commit")
    await asyncio.sleep(1.0)  # well inside the 6 s work phase
    a.signal(signal.SIGKILL)
    killed_at = time.time()
    a.proc.wait(timeout=10)
    assert a.proc.returncode == -signal.SIGKILL
    s = await steps_by_key(gctx, task.id)
    assert s["work"].status == "running" and s["work"].lease_owner == "A"  # orphaned

    b = workers("B")
    done = await _until(
        lambda: _done(gctx, task.id), LEASE + 60, "the run to finish after recovery"
    )
    assert done.status == "succeeded", done.status
    assert b.proc.poll() is None  # B is still healthy

    s = await steps_by_key(gctx, task.id)
    out = await exec_output(gctx, s["work"])
    assert out["resumed_from"] == 2  # resumed after the side-effect checkpoint
    assert out["phases"] == ["prepared", "effect_done", "worked"]
    assert out["pid"] == b.pid
    # exactly one side effect, performed by the killed worker, reused by the recovery
    lines = fx.read_text().splitlines()
    assert lines == [f"notify pid={a.pid}"]
    assert out["effect"]["pid"] == a.pid
    async with gctx.maker() as db:
        rows = await ledger.for_task(db, task.id)
    assert [(r.status, r.idempotency_key.rsplit(":", 1)[-1]) for r in rows] == [
        ("committed", "notify")
    ]
    assert rows[0].fence == 1  # committed by attempt 1, never re-done
    # independent finished steps were not re-run; the killed attempt is closed honestly
    execs = await _execs(gctx, task.id)
    by_step: dict[uuid.UUID, list[PluginExecution]] = {}
    for x in execs:
        by_step.setdefault(x.step_id, []).append(x)  # type: ignore[arg-type]
    assert len(by_step[s["prep"].id]) == 1 and len(by_step[s["indep"].id]) == 1
    killed, resumed = by_step[s["work"].id]
    assert (killed.status, killed.error_code, killed.worker_id, killed.fence) == (
        "timed_out",
        "worker_lost",
        "A",
        1,
    )
    assert (resumed.status, resumed.worker_id, resumed.fence) == ("succeeded", "B", 2)
    assert s["work"].attempt == 2 and s["after"].status == "succeeded"
    expired = await events(gctx, task.id, "lease_expired")
    assert [(e.detail["step"], e.detail["owner"]) for e in expired] == [("work", "A")]
    saved = await events(gctx, task.id, "checkpoint_saved")
    assert [e.detail["fence"] for e in saved] == [1, 1, 2]  # 2 before the kill, 1 after
    recovered_at = expired[0].created_at.timestamp()
    finished_at = done.finished_at.timestamp() if done.finished_at else time.time()
    _measure(
        "sigkill",
        lease_seconds=LEASE,
        kill_to_lease_expired_s=round(recovered_at - killed_at, 2),
        kill_to_run_succeeded_s=round(finished_at - killed_at, 2),
        resumed_attempt_ms=resumed.duration_ms,
    )


async def _done(ctx: GCtx, task_id: uuid.UUID) -> OrchTask | None:
    t = await _task(ctx, task_id)
    return t if t.status in ("succeeded", "failed", "cancelled") else None


async def test_sigstop_late_result_is_discarded(gctx: GCtx, workers: Callable[..., Worker]) -> None:
    defn = definition(
        "demo.d.fencing",
        [step("slow", "test.graph.sleep_echo", inputs={"seconds": 4, "value": 1}, retry=RETRY)],
    )
    await publish(gctx, defn)
    task = await start(gctx, defn["id"])
    c = workers("C")

    async def running_on_c() -> bool:
        execs = await _execs(gctx, task.id)
        return bool(execs) and execs[0].status == "running"

    await _until(running_on_c, 30, "the step to start on C")
    c.signal(signal.SIGSTOP)  # frozen: no heartbeat, no result
    stopped_at = time.time()
    d = workers("D")
    done = await _until(lambda: _done(gctx, task.id), LEASE + 60, "D to finish the step")
    assert done.status == "succeeded"
    s = (await steps_by_key(gctx, task.id))["slow"]
    out = await exec_output(gctx, s)
    assert out["pid"] == d.pid and s.fence == 2
    c.signal(signal.SIGCONT)
    late = await _until(
        lambda: events(gctx, task.id, "late_result_discarded"), 60, "C's late result"
    )
    assert [(e.detail["fence"], e.detail["current_fence"]) for e in late] == [(1, 2)]
    assert late[0].actor == "worker:C"
    s2 = (await steps_by_key(gctx, task.id))["slow"]
    assert s2.status == "succeeded" and s2.output == s.output  # unchanged by C
    assert (await exec_output(gctx, s2))["pid"] == d.pid
    t = await _task(gctx, task.id)
    assert t.status == "succeeded" and t.finished_at == done.finished_at
    first = (await _execs(gctx, task.id))[0]
    assert first.worker_id == "C" and first.status == "timed_out"  # closed by recovery
    _measure(
        "sigstop",
        lease_seconds=LEASE,
        stop_to_run_succeeded_s=round(
            (done.finished_at.timestamp() if done.finished_at else 0) - stopped_at, 2
        ),
    )


async def test_sigterm_releases_the_lease_after_grace(
    gctx: GCtx, workers: Callable[..., Worker]
) -> None:
    defn = definition(
        "demo.d.shutdown",
        [step("slow", "test.graph.sleep_echo", inputs={"seconds": 8, "value": 3})],
    )
    await publish(gctx, defn)
    task = await start(gctx, defn["id"])
    e = workers("E", ORCH_GRAPH_SHUTDOWN_GRACE_SECONDS="1")

    async def running() -> bool:
        execs = await _execs(gctx, task.id)
        return bool(execs) and execs[0].status == "running"

    await _until(running, 30, "the step to start on E")
    e.signal(signal.SIGTERM)
    t0 = time.monotonic()
    released = await _until(
        lambda: events(gctx, task.id, "lease_released"), 30, "the lease to be released"
    )
    release_s = time.monotonic() - t0
    assert released[0].detail["reason"] == "shutdown" and released[0].detail["started"]
    s = (await steps_by_key(gctx, task.id))["slow"]
    assert s.status == "pending" and s.attempt == 0 and s.lease_owner is None
    e.proc.wait(timeout=30)
    assert e.proc.returncode == 0, e.log.read_text()
    assert "STOPPED" in e.log.read_text()
    workers("F")
    done = await _until(lambda: _done(gctx, task.id), 60, "F to finish the step")
    assert done.status == "succeeded"
    execs = await _execs(gctx, task.id)
    assert [(x.worker_id, x.status) for x in execs] == [("E", "cancelled"), ("F", "succeeded")]
    s = (await steps_by_key(gctx, task.id))["slow"]
    assert s.attempt == 1 and s.fence == 2  # the released attempt was not counted
    _measure(
        "sigterm", grace_s=1, cancel_grace_s=5, sigterm_to_lease_released_s=round(release_s, 2)
    )


@pytest.mark.skipif(not _docker_ready(), reason=f"docker or the local {IMAGE} image is missing")
async def test_container_kill_mid_step_recovers(
    gctx: GCtx, workers: Callable[..., Worker], tmp_path: Path
) -> None:
    """The same as the SIGKILL scenario, but the first worker runs in its own container and
    the whole container is killed (`docker kill`). Never pulls an image; touches only the
    container it creates."""
    fx = tmp_path / "notify.log"
    defn = definition(
        "demo.d.container",
        [
            step("indep", "test.graph.add", inputs={"x": 5}),
            step(
                "work",
                "test.graph.ckpt_effect",
                inputs={"effect_file": str(fx), "work_seconds": 6, "label": "ctr"},
                retry=RETRY,
            ),
        ],
    )
    await publish(gctx, defn)
    task = await start(gctx, defn["id"])
    a = workers("A", container=True)

    async def effect_committed() -> bool:
        s = await steps_by_key(gctx, task.id)
        return s["work"].status == "running" and s["work"].checkpoint_seq >= 2

    await _until(effect_committed, 90, "the side effect to commit in the container")
    await asyncio.sleep(1.0)
    a.kill_container()
    killed_at = time.time()
    a.proc.wait(timeout=30)
    workers("B")
    done = await _until(lambda: _done(gctx, task.id), LEASE + 60, "recovery on the host")
    assert done.status == "succeeded"
    s = await steps_by_key(gctx, task.id)
    out = await exec_output(gctx, s["work"])
    assert out["resumed_from"] == 2 and out["phases"] == ["prepared", "effect_done", "worked"]
    lines = fx.read_text().splitlines()
    assert len(lines) == 1 and lines[0].startswith("ctr pid=")
    assert out["effect"]["line"] == lines[0]  # reused from the ledger, not re-performed
    async with gctx.maker() as db:
        rows = await ledger.for_task(db, task.id)
    assert [r.status for r in rows] == ["committed"]
    execs = await _execs(gctx, task.id)
    work = [x for x in execs if x.step_id == s["work"].id]
    assert [(x.worker_id, x.status) for x in work] == [("A", "timed_out"), ("B", "succeeded")]
    assert len([x for x in execs if x.step_id == s["indep"].id]) == 1
    _measure(
        "container_kill",
        lease_seconds=LEASE,
        kill_to_run_succeeded_s=round(
            (done.finished_at.timestamp() if done.finished_at else 0) - killed_at, 2
        ),
    )
