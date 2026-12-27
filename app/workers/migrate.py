"""One-shot `migrate` service: wait for Postgres, then `alembic upgrade head`.

Compose runs it on every `up` (after Redis is healthy, before the API starts), so a reboot or
an upgrade brings the schema to head before anything serves traffic. Migrations are additive
and idempotent at head. The existing Postgres container lives in another compose project, so
compose cannot order on it directly; this waits for it instead.

    python -m app.workers.migrate            # wait up to MIGRATE_WAIT_SECONDS (default 180)

`docker compose run --rm migrate <cmd>` still runs any other command (e.g. the admin bootstrap).

    python -m app.workers.migrate --current-for spasta_drill_x   # `alembic current` on another
                                                                 # DB on the same server
                                                                 # (scripts/ops/restore-drill.sh)
    python -m app.workers.migrate --check    # read-only: is the database at head? prints a JSON
                                             # report after CHECK_MARKER; exit 0 at head,
                                             # 3 pending, 4 diverged, 1 unreachable
    python -m app.workers.migrate --rollback-plan 0054   # read-only: may the database go back
                                                         # to 0054 automatically? JSON after
                                                         # PLAN_MARKER; exit 0 yes, 5 blocked
    python -m app.workers.migrate --downgrade-to 0054    # only when the plan allows it
                                                         # (scripts/deploy.sh, Phase 5)
    python -m app.workers.migrate --rollback-drill aureon_rbk_x --steps 3
        # upgrade head -> downgrade -1 (x3) -> upgrade head on a SCRATCH db, then an app smoke
        # test; prints a JSON report (scripts/ops/rollback-drill.sh, docs/24)

Phase 22: the URL is MIGRATIONS_DATABASE_URL (the migrator role, owner of the app schemas)
when set, else DATABASE_URL.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.logging import configure_logging, get_logger

log = get_logger("migrate")
REPORT_MARKER = "=== aureon rollback drill report ==="
CHECK_MARKER = "=== aureon migration check ==="
PLAN_MARKER = "=== aureon rollback plan ==="
ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"
VERSION_TABLE = "public.aureon_alembic_version"  # alembic/env.py VERSION_TABLE(_SCHEMA)
# --check exit codes
CHECK_AT_HEAD, CHECK_UNREACHABLE, CHECK_PENDING, CHECK_DIVERGED = 0, 1, 3, 4
# --rollback-plan / --downgrade-to: the plan does not allow an automatic downgrade
PLAN_BLOCKED = 5
#: The one rollback class a deploy may undo on its own (Phase 5, handover B-13). A migration
#: opts in with a module-level `ROLLBACK_SAFETY = "keep_data"` only when its downgrade keeps
#: every row (moves new data aside instead of dropping it) and a DB test runs that downgrade.
#: Unmarked (or any other value) means irreversible or uncertain: the deploy stops and the
#: owner decides. A destructive downgrade is never run automatically.
KEEP_DATA = "keep_data"
DB_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def url_for_database(url: str, database: str) -> str:
    """DATABASE_URL with only the database name swapped (credentials stay in-process)."""
    if not DB_NAME.match(database):
        raise ValueError("invalid database name")
    return make_url(url).set(database=database).render_as_string(hide_password=False)


async def wait_for_postgres(url: str, wait_seconds: float, interval: float = 3.0) -> bool:
    deadline = time.monotonic() + wait_seconds
    attempt = 0
    while True:
        attempt += 1
        engine = create_async_engine(url, pool_pre_ping=False)
        try:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            return True
        except Exception as exc:
            # Exception type only: messages can carry the DSN.
            log.info("postgres_not_ready", attempt=attempt, error=type(exc).__name__)
        finally:
            await engine.dispose()
        if time.monotonic() + interval > deadline:
            return False
        await asyncio.sleep(interval)


def migrations_url(environ: dict[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    return env.get("MIGRATIONS_DATABASE_URL") or env.get("DATABASE_URL") or ""


def alembic(url: str, *args: str) -> int:
    # Fixed argv, no shell; the URL goes through the environment, never the command line.
    env = {**os.environ, "DATABASE_URL": url, "MIGRATIONS_DATABASE_URL": url}
    cmd = [sys.executable, "-m", "alembic", *args]
    return subprocess.run(cmd, check=False, env=env).returncode  # noqa: S603 (fixed argv)


async def read_applied(url: str) -> list[str] | None:
    """The revisions recorded in the database's version table; None when it has none (a
    database Alembic never ran on). Read-only."""
    engine = create_async_engine(url, pool_pre_ping=False)
    try:
        async with engine.connect() as conn:
            exists = (
                await conn.execute(text("SELECT to_regclass(:t)"), {"t": VERSION_TABLE})
            ).scalar_one()
            if exists is None:
                return None
            rows = await conn.execute(text(f"SELECT version_num FROM {VERSION_TABLE}"))  # noqa: S608
            return sorted(str(r[0]) for r in rows)
    finally:
        await engine.dispose()


def classify(applied: list[str] | None, ini: Path = ALEMBIC_INI) -> dict[str, Any]:
    """Compare the database's applied revisions with the scripts this image ships.

    state  at_head   every head is applied, nothing else is recorded
           pending   behind head (or never migrated); `pending` lists what upgrade would run
           diverged  a recorded revision this image does not know (a newer build migrated it,
                     or the table was edited), or the scripts have several heads: an upgrade
                     cannot be trusted to converge, a human decides
    Postgres runs each upgrade in one transaction, so a failed `upgrade head` leaves the last
    good revision recorded: it shows up here as `pending`, never as a half-applied state."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(ini)))
    heads = sorted(script.get_heads())
    known = {rev.revision for rev in script.walk_revisions()}
    report: dict[str, Any] = {
        "heads": heads,
        "applied": applied or [],
        "pending": [],
        "unknown": [],
    }
    if len(heads) != 1:
        return {**report, "state": "diverged", "reason": "the migration scripts have several heads"}
    unknown = sorted(r for r in (applied or []) if r not in known)
    if unknown:
        return {
            **report,
            "unknown": unknown,
            "state": "diverged",
            "reason": "the database records revisions this build does not have",
        }
    base = tuple(applied) if applied else None
    pending = [rev.revision for rev in script.iterate_revisions(heads[0], base)]
    pending.reverse()  # oldest first, the order upgrade applies them
    if pending:
        return {**report, "pending": pending, "state": "pending", "reason": None}
    return {**report, "state": "at_head", "reason": None}


