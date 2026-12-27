"""Migration 0059 (schema `studio`) on a scratch database: downgrade and re-upgrade while empty,
refusal while a project exists, and a failed downgrade that leaves everything in place."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = pytest.mark.db
ROOT = Path(__file__).resolve().parents[1]


def _alembic(url: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "DATABASE_URL": url, "MIGRATIONS_DATABASE_URL": url}
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=ROOT, capture_output=True, text=True, env=env, timeout=600,
    )  # fmt: skip


async def _sql(url: str, stmt: str) -> list[tuple[object, ...]]:
    engine = create_async_engine(url, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as c:
            r = await c.execute(text(stmt))
            return [tuple(x) for x in r.all()] if r.returns_rows else []
    finally:
        await engine.dispose()


@pytest.fixture
async def scratch(require_db: str) -> AsyncIterator[str]:
    name = f"studio_mig_{uuid.uuid4().hex[:8]}"
    await _sql(require_db, f"CREATE DATABASE {name}")
    try:
        yield f"{require_db.rsplit('/', 1)[0]}/{name}"
    finally:
        await _sql(require_db, f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


async def test_upgrade_downgrade_and_refusal(scratch: str) -> None:
    async def step(*args: str) -> subprocess.CompletedProcess[str]:
        return await asyncio.to_thread(_alembic, scratch, *args)

    r = await step("upgrade", "0059")
    assert r.returncode == 0, r.stderr[-2000:]
    brands = await _sql(scratch, "SELECT id FROM studio.brands ORDER BY id")
    assert [b[0] for b in brands] == ["motiondozze", "sevenhills", "svskhd"]
    assert await _sql(scratch, "SELECT * FROM studio.brand_grants") == []

    assert (await step("downgrade", "0055")).returncode == 0
    assert await _sql(scratch, "SELECT 1 FROM pg_namespace WHERE nspname = 'studio'") == []
    assert (await step("upgrade", "0059")).returncode == 0

    await _sql(scratch, "INSERT INTO studio.projects (brand_id, id) VALUES ('svskhd', 'p1')")
    r = await step("downgrade", "0055")
    assert r.returncode != 0 and "refusing to drop" in r.stderr
    assert await _sql(scratch, "SELECT id FROM studio.projects") == [("p1",)]
    version = await _sql(scratch, "SELECT version_num FROM public.aureon_alembic_version")
    assert version == [("0059",)]
