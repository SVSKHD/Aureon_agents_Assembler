"""Scheduler worker: runs code-registered tasks on cron schedules with retry + backoff.

    python -m app.workers.scheduler

- Jobs live in agents.scheduled_jobs. Postgres holds next_run_at, the retry attempt,
  failure counts and a lease (`locked_until`), so restarts lose nothing and a crashed run
  becomes due again once its lease expires.
- A job names a task in TASKS below. It is never a command line, so nothing arbitrary can be
  scheduled through the DB.
- On failure a job retries after retry_backoff_seconds * 2^(attempt-1) (capped at 1 h), up to
  max_retries times, then waits for its next cron slot. Every execution writes an agent_run
  and agent_log rows.
- Pausing the job, or the `scheduler` agent itself, stops new executions.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from croniter import croniter
from redis.asyncio import Redis
from sqlalchemy import delete, exists, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.registry import GITHUB, SCHEDULER, AgentRegistry, Heartbeat
from app.agents.trading.base import BrokerAdapter
from app.agents.trading.dhan import build_dhan_adapter
from app.agents.trading.dhan.adapter import DhanAdapter
from app.agents.trading.mt5 import build_mt5_adapter
from app.agents.trading.mt5.adapter import MT5Adapter
from app.agents.trading.types import Timeframe
from app.ai.gateway import ClaudeGateway
from app.core.config import Settings
from app.core.logging import configure_logging, get_logger
from app.db.session import build_engine, build_sessionmaker
from app.integrations.github import build_github_client
from app.integrations.github.client import GitHubClient, GitHubError
from app.models.agents import Agent, AgentLog, AgentRun, ScheduledJob
from app.models.auth import UserSession
from app.models.brokers import DhanInstrumentSyncRun
from app.models.finance import FinanceTombstone
from app.models.trading import BrokerAccount
from app.services import (
    alerts,
    app_settings,
    audit,
    devops,
    dhan_auto_login,
    dhan_connection,
    dhan_monitor,
    dhan_sync,
    github,
    github_actions,
    incidents,
    market_data,
    mt5_ingest,
    mt5_records,
    mt5_sync,
    news,
    paper,
    portfolio_map,
    repair_recovery,
    repairs,
    stock_signals,
)
from app.services.approvals import ApprovalGate

log = get_logger("worker.scheduler")
MAX_BACKOFF_SECONDS = 3600
# Settings this worker re-execs on (docs/settings.md). Its Claude gateway reads the budget caps
# from the settings it was built with, so KRATOS_AI_BUDGET_POLICY is here too: with a stale
# policy this process would count metered KRATOS spend against the shared monthly cap (docs/39).
RELOAD_PREFIXES = (
    "DHAN_",
    "GITHUB_",
    "DISCORD_",
    "MT5_",
    "ANTHROPIC_",
    "AI_",
    "KRATOS_AI_BUDGET_POLICY",
)


@dataclass
class TaskContext:
    settings: Settings
    maker: async_sessionmaker[AsyncSession]
    # The Claude gateway (app/ai/gateway.py) for the scheduled reports; None in most tests.
    ai: Any | None
    dhan: DhanAdapter | None = None
    mt5: MT5Adapter | None = None
    redis: Redis | None = None
    github: GitHubClient | None = None
    http: httpx.AsyncClient | None = None
    docker_probe: incidents.DockerProbe | None = None


TaskFn = Callable[[TaskContext], Awaitable[dict[str, Any]]]


# --- built-in tasks -----------------------------------------------------------------------


async def purge_agent_history(ctx: TaskContext) -> dict[str, Any]:
    """Old agent logs/runs, and finance delete tombstones past their retention."""
    logs_cutoff = func.now() - timedelta(days=ctx.settings.AGENT_LOG_RETENTION_DAYS)
    runs_cutoff = func.now() - timedelta(days=ctx.settings.AGENT_RUN_RETENTION_DAYS)
    tomb_cutoff = func.now() - timedelta(days=ctx.settings.FINANCE_TOMBSTONE_RETENTION_DAYS)
    async with ctx.maker() as db, db.begin():
        logs = await db.execute(delete(AgentLog).where(AgentLog.created_at < logs_cutoff))
        runs = await db.execute(
            delete(AgentRun).where(AgentRun.started_at < runs_cutoff, AgentRun.status != "running")
        )
        tombs = await db.execute(
            delete(FinanceTombstone).where(FinanceTombstone.deleted_at < tomb_cutoff)
        )
    return {
        "logs_deleted": logs.rowcount,  # type: ignore[attr-defined]
        "runs_deleted": runs.rowcount,  # type: ignore[attr-defined]
        "tombstones_deleted": tombs.rowcount,  # type: ignore[attr-defined]
    }


async def runtime_retention(ctx: TaskContext) -> dict[str, Any]:
    """Phase 3 execution-history retention (app/services/runtime_retention.py): old
    plugins.executions and old finished orch runs, batched and bounded, protecting anything an
    active run or an open side-effect ledger row needs. No-op unless
    RETENTION_CLEANUP_ENABLED."""
    from app.services import runtime_retention as rr

    result = await rr.purge_history(ctx.maker, ctx.settings)
    return dict(result.__dict__)


async def news_pull(ctx: TaskContext) -> dict[str, Any]:
    """Pull NEWS_FEED_URLS into astra_documents namespace forex (no-op when empty)."""
    async with ctx.maker() as db, db.begin():
        return await news.pull(db, ctx.settings)


async def purge_expired_sessions(ctx: TaskContext) -> dict[str, Any]:
    cutoff = func.now() - timedelta(days=7)
    async with ctx.maker() as db, db.begin():
        res = await db.execute(
            delete(UserSession).where(
                (UserSession.expires_at < cutoff) | (UserSession.revoked_at < cutoff)
            )
        )
    return {"sessions_deleted": res.rowcount}  # type: ignore[attr-defined]


async def ai_daily_report(ctx: TaskContext) -> dict[str, Any]:
    from app.ai.reports import run_report

    if ctx.ai is None:
        raise RuntimeError("Claude gateway not configured")
    return await run_report(ctx.ai, ctx.maker, ctx.settings, "daily")


async def ai_weekly_review(ctx: TaskContext) -> dict[str, Any]:
    from app.ai.reports import run_report

    if ctx.ai is None:
        raise RuntimeError("Claude gateway not configured")
    return await run_report(ctx.ai, ctx.maker, ctx.settings, "weekly")


def _dhan(ctx: TaskContext) -> DhanAdapter:
    if ctx.dhan is None:
        raise RuntimeError(
            "Dhan is not configured (DHAN_CLIENT_ID + a Dhan login or DHAN_ACCESS_TOKEN)"
        )
    return ctx.dhan


async def dhan_refresh_instruments(ctx: TaskContext) -> dict[str, Any]:
    """The instrument master is a public file: no Dhan session is needed, so the refresh runs
    even while the token is expired or missing (docs/35-market-data.md)."""
    s = ctx.settings
    return await dhan_sync.sync_instruments(
        ctx.maker,
        ctx.dhan,
        url=s.DHAN_INSTRUMENT_CSV_URL,
        segments=s.DHAN_INSTRUMENT_SEGMENTS,
    )


async def dhan_reconcile(ctx: TaskContext) -> dict[str, Any]:
    """Reconcile every active Dhan account for the configured client; warn on token expiry."""
    adapter = _dhan(ctx)
    health = await adapter.health()
    out: dict[str, Any] = {"token_ok": health.ok}
    if health.credentials_expire_at is not None:
        left = health.credentials_expire_at - datetime.now(UTC)
        out["token_hours_left"] = round(left.total_seconds() / 3600, 2)
    if health.detail:
        # The admin notification: visible in GET /api/agents/scheduler/logs and account health.
        await AgentRegistry(ctx.maker).log(
            SCHEDULER.id, "warning" if health.ok else "error", f"Dhan: {health.detail}"
        )
    if not health.ok:
        raise RuntimeError(f"Dhan credentials unusable: {health.detail}")
    accounts = await dhan_sync.dhan_accounts(ctx.maker, adapter.client.client_id)
    out["accounts"] = [await dhan_sync.reconcile_account(ctx.maker, adapter, a) for a in accounts]
    return out


async def dhan_session_check(ctx: TaskContext) -> dict[str, Any]:
    """Verify the Dhan credential in use with GET /profile and store the result in
    dhan.connections (docs/28). An outage never downgrades the stored verdict."""
    v = await dhan_connection.verify_current(ctx.settings)
    async with ctx.maker() as db, db.begin():
        rec = await dhan_connection.record(db, ctx.settings, v)
        if rec is not None and (rec.changed or rec.replaced):
            audit.record(
                db,
                "dhan_connection_changed",
                repairs.SYSTEM_CLIENT,
                details={
                    "from": rec.previous_status,
                    "to": rec.row.status,
                    "outcome": v.outcome,
                    "source": v.source,
                    "credential_replaced": rec.replaced,
                },
            )
    return {
        "outcome": v.outcome,
        "status": rec.row.status if rec else None,
        "error_code": v.error_code,
    }


async def dhan_auto_login_job(ctx: TaskContext) -> dict[str, Any]:
    """Log in to Dhan with PIN + TOTP when the session is missing or about to expire
    (app/services/dhan_auto_login.py). A refusal is not retried until the PIN or secret
    changes; a failure raises so it shows on the job and in the scheduler logs."""
    if ctx.redis is None:
        raise RuntimeError("Redis is required for the Dhan automatic login")
    http = ctx.http or httpx.AsyncClient(timeout=ctx.settings.DHAN_HTTP_TIMEOUT)
    try:
        res = await dhan_auto_login.run(ctx.maker, ctx.settings, ctx.redis, http)
    finally:
        if ctx.http is None:
            await http.aclose()
    if res.outcome in ("failed", "blocked"):
        await AgentRegistry(ctx.maker).log(
            SCHEDULER.id, "error", f"Dhan automatic login {res.outcome}: {res.code}"
        )
        raise RuntimeError(f"Dhan automatic login {res.outcome}: {res.code}")
    return res.as_dict()


async def dhan_monitor_job(ctx: TaskContext) -> dict[str, Any]:
    """Auth, Redis, feed, subscriptions, staleness -> incidents (source `dhan`)."""
    return await dhan_monitor.run(ctx.maker, ctx.settings, ctx.redis)


async def dhan_backfill_candles(ctx: TaskContext) -> dict[str, Any]:
    s = ctx.settings
    tfs = [Timeframe(t) for t in s.DHAN_BACKFILL_TIMEFRAMES]
    return await dhan_sync.backfill_candles(
        ctx.maker, _dhan(ctx), s.DHAN_BACKFILL_INSTRUMENTS, tfs, s.DHAN_BACKFILL_DAYS
    )


async def dhan_universe_backfill(ctx: TaskContext) -> dict[str, Any]:
    """Queue history for DHAN_UNIVERSE_BACKFILL universes (docs/35-market-data.md). Only
    enqueues: the research worker's candle-backfill lane does the rate-limited Dhan calls,
    and each request fetches only bars newer than the newest stored one."""
    return await market_data.enqueue_universes(ctx.maker, ctx.settings)


async def stock_signals_scan(ctx: TaskContext) -> dict[str, Any]:
    """Safety net for the research worker's candle-close trigger (docs/37): queue the run for
    each configured timeframe's newest close. Idempotent (one run per timeframe and close);
    the research worker's stock-signals lane does the work."""
    queued = await stock_signals.queue_due_runs(ctx.maker, ctx.settings)
    return {"queued": len(queued)}


