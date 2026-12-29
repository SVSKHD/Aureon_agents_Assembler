"""Operations for the HDD artifact store (Phase 5 E; docs/platform/PHASE_5_ARTIFACT_STORE.md).

    python -m app.workers.artifact_store --status
    python -m app.workers.artifact_store --sweep [--dry-run]
    python -m app.workers.artifact_store --verify [--limit N] [--mbps 20]
    python -m app.workers.artifact_store --orphans

Prints one JSON document. Exit 0 = fine; 1 = a verification failed or orphans were found;
3 = the store is unavailable (fail closed: nothing was read, written or deleted).
--verify re-hashes the oldest-verified stored objects at most `--mbps` MB/s so it never
competes with production writes on the HDD. Nothing here is scheduled automatically.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from app.artifacts import store
from app.artifacts.config import store_config
from app.core.config import get_settings
from app.db.session import build_engine, build_sessionmaker
from app.models.ai import BlobObject


async def _run(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    settings = get_settings()
    cfg = store_config(settings)
    now = datetime.now(UTC)
    if args.status:
        s = store.root_status(cfg)
        return (0 if s.available else 3), {"status": s.__dict__}
    try:
        store.check_root(cfg)
    except store.StoreUnavailable as exc:
        return 3, {"unavailable": exc.code, "message": str(exc)}
    engine = build_engine(settings)
    maker = build_sessionmaker(engine)
    try:
        if args.sweep:
            swept = await store.sweep(maker, cfg, now=now, dry_run=args.dry_run)
            return 0, {"sweep": swept.__dict__}
        if args.orphans:
            found = await store.orphans(maker, cfg)
            return (1 if found else 0), {"orphans": found[:1000], "count": len(found)}
        async with maker() as db:
            rows = list(
                await db.scalars(
                    select(BlobObject)
                    .where(BlobObject.state == "stored")
                    .order_by(BlobObject.last_verified_at.asc().nulls_first())
                    .limit(args.limit)
                )
            )
        bps = int(args.mbps * store.MB) if args.mbps else None
        failed = []
        for r in rows:
            if not await store.verify(maker, cfg, r, now=now, bytes_per_second=bps):
                failed.append(str(r.id))
        return (1 if failed else 0), {"verified": len(rows), "failed": failed}
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="artifact_store")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--status", action="store_true")
    g.add_argument("--sweep", action="store_true")
    g.add_argument("--verify", action="store_true")
    g.add_argument("--orphans", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=100)
    ap.add_argument("--mbps", type=float, default=20.0)
    args = ap.parse_args(argv)
    code, doc = asyncio.run(_run(args))
    sys.stdout.write(json.dumps(doc, indent=2, sort_keys=True, default=str) + "\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