def rollback_plan(
    applied: list[str] | None,
    target: str,
    ini: Path = ALEMBIC_INI,
    safety: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """May the database go back from `applied` to `target` without a human?

    Read-only. `steps` lists the revisions a downgrade would undo, newest first, each with
    its declared ROLLBACK_SAFETY. `automatic` is true only when nothing needs undoing, or
    every step is keep_data. Anything unexpected (several heads, an unknown revision, a
    target that is not an ancestor) blocks."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(ini)))
    read_safety = safety or (lambda rev: getattr(rev.module, "ROLLBACK_SAFETY", None))
    plan: dict[str, Any] = {"from": applied or [], "to": target, "steps": []}

    def blocked(reason: str) -> dict[str, Any]:
        return {**plan, "automatic": False, "reason": reason}

    if not applied or len(applied) != 1:
        return blocked("the database must record exactly one revision")
    current = applied[0]
    if current == target:
        return {**plan, "automatic": True, "reason": "nothing to undo"}
    known = {rev.revision for rev in script.walk_revisions()}
    for rev_id, what in ((current, "the database's revision"), (target, "the target")):
        if rev_id not in known:
            return blocked(f"{what} {rev_id} is unknown to this build")
    ancestors = {r.revision for r in script.iterate_revisions(current, "base")}
    if target not in ancestors:
        return blocked(f"{target} is not an ancestor of {current}")
    steps = list(script.iterate_revisions(current, target))
    plan["steps"] = [{"revision": r.revision, "safety": read_safety(r)} for r in steps]
    unsafe = [s["revision"] for s in plan["steps"] if s["safety"] != KEEP_DATA]
    if unsafe:
        return blocked("not marked keep_data (irreversible or uncertain): " + ", ".join(unsafe))
    return {**plan, "automatic": True, "reason": None}


def plan_for(url: str, target: str) -> tuple[dict[str, Any], int]:
    try:
        report = rollback_plan(asyncio.run(read_applied(url)), target)
    except Exception as exc:  # type only: messages can carry the DSN
        return {"automatic": False, "reason": f"unreachable: {type(exc).__name__}"}, PLAN_BLOCKED
    return report, (0 if report["automatic"] else PLAN_BLOCKED)


def print_plan(report: dict[str, Any]) -> None:
    print(PLAN_MARKER)
    print(json.dumps(report, sort_keys=True), flush=True)


def downgrade_to(url: str, target: str) -> int:
    """Undo the plan's steps; refuses unless the plan is automatic. Verifies the result."""
    report, code = plan_for(url, target)
    print_plan(report)
    if code != 0:
        log.error("downgrade_refused", reason=report["reason"])
        return code
    if not report["steps"]:
        return 0
    rc = alembic(url, "downgrade", target)
    log.info("downgrade_done", returncode=rc, target=target)
    if rc != 0:
        return rc
    try:
        now = asyncio.run(read_applied(url))
    except Exception as exc:
        log.error("downgrade_verify_failed", error=type(exc).__name__)
        return 1
    if now != [target]:
        log.error("downgrade_not_at_target", applied=now, target=target)
        return 1
    return 0


def check(url: str) -> int:
    try:
        applied = asyncio.run(read_applied(url))
    except Exception as exc:  # type only: messages can carry the DSN
        report: dict[str, Any] = {"state": "unreachable", "reason": type(exc).__name__}
        code = CHECK_UNREACHABLE
    else:
        report = classify(applied)
        code = {"at_head": CHECK_AT_HEAD, "pending": CHECK_PENDING}.get(
            report["state"], CHECK_DIVERGED
        )
    log.info("migrate_check", state=report["state"])
    print(CHECK_MARKER)
    print(json.dumps(report, sort_keys=True), flush=True)
    return code


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="wait for Postgres, then alembic upgrade head")
    ap.add_argument("--current-for", metavar="DB", help="only run `alembic current` on DB")
    ap.add_argument(
        "--rollback-drill", metavar="DB", help="downgrade/upgrade cycle on a SCRATCH database"
    )
    ap.add_argument("--steps", type=int, default=3, help="revisions to roll back (drill)")
    ap.add_argument(
        "--check", action="store_true", help="read-only: report whether the database is at head"
    )
    ap.add_argument("--rollback-plan", metavar="REV",
                    help="read-only: may the database go back to REV automatically?")  # fmt: skip
    ap.add_argument("--downgrade-to", metavar="REV",
                    help="downgrade to REV, only when the rollback plan allows it")  # fmt: skip
    args = ap.parse_args(argv)
    configure_logging(os.environ.get("LOG_LEVEL", "INFO"))
    url = migrations_url()
    if not url:
        log.error("migrate_failed", reason="DATABASE_URL is not set")
        return 2
    if args.check:
        return check(url)
    if args.rollback_plan:
        report, code = plan_for(url, args.rollback_plan)
        print_plan(report)
        return code
    if args.downgrade_to:
        return downgrade_to(url, args.downgrade_to)
    if args.rollback_drill:
        from app.workers.rollback_drill import run_drill

        try:
            scratch = url_for_database(url, args.rollback_drill)
        except ValueError:
            log.error("migrate_failed", reason="invalid database name")
            return 2
        if make_url(scratch).database == make_url(url).database:
            log.error("migrate_failed", reason="the drill never runs on the configured database")
            return 2
        report = run_drill(scratch, args.steps)
        # Logs share stdout: the report follows a fixed marker line.
        print(REPORT_MARKER)
        print(json.dumps(report, indent=2, sort_keys=True), flush=True)
        return 0 if report["passed"] else 1
    if args.current_for:
        try:
            other = url_for_database(url, args.current_for)
        except ValueError:
            log.error("migrate_failed", reason="invalid database name")
            return 2
        return alembic(other, "current")
    wait_s = float(os.environ.get("MIGRATE_WAIT_SECONDS", "180"))
    if not asyncio.run(wait_for_postgres(url, wait_s)):
        log.error("migrate_failed", reason=f"postgres unreachable after {wait_s:.0f}s")
        return 1
    rc = alembic(url, "upgrade", "head")
    log.info("migrate_done", returncode=rc)
    if rc != 0:
        return rc
    # Never report success on alembic's exit code alone: verify the recorded state is head.
    try:
        report = classify(asyncio.run(read_applied(url)))
    except Exception as exc:
        log.error("migrate_verify_failed", error=type(exc).__name__)
        return 1
    if report["state"] != "at_head":
        log.error("migrate_not_at_head", state=report["state"], pending=report["pending"],
                  unknown=report["unknown"])  # fmt: skip
        return CHECK_PENDING if report["state"] == "pending" else CHECK_DIVERGED
    return 0


if __name__ == "__main__":
    sys.exit(main())