def _signals_tf(settings: Settings) -> str:
    tfs = settings.STOCK_SIGNALS_TIMEFRAMES
    return "15m" if "15m" in tfs else tfs[0]


async def stock_signals_premarket(ctx: TaskContext) -> dict[str, Any]:
    """08:45 IST: the previous session's signal states of every held instrument."""
    return await portfolio_map.premarket_review(ctx.maker, ctx.settings, _signals_tf(ctx.settings))


async def stock_signals_eod(ctx: TaskContext) -> dict[str, Any]:
    """15:45 IST: the day's crossovers and confirmations; queues the daily run when 1d is on."""
    out = await stock_signals.day_summary(ctx.maker, ctx.settings)
    out["queued"] = len(await stock_signals.queue_due_runs(ctx.maker, ctx.settings))
    return out


async def stock_signals_weekly(ctx: TaskContext) -> dict[str, Any]:
    """Friday after the close: replacement candidates for each holder (advisory, once a week)."""
    week = datetime.now(UTC).astimezone(ZoneInfo("Asia/Kolkata")).strftime("%G-W%V")
    sent = await portfolio_map.notify_candidates(
        ctx.maker, ctx.settings, _signals_tf(ctx.settings), week
    )
    return {"week": week, "notifications": sent}


async def mt5_sync_status(ctx: TaskContext) -> dict[str, Any]:
    """Read the MT5 bot's status export once and store heartbeat, logs, signals, positions."""
    if ctx.mt5 is None:
        raise RuntimeError("MT5 bot export is not configured (MT5_STATUS_FILE / MT5_STATUS_URL)")
    return await mt5_sync.sync_status(ctx.maker, ctx.mt5, ctx.settings)


