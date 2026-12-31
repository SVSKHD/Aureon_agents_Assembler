"""Migrations 0059 and 0060 (schema `studio`) on a scratch database: downgrade and re-upgrade
while empty, refusal while there is data, and a refused downgrade leaves everything in place."""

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

    assert (await step("downgrade", "0058")).returncode == 0
    assert await _sql(scratch, "SELECT 1 FROM pg_namespace WHERE nspname = 'studio'") == []
    assert (await step("upgrade", "0059")).returncode == 0

    await _sql(scratch, "INSERT INTO studio.projects (brand_id, id) VALUES ('svskhd', 'p1')")
    r = await step("downgrade", "0058")
    assert r.returncode != 0 and "refusing to drop" in r.stderr
    assert await _sql(scratch, "SELECT id FROM studio.projects") == [("p1",)]
    version = await _sql(scratch, "SELECT version_num FROM public.aureon_alembic_version")
    assert version == [("0059",)]


async def test_publishing_tables_roll_back_only_while_empty(scratch: str) -> None:
    async def step(*args: str) -> subprocess.CompletedProcess[str]:
        return await asyncio.to_thread(_alembic, scratch, *args)

    assert (await step("upgrade", "0060")).returncode == 0
    r = await step("downgrade", "0059")
    assert r.returncode == 0, r.stderr[-2000:]
    assert (await step("upgrade", "0060")).returncode == 0
    for stmt in (
        "INSERT INTO studio.projects (brand_id, id) VALUES ('svskhd', 'p1')",
        "INSERT INTO studio.revisions (brand_id, project_id, number, title, timeline_validation, "
        "asset_hashes, visual_hash, content_hash) VALUES ('svskhd', 'p1', 1, 't', 'flattened', "
        "'{}', 'v', 'c')",
        "INSERT INTO studio.approvals (brand_id, project_id, revision, artifact, artifact_hash) "
        "VALUES ('svskhd', 'p1', 1, '{}', 'h')",
        "INSERT INTO studio.social_accounts (brand_id, platform, external_id, username) "
        "VALUES ('svskhd', 'instagram', '1', 'u')",
        "INSERT INTO studio.publications (brand_id, project_id, approval_id, account_id, platform, "
        "post_type, title, content_hash, publish_at, expires_at, idempotency_key, request_hash) "
        "SELECT 'svskhd', 'p1', a.id, s.id, 'instagram', 'reel', 't', 'h', now(), "
        "now() + interval '1 hour', 'k', 'h' FROM studio.approvals a, studio.social_accounts s",
    ):
        await _sql(scratch, stmt)
    r = await step("downgrade", "0059")
    assert r.returncode != 0 and "refusing to drop" in r.stderr
    assert await _sql(scratch, "SELECT count(*) FROM studio.publications") == [(1,)]


async def test_creative_runs_roll_back_only_while_empty(scratch: str) -> None:
    async def step(*args: str) -> subprocess.CompletedProcess[str]:
        return await asyncio.to_thread(_alembic, scratch, *args)

    assert (await step("upgrade", "0061")).returncode == 0
    usage = "INSERT INTO ai.usage (agent, budget, model, outcome) VALUES ('s', 'studio', 'm', 'ok')"
    await _sql(scratch, usage)
    # What was spent stays recorded, also through a rollback.
    r = await step("downgrade", "0060")
    assert r.returncode == 0, r.stderr[-2000:]
    assert await _sql(scratch, "SELECT budget FROM ai.usage") == [("studio",)]
    with pytest.raises(Exception, match="ck_usage_budget"):
        await _sql(scratch, usage)
    assert (await step("upgrade", "0061")).returncode == 0
    await _sql(
        scratch,
        "WITH j AS (INSERT INTO studio.jobs (brand_id, kind, idempotency_key, request_hash, "
        "payload) VALUES ('svskhd', 'creative', 'k', 'h', '{}') RETURNING id) "
        "INSERT INTO studio.creative_runs (brand_id, job_id, kind, reason, request, model, "
        "max_turns, max_seconds, max_cost_usd) "
        "SELECT 'svskhd', id, 'project', 'why', '{}', 'm', 1, 1, 1 FROM j",
    )
    r = await step("downgrade", "0060")
    assert r.returncode != 0 and "refusing to drop" in r.stderr


async def test_insights_roll_back_only_while_empty(scratch: str) -> None:
    async def step(*args: str) -> subprocess.CompletedProcess[str]:
        return await asyncio.to_thread(_alembic, scratch, *args)

    assert (await step("upgrade", "0062")).returncode == 0
    slot = (
        "INSERT INTO studio.posting_slots (brand_id, platform, weekday, local_time) "
        "VALUES ('svskhd', 'instagram', 0, '19:00')"
    )
    await _sql(scratch, slot)
    r = await step("downgrade", "0061")
    assert r.returncode == 0, r.stderr[-2000:]
    assert (await step("upgrade", "0062")).returncode == 0
    report = (
        "INSERT INTO studio.weekly_reports (brand_id, week_start, report) "
        "VALUES ('svskhd', '{}', '{{}}')"
    )
    with pytest.raises(Exception, match="ck_weekly_reports_monday"):
        await _sql(scratch, report.format("2026-12-22"))
    await _sql(scratch, report.format("2026-12-21"))
    r = await step("downgrade", "0061")
    assert r.returncode != 0 and "refusing to drop" in r.stderr


