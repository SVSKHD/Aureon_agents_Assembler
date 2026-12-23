"""Phase 1 stabilization (docs/ops/phase1-stabilization-runbook.md), the parts that need no
database: registry write failures are observable, the coding worker says it has no model,
backtest lease maintenance, the deploy poller follows dev02, the orchestrator worker's
liveness file."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest

from app.agents.registry import CLAUDE, AgentRegistry, Heartbeat
from app.core.config import Settings
from app.services import coding
from app.workers import coding as coding_worker
from app.workers import research as research_worker

ROOT = Path(__file__).resolve().parents[1]


class _DownMaker:
    """A sessionmaker whose database is down."""

    def __call__(self) -> Any:
        raise ConnectionError("db down")


async def test_failed_registry_writes_are_counted_logged_and_still_raised(
    capsys: pytest.CaptureFixture[str],
) -> None:
    reg = AgentRegistry(_DownMaker())  # type: ignore[arg-type]
    assert reg.write_failure_summary() is None
    with pytest.raises(ConnectionError):
        await reg.log("research", "error", "boom")
    with pytest.raises(ConnectionError):
        await reg.record_run("research", "t", "failed", 1)
    with pytest.raises(ConnectionError):
        await reg.log("research", "error", "again")
    summary = reg.write_failure_summary()
    assert summary is not None
    assert summary["total"] == 3 and summary["by_op"] == {"log": 2, "record_run": 1}
    assert summary["last_error"] == "log: ConnectionError" and summary["last_failed_at"]
    out = capsys.readouterr()
    assert "agent_registry_write_failed" in out.out + out.err


async def test_heartbeat_details_carry_the_failure_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AUREON_HEARTBEAT_FILE", str(tmp_path / "hb"))
    sent: list[dict[str, Any] | None] = []

    class Reg(AgentRegistry):
        async def register(self, spec: Any, details: dict[str, Any] | None = None) -> bool:
            return False

        async def heartbeat(
            self, agent_id: str, state: str, details: dict[str, Any] | None = None
        ) -> bool:
            sent.append(details)
            return False

    reg = Reg(_DownMaker())  # type: ignore[arg-type]
    hb = Heartbeat(reg, CLAUDE, 1, lambda: ("idle", {"queue": 0}))
    await hb.beat()  # registers
    await hb.beat()
    assert sent[-1] == {"queue": 0}  # nothing failed: details unchanged
    with pytest.raises(ConnectionError):
        await reg.log("claude", "error", "x")
    await hb.beat()
    assert sent[-1] is not None and sent[-1]["queue"] == 0
    assert sent[-1]["registry_write_failures"]["by_op"] == {"log": 1}


def test_coding_worker_heartbeat_says_it_has_no_model() -> None:
    off = coding_worker.model_status(None, "qwen2.5-coder:7b")
    assert off["code_tasks"] == "disabled" and off["model_client"] is None
    assert off["disabled"] == coding.NO_MODEL and off["configured_model"] == "qwen2.5-coder:7b"
    on = coding_worker.model_status(object(), "m")
    assert on["code_tasks"] == "enabled" and on["disabled"] is None
    src = (ROOT / "app" / "workers" / "coding.py").read_text()
    assert "**model_status(ollama, cfg.model)" in src


async def test_backtest_maintenance_renews_drops_lost_and_counts(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = research_worker.ResearchWorker(settings, None, {})  # type: ignore[arg-type]
    kept, lost = uuid.uuid4(), uuid.uuid4()
    w.held_backtests |= {kept, lost}
    calls: dict[str, Any] = {}

    async def renew(_m: Any, ids: list[uuid.UUID], **kw: Any) -> set[uuid.UUID]:
        calls["renew"] = (set(ids), kw["worker_id"])
        return {kept}

    async def sweep(_m: Any, _s: Any) -> dict[str, int]:
        return {"requeued": 2, "failed": 1}

    monkeypatch.setattr(research_worker.research, "renew_backtest_leases", renew)
    monkeypatch.setattr(research_worker.research, "recover_stale_backtests", sweep)
    await w.backtest_maintenance()
    assert calls["renew"] == ({kept, lost}, w.worker_id)
    assert w.held_backtests == {kept}
    _, details = w.lane(research_worker.BACKTEST).state()
    assert details["recovered_requeued"] == 2 and details["recovered_failed"] == 1

    async def broken(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError

    monkeypatch.setattr(research_worker.research, "renew_backtest_leases", broken)
    await w.backtest_maintenance()  # never raises: counted, retried next pass
    assert w.lane(research_worker.BACKTEST).state()[1]["lease_errors"] == 1


def test_worker_ids_differ_across_restarts(settings: Settings) -> None:
    a = research_worker.ResearchWorker(settings, None, {})  # type: ignore[arg-type]
    b = research_worker.ResearchWorker(settings, None, {})  # type: ignore[arg-type]
    assert a.worker_id != b.worker_id and len(a.worker_id) <= 64


def test_deploy_poll_follows_dev02_and_is_worktree_safe() -> None:
    src = (ROOT / "scripts" / "ops" / "deploy-poll.sh").read_text()
    assert '"frontend|${FRONTEND_DIR:-/srv/projects/ASTRA-FRONTEND-dev02}|' in src
    assert "${FRONTEND_BRANCH:-dev02}" in src and "|dev01" not in src
    assert "rev-parse --is-inside-work-tree" in src
    assert 'DEPLOY_BRANCH="$branch" DEPLOY_TAG=frontend' in src
    unit = (ROOT / "deploy" / "systemd" / "aureon-deploy.service").read_text()
    assert "dev01" not in unit


def test_orchestrator_worker_touches_its_liveness_file() -> None:
    src = (ROOT / "app" / "workers" / "orchestrator.py").read_text()
    loop = src.split("while not stopping.is_set():", 1)[1]
    # Phase 3: a pass is the legacy pass plus the graph pool fill (was `run_once`)
    assert loop.index("touch_heartbeat_file") > loop.index("await pool.fill(")
    assert loop.index("await pool.fill(") > loop.index("await legacy_pass(")
    assert loop.index("touch_heartbeat_file") < loop.index("except Exception")