async def mt5_ingest_watch(ctx: TaskContext) -> dict[str, Any]:
    """Push mode: open a stale_heartbeat failure when the bot stopped pushing."""
    return await mt5_ingest.watch(ctx.maker, ctx.settings)


async def mt5_ingest_purge(ctx: TaskContext) -> dict[str, Any]:
    """Push mode retention: candles, events, push ids, resolved failures. Also mt5.records
    when MT5_RECORDS_RETENTION_DAYS > 0 (docs/36; 0 keeps them forever, bars never go)."""
    s = ctx.settings
    out: dict[str, Any] = await mt5_ingest.purge(ctx.maker, s)
    if s.MT5_RECORDS_RETENTION_DAYS > 0:
        out["mt5_records"] = await mt5_records.purge(ctx.maker, s)
    return out


def _adapters(ctx: TaskContext) -> dict[str, BrokerAdapter]:
    out: dict[str, BrokerAdapter] = {}
    if ctx.dhan is not None:
        out["dhan"] = ctx.dhan
    if ctx.mt5 is not None:
        out["mt5"] = ctx.mt5
    return out


async def paper_process(ctx: TaskContext) -> dict[str, Any]:
    """Paper trading: fill resting approved intents once marketable; expire past-day ones.
    Simulated only; never contacts a broker's order API."""
    async with ctx.maker() as db, db.begin():
        return await paper.process_open(db, ctx.redis, _adapters(ctx), ctx.settings)


async def paper_reconcile(ctx: TaskContext) -> dict[str, Any]:
    """Compare every PAPER account's simulated positions with its replayed ledger."""
    out: dict[str, Any] = {"accounts": 0, "drift": []}
    async with ctx.maker() as db, db.begin():
        accounts = (
            await db.scalars(
                select(BrokerAccount).where(
                    BrokerAccount.mode == "PAPER", BrokerAccount.is_active.is_(True)
                )
            )
        ).all()
        for account in accounts:
            row = await paper.reconcile(db, account)
            out["accounts"] += 1
            if not row.ok:
                out["drift"].append({"account": str(account.id), "items": row.drift})
    if out["drift"]:
        await AgentRegistry(ctx.maker).log(
            SCHEDULER.id,
            "error",
            f"paper reconciliation drift on {len(out['drift'])} account(s)",
            details=out,
        )
    return out


async def github_sync(ctx: TaskContext) -> dict[str, Any]:
    """GitHub connection health + repository sync; heartbeats the `github` agent."""
    client = ctx.github
    if client is None:
        raise RuntimeError("GitHub is not configured (GITHUB_TOKEN)")
    registry = AgentRegistry(ctx.maker)
    if await registry.register(GITHUB, {"fingerprint": client.fingerprint}):
        await registry.heartbeat(GITHUB.id, "idle")
        return {"skipped": "github agent is paused"}
    conn = await github.check_connection(ctx.maker, client, ctx.settings)
    out: dict[str, Any] = {"ok": conn.ok, "login": conn.login}
    error = None if conn.ok else conn.detail or "connection check failed"
    if error is None:
        try:
            run = await github.sync_repositories(
                ctx.maker, client, ctx.settings, trigger="scheduler"
            )
            out |= {
                "sync_run_id": run.id,
                "repos_upserted": run.repos_upserted,
                "repos_removed": run.repos_removed,
            }
        except GitHubError as exc:
            error = f"{exc.code}: {exc.message}"
    details = {
        "fingerprint": client.fingerprint,
        "login": conn.login,
        "ok": error is None,
        "detail": error,
        "rate_limit": client.rate_limit.as_dict() if client.rate_limit else None,
        "stale_after_s": ctx.settings.GITHUB_AGENT_STALE_SECONDS,
        **{k: v for k, v in out.items() if k.startswith("repos_")},
    }
    await registry.heartbeat(GITHUB.id, "error" if error else "idle", details)
    if error:
        await registry.log(GITHUB.id, "error", f"GitHub: {error}")
        raise RuntimeError(f"GitHub sync failed: {error}")
    return out


