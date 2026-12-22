"""Run the Phase 2 demonstration workflows (app/plugins/demos.py) against a TEST database and
print a JSON evidence report: per workflow run id, status, steps, executions, durations,
python-only, AI calls and tokens, artifacts; totals; and per-plugin reuse across workflows.

Usage (repo root, against an already migrated throwaway database):

    python scripts/ops/phase2-demo-report.py \
        --database-url postgresql+asyncpg://USER:PASS@127.0.0.1:PORT/aureon_p2demo_test

The URL may also come from TEST_DATABASE_URL. It is refused unless its host is 127.0.0.1 or
localhost AND its database name contains "test", "demo" or "p2": this script writes rows
(a runner user, workflow versions, runs, executions, an artifact) and must never touch a real
database. The URL (and its password) is never printed. Every run executes inside
`forbid_model_calls()`; an attempted model call is counted and reported, and fails the run.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import sys
import tempfile
import uuid
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sqlalchemy import select, text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from app.ai.attribution import ai_usage_for, forbid_model_calls  # noqa: E402
from app.core.config import Settings  # noqa: E402
from app.models.auth import User  # noqa: E402
from app.models.orch import OrchStep, OrchTask  # noqa: E402
from app.models.plugins import PluginExecution  # noqa: E402
from app.orchestrator.scopes import scopes_for_role  # noqa: E402
from app.plugins import catalogue, demos, metrics, registry, workflows  # noqa: E402
from app.workers.orchestrator import run_once  # noqa: E402

ALLOWED_HOSTS = {"127.0.0.1", "localhost"}
NAME_MARKERS = ("test", "demo", "p2")
RUNNER_EMAIL = "demo-runner@p2demo.invalid"
FIXTURES = ROOT / "tests" / "fixtures" / "plugins"
FINAL = ("succeeded", "failed", "cancelled")


class UnsafeDatabase(ValueError):
    pass


def check_url(raw: str) -> str:
    """The URL if it points at a local test/demo database; otherwise refuse (exit 2)."""
    try:
        url = make_url(raw)
    except Exception as exc:  # never echo the URL: it carries a password
        raise UnsafeDatabase("refused: unparseable database URL") from exc
    if not url.drivername.startswith("postgresql"):
        raise UnsafeDatabase("refused: only PostgreSQL URLs are accepted")
    if (url.host or "") not in ALLOWED_HOSTS:
        raise UnsafeDatabase("refused: database host must be 127.0.0.1 or localhost")
    name = (url.database or "").lower()
    if not any(m in name for m in NAME_MARKERS):
        raise UnsafeDatabase("refused: database name must contain 'test', 'demo' or 'p2'")
    if url.drivername != "postgresql+asyncpg":
        url = url.set(drivername="postgresql+asyncpg")
    return url.render_as_string(hide_password=False)


def contents(fixtures: Path) -> dict[str, str]:
    flights = (fixtures / "flights.json").read_text()
    return {
        demos.PRODUCTS: (fixtures / "products.csv").read_text(),
        demos.FLIGHTS: flights,
        demos.FLIGHTS_XLSX: demos.flights_xlsx_base64(flights),
        demos.CANDLES: (fixtures / "candles.csv").read_text(),
    }


def _settings(url: str, data_root: Path) -> Settings:
    return Settings(
        _env_file=None,
        ENV="test",
        DATABASE_URL=url,
        REDIS_URL="redis://127.0.0.1:1/0",  # unused by these runs
        DATA_ROOT=data_root,
        SECRET_KEY=secrets.token_urlsafe(32),
        GITHUB_TOKEN=None,
        DISCORD_WEBHOOK_URL=None,
        ANTHROPIC_API_KEY=None,
        FREEFALL_BASE_URL="",
    )


async def _runner(maker: async_sessionmaker[Any]) -> uuid.UUID:
    from app.auth.security import hash_password

    async with maker() as db, db.begin():
        user = await db.scalar(select(User).where(User.email == RUNNER_EMAIL))
        if user is None:
            user = User(
                email=RUNNER_EMAIL,
                password_hash=hash_password(secrets.token_urlsafe(24)),
                role_id=2,
            )
            db.add(user)
            await db.flush()
        uid: uuid.UUID = user.id
    return uid


def _out(execs: list[PluginExecution], plugin_id: str) -> dict[str, Any]:
    for x in reversed(execs):
        if x.plugin_id == plugin_id and x.status == "succeeded" and x.output:
            return dict(x.output)
    return {}


def domain_result(workflow_id: str, execs: list[PluginExecution]) -> dict[str, Any]:
    """The headline answer of each demo, read from the stored execution outputs."""
    try:
        if workflow_id == demos.PRODUCTS:
            rows = _out(execs, "report.json.result")["result"]["tables"]["table"]["rows"]
            top = min(rows, key=lambda r: r["price_rank"])
            return {"products_kept": len(rows), "cheapest_sku": top["sku"],
                    "cheapest_price_eur": top["price_eur"]}  # fmt: skip
        if workflow_id in (demos.FLIGHTS, demos.FLIGHTS_XLSX):
            rows = _out(execs, "analysis.score.weighted")["table"]["rows"]
            best = min(rows, key=lambda r: r["score_rank"])
            return {"flights_ranked": len(rows), "best_flight": best["id"],
                    "best_score": best["score"], "best_price_usd": best["price_usd"]}  # fmt: skip
        if workflow_id == demos.CANDLES:
            v = _out(execs, "research.ohlc.validate")
            days = _out(execs, "report.json.result")["result"]["tables"]["table"]["rows"]
            return {"ohlc_valid": v["valid"], "candles_in": v["candle_count"],
                    "daily_bars": [{k: d[k] for k in ("ts", "open", "high", "low", "close",
                                                      "volume")} for d in days]}  # fmt: skip
    except (KeyError, TypeError, ValueError):
        return {"error": "result not available"}
    return {}


def _ms(a: datetime | None, b: datetime | None) -> int | None:
    return int((b - a).total_seconds() * 1000) if a and b else None


async def run(url: str, fixtures: Path, max_passes: int) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="p2demo-") as tmp:
        root = Path(tmp)
        (root / ".spasta-data-mounted").touch()
        settings = _settings(url, root)
        engine = create_async_engine(url)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with maker() as db:
                head = await db.scalar(
                    text("SELECT version_num FROM public.aureon_alembic_version")
                )
            catalogue.install(None)
            async with maker() as db:
                await registry.sync_catalogue(db, catalogue.current().specs(), actor="demo-report")
                await db.commit()
            user_id = await _runner(maker)
            content = contents(fixtures)
            batch = uuid.uuid4().hex[:12]
            runs: dict[str, tuple[int, uuid.UUID]] = {}
            with forbid_model_calls() as guard:
                for wid in demos.DEFINITIONS:
                    async with maker() as db:
                        row, _ = await workflows.create_version(
                            db, demos.definition(wid), actor="demo-report", settings=settings
                        )
                        started = await workflows.start_run(
                            db,
                            wid,
                            row.version,
                            owner_user_id=user_id,
                            scopes=scopes_for_role("user"),
                            settings=settings,
                            idempotency_key=f"demo-report-{batch}-{wid}"[:128],
                            inputs=demos.run_inputs(wid, content[wid]),
                        )
                        await db.commit()
                        runs[wid] = (row.version, started.task.id)
                for _ in range(max_passes):
                    await run_once(maker, settings, worker_id="demo-report", freefall=None)
                    async with maker() as db:
                        st = list(
                            await db.scalars(
                                select(OrchTask.status).where(
                                    OrchTask.id.in_([r for _, r in runs.values()])
                                )
                            )
                        )
                    if all(s in FINAL for s in st):
                        break
            return await _report(maker, runs, guard.count, head)
        finally:
            catalogue.install(None)
            await engine.dispose()


async def _report(
    maker: async_sessionmaker[Any],
    runs: dict[str, tuple[int, uuid.UUID]],
    attempts: int,
    head: str | None,
) -> dict[str, Any]:
    per_wf: list[dict[str, Any]] = []
    reuse: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"workflows": set(), "executions": 0, "python_only": 0}
    )
    totals: defaultdict[str, int] = defaultdict(int)
    async with maker() as db:
        for wid, (version, run_id) in runs.items():
            task = await db.get(OrchTask, run_id)
            assert task is not None
            steps = list(await db.scalars(select(OrchStep).where(OrchStep.task_id == run_id)))
            execs = list(
                await db.scalars(
                    select(PluginExecution)
                    .where(PluginExecution.run_id == run_id)
                    .order_by(PluginExecution.started_at)
                )
            )
            ai = await ai_usage_for(db, run_id=run_id)
            artifacts = [r for x in execs for r in (x.artifact_refs or [])]
            py = all(x.python_only for x in execs) and ai.python_only
            per_wf.append(
                {
                    "workflow_id": wid,
                    "workflow_version": version,
                    "run_id": str(run_id),
                    "correlation_id": str(task.correlation_id),
                    "status": task.status,
                    "steps": len(steps),
                    "executions": len(execs),
                    "executions_succeeded": sum(x.status == "succeeded" for x in execs),
                    "run_wall_ms": _ms(task.created_at, task.finished_at),
                    "execution_ms_total": sum(x.duration_ms or 0 for x in execs),
                    "python_only": py,
                    "ai_calls": ai.calls,
                    "ai_input_tokens": ai.input_tokens,
                    "ai_output_tokens": ai.output_tokens,
                    "ai_cost_usd": str(ai.cost_usd),
                    "artifacts": artifacts,
                    "result": domain_result(wid, execs),
                    "plugins": [f"{x.plugin_id}@{x.plugin_version}" for x in execs],
                }
            )
            totals["runs"] += 1
            totals["runs_succeeded"] += task.status == "succeeded"
            totals["steps"] += len(steps)
            totals["executions"] += len(execs)
            totals["python_only_executions"] += sum(bool(x.python_only) for x in execs)
            totals["ai_calls"] += ai.calls
            totals["ai_tokens"] += ai.input_tokens + ai.output_tokens
            totals["artifacts"] += len(artifacts)
            for x in execs:
                r = reuse[f"{x.plugin_id}@{x.plugin_version}"]
                r["workflows"].add(wid)
                r["executions"] += 1
                r["python_only"] += bool(x.python_only)
        # The canonical analytics (app/plugins/metrics.py, what GET /observatory/analytics
        # serves): python-only / AI-assisted recomputed from ai.usage, tokens known-only.
        canon = await metrics.summary(db, metrics.Scope())
    plugin_reuse = [
        {
            "plugin": ref,
            "distinct_workflows": len(r["workflows"]),
            "workflows": sorted(r["workflows"]),
            "executions": r["executions"],
            "python_only": r["python_only"],
        }
        for ref, r in sorted(reuse.items(), key=lambda kv: (-len(kv[1]["workflows"]), kv[0]))
    ]
    shared = [p for p in plugin_reuse if p["distinct_workflows"] >= 2]
    return {
        "report": "phase2-demo-workflows",
        "environment": "local throwaway database",
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "alembic_head": head,
        "model_call_guard": {"attempts": attempts, "mode": "forbid_model_calls"},
        "workflows": per_wf,
        "totals": {
            **totals,
            "ai_assisted_executions": totals["executions"] - totals["python_only_executions"],
            "distinct_plugins": len(plugin_reuse),
            "plugins_used_by_2plus_workflows": len(shared),
            "plugins_shared_by_definition": len(demos.shared_plugins()),
        },
        "plugin_reuse": plugin_reuse,
        "analytics": {
            "executions": canon.totals.ran,
            "python_only": canon.totals.python_only,
            "ai_assisted": canon.totals.ai_assisted,
            "ai_dependency_ratio": canon.ai_dependency_ratio,
            "ai_calls": canon.ai_calls,
            "ai_known_input_tokens": canon.ai_input_tokens,
            "ai_known_output_tokens": canon.ai_output_tokens,
            "ai_unknown_token_calls": canon.ai_unknown_token_calls,
            "ai_cost_known_usd": str(canon.ai_cost_known_usd),
            "ai_cost_unknown_calls": canon.ai_cost_unknown_calls,
            "estimated_avoided_ai_calls": {
                "value": canon.estimated_avoided_ai_calls,
                "label": "estimate",
            },
        },
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--database-url", default=os.environ.get("TEST_DATABASE_URL"))
    ap.add_argument("--fixtures", type=Path, default=FIXTURES)
    ap.add_argument("--max-passes", type=int, default=100)
    args = ap.parse_args(argv)
    if not args.database_url:
        print("refused: give --database-url or TEST_DATABASE_URL", file=sys.stderr)
        return 2
    try:
        url = check_url(args.database_url)
    except UnsafeDatabase as exc:
        print(str(exc), file=sys.stderr)
        return 2
    import structlog

    # stdout carries only the JSON report; worker logs go to stderr.
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=sys.stderr))
    try:
        report = asyncio.run(run(url, args.fixtures, args.max_passes))
    except Exception as exc:  # the class only: messages can carry connection details
        print(f"failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=False))
    ok = (
        report["model_call_guard"]["attempts"] == 0
        and report["totals"]["runs_succeeded"] == report["totals"]["runs"]
        and report["totals"]["ai_calls"] == 0
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
