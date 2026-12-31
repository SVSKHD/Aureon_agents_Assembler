"""Whether Studio works, for administrators: disk, worker, runner and waiting jobs. Names and
counts only; no setting's value, title or login."""

from __future__ import annotations

import shutil
from datetime import datetime, timedelta
from typing import Any

import anyio
from sqlalchemy import Float, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.registry import effective_state
from app.models.agents import Agent
from app.models.studio import PLATFORMS, StudioJob
from app.studio.creative import runner_status
from app.studio.errors import StudioError
from app.studio.files import StudioFiles
from app.studio.settings import StudioSettings

AGENT = "studio"
# Three missed signs of life, or a restart.
STALE_S = 60.0
# A due job that nothing starts for this long means that something is wrong.
WAITS_TOO_LONG = timedelta(minutes=15)


async def worker_state(db: AsyncSession) -> tuple[str, datetime | None]:
    a = await db.get(Agent, AGENT, populate_existing=True)
    if a is None:
        return "absent", None
    state = effective_state(a, STALE_S)
    known = state if state in ("idle", "busy", "paused", "stale", "stopped") else "stale"
    return known, a.last_heartbeat_at


async def queues(db: AsyncSession) -> list[dict[str, Any]]:
    j = StudioJob
    due = (j.status == "queued") & (j.run_after <= func.now())
    rows = await db.execute(
        select(
            j.kind,
            func.count().filter(j.status == "queued"),
            func.count().filter(j.status == "running"),
            func.count().filter(j.status == "needs_review"),
            func.count().filter(
                j.status == "failed", j.finished_at > func.now() - timedelta(days=1)
            ),
            cast(func.extract("epoch", func.now() - func.min(j.run_after).filter(due)), Float),
        )
        .group_by(j.kind)
        .order_by(j.kind)
    )
    return [
        {"kind": kind, "waiting": waiting, "running": running, "needs_review": review,
         "failed_last_day": failed, "longest_wait_seconds": None if wait is None else int(wait)}
        for kind, waiting, running, review, failed, wait in rows
    ]  # fmt: skip


def _disk(files: StudioFiles) -> dict[str, Any]:
    out: dict[str, Any] = {
        "available": False, "free_bytes": None, "minimum_free_bytes": files.min_free
    }  # fmt: skip
    try:
        files.require_mount()
        out |= {"available": True, "free_bytes": shutil.disk_usage(files.root).free}
    except (StudioError, OSError):
        pass
    return out


async def report(db: AsyncSession, files: StudioFiles, studio: StudioSettings) -> dict[str, Any]:
    state, seen = await worker_state(db)
    rows = await queues(db)
    await db.commit()
    disk = await anyio.to_thread.run_sync(_disk, files)
    runner = await anyio.to_thread.run_sync(runner_status, files)
    problems = []
    if not disk["available"]:
        problems.append("disk_unavailable")
    elif disk["free_bytes"] < disk["minimum_free_bytes"]:
        problems.append("disk_low")
    if state != "paused" and state not in ("idle", "busy"):
        problems.append("worker_not_running")
    if any((r["longest_wait_seconds"] or 0) > WAITS_TOO_LONG.total_seconds() for r in rows):
        problems.append("jobs_waiting_long")
    if any(r["needs_review"] for r in rows):
        problems.append("jobs_need_review")
    if studio.STUDIO_CREATIVE_ENABLED and runner["state"] == "offline":
        problems.append("creative_runner_offline")
    return {
        "ok": not problems,
        "problems": problems,
        "disk": disk,
        "worker": {"state": state, "seen_at": seen},
        "creative_runner": runner,
        "queues": rows,
        "features": {
            "compositor": studio.STUDIO_COMPOSITOR_ENABLED,
            "engine": bool(studio.STUDIO_ENGINE_DIR),
            "motion": studio.STUDIO_MOTION_ENABLED,
            "speech": bool(studio.STUDIO_SPEECH_DIR),
            "creative": studio.STUDIO_CREATIVE_ENABLED,
            "automation": studio.STUDIO_AUTOMATION_ENABLED,
            "images": studio.STUDIO_IMAGE_BUDGET_USD > 0,
            "texts": studio.STUDIO_TEXT_BUDGET_USD > 0,
            "narration_service": bool(studio.STUDIO_NARRATION_MCP),
            "publishing": studio.STUDIO_PUBLISHING_ENABLED,
            "insights": studio.STUDIO_INSIGHTS_ENABLED,
            "retention": studio.STUDIO_RETENTION_ENABLED,
            "backup": bool(studio.STUDIO_BACKUP_DIR),
        },
        "platforms_ready": {p: studio.platform_ready(p) for p in PLATFORMS},
        "content_folders": {b: sorted(r) for b, r in studio.STUDIO_CONTENT_ROOTS.items() if r},
    }