async def github_actions_sync(ctx: TaskContext) -> dict[str, Any]:
    """Recent workflow runs of the allowlisted repos -> github.workflow_runs
    (docs/20-github-actions-webhooks.md). Webhooks keep the table current; this fills gaps."""
    client = ctx.github
    if client is None:
        raise RuntimeError("GitHub is not configured (GITHUB_TOKEN)")
    # Read the pause flag only: github_sync owns the `github` agent's heartbeat details.
    if await AgentRegistry(ctx.maker).is_paused(GITHUB.id):
        return {"skipped": "github agent is paused"}
    out = await github_actions.sync_actions(ctx.maker, client, ctx.settings)
    if out["errors"] and not out["runs_upserted"]:
        raise RuntimeError(f"GitHub Actions sync failed: {'; '.join(out['errors'][:5])}")
    return out


async def devops_backfill(ctx: TaskContext) -> dict[str, Any]:
    """Recent PRs and GitHub deployments of the allowlisted repos -> devops.* (fills what the
    webhooks missed during an outage; idempotent). Actions runs: github_actions_sync."""
    client = ctx.github
    if client is None:
        raise RuntimeError("GitHub is not configured (GITHUB_TOKEN)")
    if await AgentRegistry(ctx.maker).is_paused(GITHUB.id):
        return {"skipped": "github agent is paused"}
    out = await devops.backfill(ctx.maker, client, ctx.settings)
    if out["errors"] and not out["pr_events"] and not out["deployments"]:
        raise RuntimeError(f"DevOps backfill failed: {'; '.join(out['errors'][:5])}")
    return out


async def devops_purge(ctx: TaskContext) -> dict[str, Any]:
    """DevOps retention: feed + repo events, collector snapshots, old deployment records."""
    async with ctx.maker() as db, db.begin():
        return await devops.purge(db, ctx.settings)


async def incident_scan(ctx: TaskContext) -> dict[str, Any]:
    """Incident detection + safe recovery / escalation (docs/21-self-repair.md). Each probe
    runs even when another fails; a failing probe fails the run after the rest are done."""
    out: dict[str, Any] = {}
    errors: list[str] = []
    probes: list[tuple[str, Callable[[], Awaitable[dict[str, Any]]]]] = [
        ("db", lambda: incidents.scan_db(ctx.maker, ctx.settings)),
        ("heartbeats", lambda: incidents.scan_heartbeats(ctx.maker, ctx.settings)),
        ("actions", lambda: incidents.scan_actions(ctx.maker)),
        (
            "docker",
            lambda: incidents.scan_docker(
                ctx.maker, ctx.docker_probe or incidents.unknown_docker_probe
            ),
        ),
    ]
    if ctx.http is not None:
        http = ctx.http
        probes.append(("api", lambda: incidents.scan_api(ctx.maker, ctx.settings, http)))
    for name, probe in probes:
        try:
            out |= await probe()
        except Exception as exc:
            errors.append(f"{name}: {type(exc).__name__}: {exc}"[:300])
    deps = repair_recovery.Deps(ctx.maker, ctx.settings, ctx.redis, ctx.github, ctx.http)
    try:
        out["recovery"] = await repair_recovery.process_incidents(deps)
    except Exception as exc:
        errors.append(f"recovery: {type(exc).__name__}"[:300])
    out["exceptions_flushed"] = await incidents.flush_exceptions(
        ctx.maker, ctx.settings, "scheduler"
    )
    if errors:
        raise RuntimeError("; ".join(errors))
    return out


async def approval_expire(ctx: TaskContext) -> dict[str, Any]:
    """Mark due pending approval requests `expired` (an event + audit row + notification
    each). Expiry is also lazy on every read, so this only makes it timely
    (docs/23-approval-engine.md)."""
    gate = ApprovalGate(ctx.maker, ctx.settings)
    total = 0
    while True:
        async with ctx.maker() as db, db.begin():
            n = await gate.expire_due(db, limit=200)
        total += n
        if n < 200:
            return {"expired": total}


async def alerts_dispatch(ctx: TaskContext) -> dict[str, Any]:
    """Open incidents, stale heartbeats, backup problems and expiring approvals → Discord,
    deduplicated per fingerprint (docs/24-production-integration.md). No-op without
    DISCORD_WEBHOOK_URL."""
    return await alerts.dispatch(ctx.maker, ctx.settings, ctx.redis)


async def aureon_tick(ctx: TaskContext) -> dict[str, Any]:
    """Aureon V1.6.3 scheduler + detector + signal queue, once (docs/34-aureon-v163.md). Never
    touches MT5: it requests collector jobs and reads what the Windows box uploads."""
    from app.aureon import scheduler as aureon_scheduler

    out = await aureon_scheduler.tick(ctx.maker)
    return {k: v for k, v in out.items() if k != "new_signals"} | {
        "new_signals": len(out.get("new_signals") or [])
    }


async def aureon_alerts(ctx: TaskContext) -> dict[str, Any]:
    """Deliver the Aureon alert queue (aureon.alerts) to DISCORD_WEBHOOK_URL."""
    from app.aureon import alerter as aureon_alerter

    http = ctx.http or httpx.AsyncClient(timeout=10)
    try:
        return await aureon_alerter.deliver_pending(ctx.maker, ctx.settings, http)
    finally:
        if ctx.http is None:
            await http.aclose()


async def aureon_weekend_review(ctx: TaskContext) -> dict[str, Any]:
    """Advance RUNNING weekend reviews; on a closed weekend start last week's (read-only)."""
    from app.aureon import weekend_review

    out = await weekend_review.auto(ctx.maker)
    return {"reviews": [{k: v for k, v in r.items() if k not in ("summary", "files")} for r in out]}


async def aureon_weekly_review(ctx: TaskContext) -> dict[str, Any]:
    """The Sunday review (aureon.weekly_review): verify job, hypothetical outcomes, decisions."""
    from app.aureon import sunday_review

    return await sunday_review.run(ctx.maker)