async def test_retention_rolls_back_only_without_archived_files(scratch: str) -> None:
    async def step(*args: str) -> subprocess.CompletedProcess[str]:
        return await asyncio.to_thread(_alembic, scratch, *args)

    assert (await step("upgrade", "0063")).returncode == 0
    r = await step("downgrade", "0062")
    assert r.returncode == 0, r.stderr[-2000:]
    assert (await step("upgrade", "0063")).returncode == 0
    await _sql(scratch, "INSERT INTO studio.projects (brand_id, id) VALUES ('svskhd', 'p')")
    asset = (
        "INSERT INTO studio.assets (brand_id, project_id, id, path, role, media_type, sha256, "
        "bytes, mtime_ns, inode, quarantined_at, purged_at) VALUES ('svskhd', 'p', 'a', 'x', "
        "'export', 'video/mp4', repeat('0', 64), 1, 1, 1, {}, {})"
    )
    with pytest.raises(Exception, match="ck_assets_purged"):
        await _sql(scratch, asset.format("NULL", "now()"))
    await _sql(scratch, asset.format("now()", "NULL"))
    r = await step("downgrade", "0062")
    assert r.returncode != 0 and "restore them first" in r.stderr


async def test_generated_media_roll_back_only_while_unused(scratch: str) -> None:
    async def step(*args: str) -> subprocess.CompletedProcess[str]:
        return await asyncio.to_thread(_alembic, scratch, *args)

    for args in (("upgrade", "0065"), ("downgrade", "0064"), ("upgrade", "0065")):
        r = await step(*args)
        assert r.returncode == 0, r.stderr[-2000:]
    await _sql(
        scratch,
        "WITH j AS (INSERT INTO studio.jobs (brand_id, kind, payload, idempotency_key, "
        "request_hash) VALUES ('svskhd', 'image', '{}', 'k', repeat('0', 64)) RETURNING id) "
        "INSERT INTO studio.creative_runs (brand_id, job_id, kind, reason, request, model, "
        "max_turns, max_seconds, max_cost_usd) SELECT 'svskhd', id, 'image', 'r', '{}', 'm', "
        "1, 1, 1 FROM j",
    )
    r = await step("downgrade", "0064")
    assert r.returncode != 0 and "refusing" in r.stderr


async def test_creative_activity_rolls_back(scratch: str) -> None:
    async def step(*args: str) -> subprocess.CompletedProcess[str]:
        return await asyncio.to_thread(_alembic, scratch, *args)

    for args in (("upgrade", "0064"), ("downgrade", "0063"), ("upgrade", "0064")):
        r = await step(*args)
        assert r.returncode == 0, r.stderr[-2000:]


async def test_the_library_rolls_back_only_while_empty(scratch: str) -> None:
    async def step(*args: str) -> subprocess.CompletedProcess[str]:
        return await asyncio.to_thread(_alembic, scratch, *args)

    for args in (("upgrade", "0066"), ("downgrade", "0065"), ("upgrade", "0066")):
        r = await step(*args)
        assert r.returncode == 0, r.stderr[-2000:]
    item = (
        "INSERT INTO studio.library_items (brand_id, kind, name, rights, attribution, template) "
        "VALUES ('svskhd', 'template', 'n', '{}', '{}', {})"
    )
    with pytest.raises(Exception, match="ck_library_items_attribution"):
        await _sql(scratch, item.format("cc_by", "", "'{}'"))
    with pytest.raises(Exception, match="ck_library_items_content"):
        await _sql(scratch, item.format("own", "", "NULL"))
    await _sql(scratch, item.format("own", "", "'{}'"))
    r = await step("downgrade", "0065")
    assert r.returncode != 0 and "refusing" in r.stderr


async def test_content_rules_roll_back_only_while_there_are_none(scratch: str) -> None:
    async def step(*args: str) -> subprocess.CompletedProcess[str]:
        return await asyncio.to_thread(_alembic, scratch, *args)

    for args in (("upgrade", "0067"), ("downgrade", "0066"), ("upgrade", "0067")):
        r = await step(*args)
        assert r.returncode == 0, r.stderr[-2000:]
    rule = (
        "INSERT INTO studio.content_rules (brand_id, name, instructions, weekdays, local_time, "
        "ends_on, max_usd) VALUES ('svskhd', 'n', 'i', '{}', '09:00', '2027-01-31', 1)"
    )
    for days in ("{}", "{7}"):
        with pytest.raises(Exception, match="ck_content_rules_weekdays"):
            await _sql(scratch, rule.replace("{}", days))
    await _sql(scratch, rule.replace("{}", "{0,4}"))
    r = await step("downgrade", "0066")
    assert r.returncode != 0 and "refusing" in r.stderr


