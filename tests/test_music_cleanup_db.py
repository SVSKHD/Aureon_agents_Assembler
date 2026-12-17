"""app/music/cleanup.cleanup_once against Postgres: render expiry, orphan dirs, retention."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.db.session import build_engine, build_sessionmaker
from app.models.music import MusicClient, MusicRenderJob
from app.music import cleanup, storage

pytestmark = pytest.mark.db

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
async def maker(
    db_clean: str, settings: Settings
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = build_engine(settings)
    yield build_sessionmaker(engine)
    await engine.dispose()


async def _job(
    maker: async_sessionmaker[AsyncSession],
    settings: Settings,
    client_id: uuid.UUID,
    status: str,
    *,
    with_output: bool = True,
    **values: Any,
) -> uuid.UUID:
    job_id = uuid.uuid4()
    async with maker() as db, db.begin():
        db.add(
            MusicRenderJob(
                id=job_id,
                client_id=client_id,
                idempotency_key=str(job_id),
                request_digest="0" * 64,
                status=status,
                spec={},
                output_path=storage.render_output_relpath(job_id) if with_output else None,
                **values,
            )
        )
    if with_output:
        d = storage.render_job_dir(settings, job_id)
        d.mkdir(parents=True)
        (d / "output.mp4").write_bytes(b"render")
    return job_id


async def test_cleanup_once(maker: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    storage.ensure_dirs(settings)
    async with maker() as db, db.begin():
        client = MusicClient(slug="aquakart", name="Aquakart", scopes=["music:render"])
        db.add(client)
        await db.flush()
        cid = client.id

    # Permanent files that must survive every pass.
    master = settings.DATA_ROOT / storage.master_relpath("cd" * 32, "wav")
    master.parent.mkdir(parents=True)
    master.write_bytes(b"master")
    preview = settings.DATA_ROOT / storage.preview_relpath(uuid.uuid4())
    preview.write_bytes(b"preview")

    hour = timedelta(hours=1)
    expired = await _job(
        maker, settings, cid, "succeeded", expires_at=NOW - hour, finished_at=NOW - 25 * hour
    )
    fresh = await _job(
        maker, settings, cid, "succeeded", expires_at=NOW + hour, finished_at=NOW - hour
    )
    failed_no_expiry = await _job(
        maker, settings, cid, "failed", finished_at=NOW - 48 * hour, with_output=False
    )
    storage.render_job_dir(settings, failed_no_expiry).mkdir()
    running = await _job(maker, settings, cid, "running", started_at=NOW - 3 * hour)
    queued = await _job(maker, settings, cid, "queued")
    ancient = await _job(
        maker,
        settings,
        cid,
        "expired",
        with_output=False,
        finished_at=NOW - timedelta(days=settings.MUSIC_JOB_RETENTION_DAYS + 1),
    )
    orphan = storage.render_job_dir(settings, uuid.uuid4())
    orphan.mkdir()
    (orphan / "output.mp4").write_bytes(b"lost")
    stray = storage.renders_dir(settings) / "not-a-job"
    stray.mkdir()
    staged = storage.staging_dir(settings) / "abandoned.part"
    staged.write_bytes(b"x")
    # NOW is before the files' real mtimes: only the job rows can make anything old here.
    counts = await cleanup.cleanup_once(settings, maker, now=NOW)

    assert counts["expired"] == 2  # the succeeded one past expires_at + the old failed one
    assert counts["jobs_deleted"] == 1
    async with maker() as db:
        rows = {j.id: j for j in (await db.scalars(select(MusicRenderJob))).all()}
    assert ancient not in rows
    assert rows[expired].status == "expired" and rows[expired].output_path is None
    assert rows[failed_no_expiry].status == "expired"
    assert rows[fresh].status == "succeeded" and rows[fresh].output_path
    assert rows[running].status == "running" and rows[queued].status == "queued"
    assert not storage.render_job_dir(settings, expired).exists()
    assert not storage.render_job_dir(settings, failed_no_expiry).exists()
    for keep in (fresh, running, queued):
        assert (storage.render_job_dir(settings, keep) / "output.mp4").exists(), keep
    # Orphans younger than the grace period stay (the API may still be committing).
    assert orphan.exists() and stray.exists() and staged.exists()

    later = datetime.now(UTC) + timedelta(hours=3)
    counts = await cleanup.cleanup_once(settings, maker, now=later)
    assert not orphan.exists() and not stray.exists() and not staged.exists()
    assert counts["staging_removed"] == 1 and counts["render_dirs_removed"] >= 2
    # Active jobs keep their dirs whatever the clock says; the fresh output has now expired.
    for keep in (running, queued):
        assert (storage.render_job_dir(settings, keep) / "output.mp4").exists(), keep
    assert not storage.render_job_dir(settings, fresh).exists()
    # The permanent library and previews are never touched.
    assert master.read_bytes() == b"master" and preview.read_bytes() == b"preview"


def test_paths_are_relative_to_data_root(settings: Settings) -> None:
    job_id = uuid.uuid4()
    assert (settings.DATA_ROOT / storage.render_output_relpath(job_id)).parent == Path(
        storage.render_job_dir(settings, job_id)
    )