async def aureon_verify(ctx: TaskContext) -> dict[str, Any]:
    """Nightly: replay the last 7 days and list live signals the replay does not reproduce."""
    from app.aureon import alerter as aureon_alerter
    from app.aureon import detector as aureon_detector

    async with ctx.maker() as s, s.begin():
        bad = await aureon_detector.verify_last_days(s, 7)
        if bad:
            await aureon_alerter.post(
                s,
                f"⚠️ detector verify: {len(bad)} live signal(s) not reproduced by the replay",
                key=f"verify-mismatch:{datetime.now(UTC):%Y%m%d}",
            )
    return {"mismatches": len(bad)}


async def places_cache_cleanup(ctx: TaskContext) -> dict[str, Any]:
    """Daily: Google content past its 30-day cache window is cleared (the place id, the
    person's name and notes stay), old Trip Assistant runs are deleted (docs/50-places.md)."""
    from app.places.settings import places_settings
    from app.services import places as places_svc

    return await places_svc.cleanup(ctx.maker, places_settings())


async def studio_publications_watch(ctx: TaskContext) -> dict[str, Any]:
    """Posts whose time ran out while no Studio worker was running become missed, failed or
    needs_review, and old media URLs are removed (docs/54-studio.md)."""
    from app.studio import publications

    async with ctx.maker() as db, db.begin():
        return await publications.watch(db)


async def studio_accounts_refresh(ctx: TaskContext) -> dict[str, Any]:
    """Daily: renew publishing logins that end within 20 days (docs/54-studio.md)."""
    from app.services.app_settings import cipher_for
    from app.studio import accounts
    from app.studio.platforms.base import Http
    from app.studio.settings import studio_settings

    return await accounts.refresh_due(
        ctx.maker, studio_settings(), cipher_for(ctx.settings), Http()
    )


async def studio_insights_pull(ctx: TaskContext) -> dict[str, Any]:
    """Hourly: read the numbers of published posts and accounts that are due."""
    from app.services.app_settings import cipher_for
    from app.studio import insights
    from app.studio.platforms.base import Http
    from app.studio.settings import studio_settings

    return await insights.pull(ctx.maker, studio_settings(), cipher_for(ctx.settings), Http())


async def studio_weekly_report(ctx: TaskContext) -> dict[str, Any]:
    """Daily: last week's report per brand, until it is final (docs/54-studio.md)."""
    from app.services.app_settings import cipher_for
    from app.studio import weekly
    from app.studio.platforms.base import Http
    from app.studio.settings import studio_settings

    return await weekly.run(ctx.maker, studio_settings(), cipher_for(ctx.settings), Http())


async def studio_retention(ctx: TaskContext) -> dict[str, Any]:
    """Nightly: queue Studio's clean-up; the Studio worker carries it out (docs/54-studio.md)."""
    from app.studio import retention
    from app.studio.settings import studio_settings

    return await retention.plan_night(ctx.maker, studio_settings())


async def studio_content_rules(ctx: TaskContext) -> dict[str, Any]:
    """Queue the drafts that Studio's content rules ask for today (docs/54-studio.md)."""
    from app.studio import planner
    from app.studio.files import StudioFiles
    from app.studio.settings import studio_settings

    studio = studio_settings()
    return dict(await planner.tick(ctx.maker, StudioFiles(ctx.settings, studio), studio))


async def studio_backup(ctx: TaskContext) -> dict[str, Any]:
    """Nightly: queue the copies of Studio's media to another disk (docs/54-studio.md)."""
    from app.studio import backup
    from app.studio.settings import studio_settings

    return dict(await backup.plan_night(ctx.maker, studio_settings()))


TASKS: dict[str, TaskFn] = {
    "studio_backup": studio_backup,
    "studio_content_rules": studio_content_rules,
    "studio_retention": studio_retention,
    "studio_insights_pull": studio_insights_pull,
    "studio_weekly_report": studio_weekly_report,
    "studio_publications_watch": studio_publications_watch,
    "studio_accounts_refresh": studio_accounts_refresh,
    "purge_agent_history": purge_agent_history,
    "runtime_retention": runtime_retention,
    "purge_expired_sessions": purge_expired_sessions,
    "ai_daily_report": ai_daily_report,
    "ai_weekly_review": ai_weekly_review,
    "dhan_refresh_instruments": dhan_refresh_instruments,
    "dhan_auto_login": dhan_auto_login_job,
    "dhan_reconcile": dhan_reconcile,
    "dhan_backfill_candles": dhan_backfill_candles,
    "dhan_universe_backfill": dhan_universe_backfill,
    "stock_signals_scan": stock_signals_scan,
    "stock_signals_premarket": stock_signals_premarket,
    "stock_signals_eod": stock_signals_eod,
    "stock_signals_weekly": stock_signals_weekly,
    "dhan_session_check": dhan_session_check,
    "dhan_monitor": dhan_monitor_job,
    "mt5_sync_status": mt5_sync_status,
    "mt5_ingest_watch": mt5_ingest_watch,
    "mt5_ingest_purge": mt5_ingest_purge,
    "paper_process": paper_process,
    "paper_reconcile": paper_reconcile,
    "news_pull": news_pull,
    "github_sync": github_sync,
    "github_actions_sync": github_actions_sync,
    "incident_scan": incident_scan,
    "approval_expire": approval_expire,
    "alerts_dispatch": alerts_dispatch,
    "devops_backfill": devops_backfill,
    "devops_purge": devops_purge,
    "aureon_tick": aureon_tick,
    "aureon_alerts": aureon_alerts,
    "aureon_weekend_review": aureon_weekend_review,
    "aureon_weekly_review": aureon_weekly_review,
    "aureon_verify": aureon_verify,
    "places_cache_cleanup": places_cache_cleanup,
}