async def test_the_list_of_copies_can_be_forgotten(scratch: str) -> None:
    for args in (("upgrade", "0068"), ("downgrade", "0067"), ("upgrade", "0068")):
        r = await asyncio.to_thread(_alembic, scratch, *args)
        assert r.returncode == 0, r.stderr[-2000:]
    row = "INSERT INTO studio.media_copies (sha256, bytes) VALUES ('{}', 1)"
    with pytest.raises(Exception, match="ck_media_copies_sha256"):
        await _sql(scratch, row.format("x"))
    await _sql(scratch, row.format("a" * 64))
    r = await asyncio.to_thread(_alembic, scratch, "downgrade", "0067")
    assert r.returncode == 0, r.stderr[-2000:]


async def test_found_content_rolls_back_only_while_there_is_none(scratch: str) -> None:
    for args in (("upgrade", "0069"), ("downgrade", "0068"), ("upgrade", "0069")):
        r = await asyncio.to_thread(_alembic, scratch, *args)
        assert r.returncode == 0, r.stderr[-2000:]
    row = "INSERT INTO studio.content_items (brand_id, source_key, title, video_sha256) VALUES "
    with pytest.raises(Exception, match="ck_content_items_video_sha256"):
        await _sql(scratch, row + "('svskhd', 'a:b', 't', 'x')")
    await _sql(scratch, row + "('svskhd', 'a:b', 't', NULL)")
    r = await asyncio.to_thread(_alembic, scratch, "downgrade", "0068")
    assert r.returncode != 0 and "refusing" in r.stderr
    await _sql(scratch, "DELETE FROM studio.content_items")
    await _sql(
        scratch,
        "INSERT INTO studio.projects (brand_id, id, labels) "
        "VALUES ('svskhd', 'l', '{\"hook\": \"q\"}')",
    )
    r = await asyncio.to_thread(_alembic, scratch, "downgrade", "0068")
    assert r.returncode != 0 and "refusing" in r.stderr


async def test_schedules_outside_studio_can_be_forgotten(scratch: str) -> None:
    for args in (("upgrade", "0070"), ("downgrade", "0069"), ("upgrade", "0070")):
        r = await asyncio.to_thread(_alembic, scratch, *args)
        assert r.returncode == 0, r.stderr[-2000:]


async def test_a_project_follows_one_content_of_its_own_brand(scratch: str) -> None:
    for args in (("upgrade", "0071"), ("downgrade", "0070"), ("upgrade", "0071")):
        r = await asyncio.to_thread(_alembic, scratch, *args)
        assert r.returncode == 0, r.stderr[-2000:]
    await _sql(scratch, "INSERT INTO studio.projects (brand_id, id) VALUES ('svskhd', 'p')")
    row = "INSERT INTO studio.content_items (brand_id, source_key, title, project_id) VALUES "
    await _sql(scratch, row + "('svskhd', 'a:1', 't', 'p'), ('svskhd', 'a:2', 't', NULL)")
    with pytest.raises(Exception, match="uq_content_items_project"):
        await _sql(scratch, row + "('svskhd', 'a:3', 't', 'p')")
    with pytest.raises(Exception, match="fk_content_items_project"):
        await _sql(scratch, row + "('motiondozze', 'a:4', 't', 'p')")
    r = await asyncio.to_thread(_alembic, scratch, "downgrade", "0070")
    assert r.returncode == 0, r.stderr[-2000:]


async def test_context_goes_only_while_it_is_empty(scratch: str) -> None:
    """0073: what projects know, tasks and corrections. Old revisions stay as they were."""

    async def step(*args: str) -> subprocess.CompletedProcess[str]:
        return await asyncio.to_thread(_alembic, scratch, *args)

    assert (await step("upgrade", "0072")).returncode == 0
    await _sql(scratch, "INSERT INTO studio.projects (brand_id, id) VALUES ('svskhd', 'p1')")
    r = await step("upgrade", "0073")
    assert r.returncode == 0, r.stderr[-2000:]
    assert (await step("downgrade", "0072")).returncode == 0
    gone = "SELECT to_regclass('studio.agent_tasks'), to_regclass('studio.corrections')"
    assert await _sql(scratch, gone) == [(None, None)]
    assert (await step("upgrade", "0073")).returncode == 0
    await _sql(
        scratch,
        "INSERT INTO studio.brand_context (brand_id, section, version, body)"
        " VALUES ('svskhd', 'voice', 1, '{}')",
    )
    r = await step("downgrade", "0072")
    assert r.returncode != 0 and "refusing to drop" in r.stderr
    assert await _sql(scratch, "SELECT version FROM studio.brand_context") == [(1,)]
    assert await _sql(scratch, "SELECT id FROM studio.projects") == [("p1",)]