# (id, task, cron) — created if missing; an admin's later edits (pause etc.) are kept.
DEFAULT_JOBS: list[tuple[str, str, str]] = [
    ("purge-agent-history", "purge_agent_history", "17 3 * * *"),
    ("purge-expired-sessions", "purge_expired_sessions", "29 3 * * *"),
    ("paper-process", "paper_process", "* * * * *"),
    ("paper-reconcile", "paper_reconcile", "*/15 * * * *"),
]


# Daily, off the hour (03:47 in SCHEDULER_TIMEZONE), after the other purges.
RUNTIME_RETENTION_CRON = "47 3 * * *"

# Jobs of removed features: paused on startup so an old row never fails every run.
RETIRED_JOBS = ("refresh-model-inventory",)  # Ollama model inventory (Claude-only AI, docs/26)
AI_REPORT_TIMEOUT_SECONDS = 1200


def default_jobs(settings: Settings) -> list[tuple[str, str, str]]:
    """Built-in jobs, plus the Dhan / MT5 / AI jobs when those are configured."""
    jobs = list(DEFAULT_JOBS)
    if settings.anthropic_key:
        if settings.AI_DAILY_REPORT_CRON:
            jobs.append(("ai-daily-report", "ai_daily_report", settings.AI_DAILY_REPORT_CRON))
        if settings.AI_WEEKLY_REVIEW_CRON:
            jobs.append(("ai-weekly-review", "ai_weekly_review", settings.AI_WEEKLY_REVIEW_CRON))
    jobs.append(("approval-expire", "approval_expire", settings.APPROVALS_EXPIRE_CRON))
    if settings.INCIDENT_SCAN_CRON:
        jobs.append(("incident-scan", "incident_scan", settings.INCIDENT_SCAN_CRON))
    if settings.ALERTS_CRON and settings.discord_webhook_url:
        jobs.append(("alerts-dispatch", "alerts_dispatch", settings.ALERTS_CRON))
    if settings.DHAN_CLIENT_ID:
        # Even without a usable token: an expired/rejected credential must stay visible.
        jobs.append(("dhan-session-check", "dhan_session_check", settings.DHAN_SESSION_CHECK_CRON))
        jobs.append(("dhan-monitor", "dhan_monitor", settings.DHAN_MONITOR_CRON))
        if settings.dhan_auto_login_configured:
            jobs.append(("dhan-auto-login", "dhan_auto_login", settings.DHAN_AUTO_LOGIN_CRON))
        # Public file, no token needed: registered with the client id, not the session.
        jobs.append(
            ("dhan-refresh-instruments", "dhan_refresh_instruments", settings.DHAN_INSTRUMENTS_CRON)
        )
    if settings.dhan_configured:
        jobs.append(("dhan-reconcile", "dhan_reconcile", settings.DHAN_RECONCILE_CRON))
        if settings.DHAN_UNIVERSE_BACKFILL:
            jobs.append(
                (
                    "dhan-universe-backfill",
                    "dhan_universe_backfill",
                    settings.DHAN_UNIVERSE_BACKFILL_CRON,
                )
            )
        if settings.STOCK_SIGNALS_ENABLED and settings.STOCK_SIGNALS_SCAN_CRON:
            jobs.append(
                ("stock-signals-scan", "stock_signals_scan", settings.STOCK_SIGNALS_SCAN_CRON)
            )
            for job_id, task, cron in (
                ("stock-signals-premarket", "stock_signals_premarket",
                 settings.STOCK_SIGNALS_PREMARKET_CRON),
                ("stock-signals-eod", "stock_signals_eod", settings.STOCK_SIGNALS_EOD_CRON),
                ("stock-signals-weekly", "stock_signals_weekly",
                 settings.STOCK_SIGNALS_WEEKLY_CRON),
            ):  # fmt: skip
                if cron:
                    jobs.append((job_id, task, cron))
        if settings.DHAN_BACKFILL_INSTRUMENTS:
            jobs.append(
                ("dhan-backfill-candles", "dhan_backfill_candles", settings.DHAN_BACKFILL_CRON)
            )
    if settings.mt5_configured:
        jobs.append(("mt5-sync-status", "mt5_sync_status", settings.MT5_SYNC_CRON))
    if settings.mt5_ingest_enabled:
        jobs.append(("mt5-ingest-watch", "mt5_ingest_watch", settings.MT5_INGEST_WATCH_CRON))
    # One purge job for push/v1 retention and, when configured, mt5.records retention.
    if settings.mt5_ingest_enabled or (
        settings.mt5_records_enabled and settings.MT5_RECORDS_RETENTION_DAYS > 0
    ):
        jobs.append(("mt5-ingest-purge", "mt5_ingest_purge", settings.MT5_INGEST_PURGE_CRON))
    if settings.NEWS_FEED_URLS:
        jobs.append(("news-pull", "news_pull", settings.NEWS_PULL_CRON))
    if settings.RETENTION_CLEANUP_ENABLED:  # Phase 3 execution history (off by default)
        jobs.append(("runtime-retention", "runtime_retention", RUNTIME_RETENTION_CRON))
    if settings.DEVOPS_PURGE_CRON:
        jobs.append(("devops-purge", "devops_purge", settings.DEVOPS_PURGE_CRON))
    from app.places.settings import places_settings

    places_cron = places_settings().PLACES_CLEANUP_CRON
    if places_cron:  # always: Google content must not outlive 30 days
        jobs.append(("places-cache-cleanup", "places_cache_cleanup", places_cron))
    from app.studio.settings import studio_settings

    studio = studio_settings()
    if studio.STUDIO_PUBLISHING_ENABLED:
        jobs += [
            ("studio-publications-watch", "studio_publications_watch", "3-59/10 * * * *"),
            ("studio-accounts-refresh", "studio_accounts_refresh", "41 4 * * *"),
        ]
    if studio.STUDIO_CREATIVE_ENABLED and studio.STUDIO_AUTOMATION_ENABLED:
        jobs.append(("studio-content-rules", "studio_content_rules", "7-59/10 * * * *"))
    if studio.STUDIO_BACKUP_DIR:  # before the clean-up, which needs the copies
        jobs.append(("studio-backup", "studio_backup", "37 1 * * *"))
    if studio.STUDIO_RETENTION_ENABLED:
        jobs.append(("studio-retention", "studio_retention", "17 3 * * *"))
    if studio.STUDIO_PUBLISHING_ENABLED and studio.STUDIO_INSIGHTS_ENABLED:
        jobs += [
            ("studio-insights-pull", "studio_insights_pull", "23 * * * *"),
            ("studio-weekly-report", "studio_weekly_report", "52 5 * * *"),
        ]
    if settings.AUREON_WORKERS_ENABLED:
        jobs += [
            ("aureon-tick", "aureon_tick", settings.AUREON_TICK_CRON),
            ("aureon-alerts", "aureon_alerts", settings.AUREON_ALERTS_CRON),
            ("aureon-weekend-review", "aureon_weekend_review", settings.AUREON_WEEKEND_REVIEW_CRON),
            ("aureon-weekly-review", "aureon_weekly_review", settings.AUREON_WEEKLY_REVIEW_CRON),
            ("aureon-verify", "aureon_verify", settings.AUREON_VERIFY_CRON),
        ]
    if settings.github_configured:
        jobs.append(("github-sync", "github_sync", settings.GITHUB_SYNC_CRON))
        jobs.append(
            ("github-actions-sync", "github_actions_sync", settings.GITHUB_ACTIONS_SYNC_CRON)
        )
        if settings.DEVOPS_BACKFILL_CRON:
            jobs.append(("devops-backfill", "devops_backfill", settings.DEVOPS_BACKFILL_CRON))
    return jobs


# --- scheduling -----------------------------------------------------------------------------


def next_fire(cron: str, after: datetime, tz: str) -> datetime:
    local = after.astimezone(ZoneInfo(tz))
    nxt: datetime = croniter(cron, local).get_next(datetime)
    return nxt.astimezone(UTC)


def backoff(base_seconds: int, attempt: int) -> timedelta:
    return timedelta(seconds=min(MAX_BACKOFF_SECONDS, base_seconds * 2 ** (attempt - 1)))


class Scheduler:
    def __init__(
        self,
        settings: Settings,
        maker: async_sessionmaker[AsyncSession],
        tasks: dict[str, TaskFn] | None = None,
        ai: Any | None = None,
        dhan: DhanAdapter | None = None,
        mt5: MT5Adapter | None = None,
        redis: Redis | None = None,
        github: GitHubClient | None = None,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self.maker = maker
        self.tasks = TASKS if tasks is None else tasks
        self.registry = AgentRegistry(maker)
        self.ctx = TaskContext(settings, maker, ai, dhan, mt5, redis, github, http)
        self.paused = False
        self.running_job: str | None = None

    async def ensure_default_jobs(self, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        async with self.maker() as db, db.begin():
            for job_id, task, cron in default_jobs(self.settings):
                await db.execute(
                    insert(ScheduledJob)
                    .values(
                        id=job_id,
                        agent_id=SCHEDULER.id,
                        task=task,
                        cron=cron,
                        next_run_at=next_fire(cron, now, self.settings.SCHEDULER_TIMEZONE),
                    )
                    .on_conflict_do_nothing(index_elements=[ScheduledJob.id])
                )
            await db.execute(
                update(ScheduledJob)
                .where(ScheduledJob.id.in_(RETIRED_JOBS), ScheduledJob.paused.is_(False))
                .values(paused=True)
            )
            # A report is up to AI_MAX_STEPS Claude calls: give it more than the default 300 s.
            await db.execute(
                update(ScheduledJob)
                .where(
                    ScheduledJob.id.in_(("ai-daily-report", "ai-weekly-review")),
                    ScheduledJob.timeout_seconds < AI_REPORT_TIMEOUT_SECONDS,
                )
                .values(timeout_seconds=AI_REPORT_TIMEOUT_SECONDS)
            )
            await self._prepare_instrument_refresh(db, now)

    async def _prepare_instrument_refresh(self, db: Any, now: datetime) -> None:
        """Give the instrument refresh enough time for the full master, and run it now (not at
        the next 08:11 IST weekday) when no refresh has succeeded within
        DHAN_INSTRUMENT_MAX_AGE_HOURS: a fresh install otherwise has no instruments for up to
        three days."""
        job_id = "dhan-refresh-instruments"
        if job_id not in {j[0] for j in default_jobs(self.settings)}:
            return
        timeout = self.settings.DHAN_INSTRUMENT_SYNC_TIMEOUT_SECONDS
        await db.execute(
            update(ScheduledJob)
            .where(ScheduledJob.id == job_id, ScheduledJob.timeout_seconds < timeout)
            .values(timeout_seconds=timeout)
        )
        last_ok = await db.scalar(
            select(func.max(DhanInstrumentSyncRun.finished_at)).where(
                DhanInstrumentSyncRun.status == "succeeded"
            )
        )
        max_age = timedelta(hours=self.settings.DHAN_INSTRUMENT_MAX_AGE_HOURS)
        if last_ok is None or now - last_ok > max_age:
            await db.execute(
                update(ScheduledJob)
                .where(
                    ScheduledJob.id == job_id,
                    ScheduledJob.paused.is_(False),
                    ScheduledJob.next_run_at > now,
                )
                .values(next_run_at=now)
            )
            log.info("dhan_instruments_bootstrap", last_success=last_ok)

    async def _claim(self) -> ScheduledJob | None:
        async with self.maker() as db, db.begin():
            due = (
                select(ScheduledJob.id)
                .where(
                    ScheduledJob.paused.is_(False),
                    ScheduledJob.next_run_at <= func.now(),
                    (ScheduledJob.locked_until.is_(None))
                    | (ScheduledJob.locked_until < func.now()),
                    ~exists().where(Agent.id == ScheduledJob.agent_id, Agent.paused.is_(True)),
                )
                .order_by(ScheduledJob.next_run_at)
                .limit(1)
                .with_for_update(skip_locked=True)
                .scalar_subquery()
            )
            job: ScheduledJob | None = await db.scalar(
                update(ScheduledJob)
                .where(ScheduledJob.id == due)
                .values(
                    locked_until=func.now()
                    + func.make_interval(0, 0, 0, 0, 0, 0, ScheduledJob.timeout_seconds + 30),
                    updated_at=func.now(),
                )
                .returning(ScheduledJob)
            )
            return job

    async def tick(self) -> bool:
        """Run one due job. Returns False when nothing was due."""
        job = await self._claim()
        if job is None:
            return False
        await self._execute(job)
        return True

    async def _execute(self, job: ScheduledJob) -> None:
        attempt = job.attempt + 1
        run_id = await self.registry.start_run(
            job.agent_id, job.task, attempt=attempt, scheduled_job_id=job.id
        )
        fn = self.tasks.get(job.task)
        self.running_job = job.id
        error: str | None = None
        result: dict[str, Any] = {}
        try:
            if fn is None:
                raise LookupError(f"unknown task {job.task!r}")
            async with asyncio.timeout(job.timeout_seconds):
                result = await fn(self.ctx)
        except TimeoutError:
            error = f"timed out after {job.timeout_seconds}s"
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"[:2000]
        finally:
            self.running_job = None

        now = datetime.now(UTC)
        tz = self.settings.SCHEDULER_TIMEZONE
        values: dict[str, Any] = {
            "last_run_at": func.now(),
            "locked_until": None,
            "updated_at": func.now(),
        }
        if error is None:
            values |= {
                "attempt": 0,
                "consecutive_failures": 0,
                "last_status": "succeeded",
                "last_error": None,
                "next_run_at": next_fire(job.cron, now, tz),
            }
            status, level, msg = "succeeded", "info", f"{job.task} succeeded"
        elif fn is not None and attempt <= job.max_retries:
            values |= {
                "attempt": attempt,
                "last_status": "retrying",
                "last_error": error,
                "next_run_at": now + backoff(job.retry_backoff_seconds, attempt),
            }
            status, level, msg = "failed", "warning", f"{job.task} failed, retry {attempt}"
        else:
            values |= {
                "attempt": 0,
                "consecutive_failures": job.consecutive_failures + 1,
                "last_status": "failed",
                "last_error": error,
                "next_run_at": next_fire(job.cron, now, tz),
            }
            status, level, msg = "failed", "error", f"{job.task} failed, retries exhausted"

        async with self.maker() as db, db.begin():
            await db.execute(update(ScheduledJob).where(ScheduledJob.id == job.id).values(**values))
        await self.registry.finish_run(run_id, status, error=error, details=result)
        # A task may answer with a `run_id` of its own. The run keeps the whole answer.
        own = {"agent_id", "level", "message", "run_id", "job_id", "error"}
        extra = {k: v for k, v in result.items() if k not in own}
        await self.registry.log(
            job.agent_id, level, msg, run_id=run_id, job_id=job.id, error=error, **extra
        )
        log.info("scheduled_job", job_id=job.id, status=status, attempt=attempt, error=error)

    async def serve(self, stopping: asyncio.Event) -> None:
        while not stopping.is_set():
            if not self.paused:
                while not stopping.is_set() and not self.paused and await self.tick():
                    pass
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stopping.wait(), self.settings.SCHEDULER_TICK_SECONDS)


async def main() -> int:
    settings = await app_settings.worker_settings()
    configure_logging(settings.LOG_LEVEL)
    engine = build_engine(settings)
    maker = build_sessionmaker(engine)
    gateway = ClaudeGateway.build(settings, maker)
    redis = Redis.from_url(settings.REDIS_URL)
    dhan = build_dhan_adapter(settings, redis, maker)
    mt5 = build_mt5_adapter(settings)
    gh_client = build_github_client(settings)
    http = httpx.AsyncClient(timeout=10.0)
    scheduler = Scheduler(
        settings, maker, ai=gateway, dhan=dhan, mt5=mt5, redis=redis, github=gh_client,
        http=http,
    )  # fmt: skip
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stopping.set)
    # A change to its keys from Spasta re-execs this worker (docs/settings.md).
    app_settings.start_worker_watch(settings, maker, stopping, RELOAD_PREFIXES, redis)

    def state() -> tuple[str, dict[str, Any]]:
        return (
            "busy" if scheduler.running_job else "idle",
            {"running_job": scheduler.running_job, "tasks": sorted(scheduler.tasks)},
        )

    def on_paused(p: bool) -> None:
        scheduler.paused = p

    hb = Heartbeat(
        scheduler.registry, SCHEDULER, settings.AGENT_HEARTBEAT_SECONDS, state, on_paused
    )
    await hb.beat()  # register before seeding jobs (FK to agents.agents)
    hb.start()
    try:
        await scheduler.ensure_default_jobs()
        log.info("scheduler_started", jobs=[j[0] for j in default_jobs(settings)])
        await scheduler.serve(stopping)
    finally:
        await hb.stop()
        await gateway.aclose()
        if dhan is not None:
            await dhan.aclose()
        if mt5 is not None:
            await mt5.aclose()
        if gh_client is not None:
            await gh_client.aclose()
        await http.aclose()
        await redis.aclose()
        await engine.dispose()
        log.info("scheduler_stopped")
    return 0


if __name__ == "__main__":
    app_settings.run_worker(main, "app.workers.scheduler")
