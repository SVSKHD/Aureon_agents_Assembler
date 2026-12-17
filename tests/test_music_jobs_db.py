"""Render job service and one in-process worker cycle against Postgres (no network)."""

from __future__ import annotations

import shutil
import subprocess
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.models.music import MusicClient, MusicRenderJob, MusicTrack, MusicTrackUsage
from app.music import fetch, jobs, storage
from app.music.contracts import MusicError, Viewer
from app.schemas.music import RenderIn
from app.workers.music import MusicWorker

pytestmark = pytest.mark.db

HOST = "img.example.com"
SCOPES = frozenset({"music:read", "music:render"})


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


def _copy(src: Path, dest: Path) -> int:
    shutil.copy(src, dest)
    return dest.stat().st_size


def _write_junk(dest: Path) -> int:
    dest.write_bytes(b"not an image at all")
    return 19


@pytest.fixture
def cfg(settings: Settings) -> Settings:
    return settings.model_copy(
        update={
            "MUSIC_FETCH_HOSTS": [HOST],
            "MUSIC_MIN_FREE_GB": 0.0,
            "MUSIC_RENDER_QUEUE_MAX": 20,
            "MUSIC_POLL_SECONDS": 0.2,
        }
    )


@pytest.fixture
async def maker(db_clean: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(db_clean)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _client(
    maker: async_sessionmaker[AsyncSession], slug: str, cap: int | None = None
) -> Viewer:
    async with maker() as db, db.begin():
        c = MusicClient(slug=slug, name=slug, scopes=sorted(SCOPES), max_active_renders=cap)
        db.add(c)
        await db.flush()
        return Viewer(client_id=c.id, client_slug=slug, scopes=SCOPES)


async def _track(
    maker: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    eligible: bool = True,
    private_to: uuid.UUID | None = None,
    status: str = "ready",
    audio: bool = False,
) -> MusicTrack:
    sha = uuid.uuid4().hex * 2
    rel = storage.master_relpath(sha, "wav")
    if audio:
        dest = settings.DATA_ROOT / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        _ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=6", "-ac", "2", str(dest))
    async with maker() as db, db.begin():
        t = MusicTrack(
            title="Calm water",
            artist="Test",
            provider="pixabay",
            licence_name="Test licence",
            licence_status="allowed" if eligible else "unknown",
            licence_evidence={"reference": "INV-1"} if eligible else {},
            commercial_use=eligible,
            size_bytes=1000,
            sha256=sha,
            storage_path=rel,
            status=status,
            duration_ms=6000,
            segments=[],
            visibility="private" if private_to else "shared",
            owner_client_id=private_to,
        )
        db.add(t)
        await db.flush()
        return t


def _body(track_id: uuid.UUID | None, key: str = "render-0001", **kw: Any) -> RenderIn:
    body: dict[str, Any] = {
        "idempotency_key": key,
        "mode": "image",
        "images": [{"url": f"https://{HOST}/a.png"}],
        "output": {"width": 320, "height": 568, "duration_seconds": 2, "preset": "ultrafast"},
    }
    if track_id is not None:
        body["music"] = {"track_id": str(track_id), "start_seconds": 1.0}
    body.update(kw)
    return RenderIn.model_validate(body)


async def _submit(
    maker: async_sessionmaker[AsyncSession], cfg: Settings, viewer: Viewer, body: RenderIn
) -> tuple[MusicRenderJob, bool]:
    async with maker() as db, db.begin():
        return await jobs.submit(db, cfg, viewer, body)


async def test_submit_and_idempotency(
    maker: async_sessionmaker[AsyncSession], cfg: Settings
) -> None:
    v = await _client(maker, "aquakart")
    t = await _track(maker, cfg)
    job, created = await _submit(maker, cfg, v, _body(t.id))
    assert created and job.status == "queued" and job.track_id == t.id
    assert job.max_attempts == cfg.MUSIC_RENDER_MAX_ATTEMPTS
    assert job.timeout_seconds == cfg.MUSIC_RENDER_TIMEOUT_SECONDS
    again, created2 = await _submit(maker, cfg, v, _body(t.id))
    assert not created2 and again.id == job.id
    with pytest.raises(MusicError) as e:
        await _submit(maker, cfg, v, _body(t.id, commercial=False))
    assert (e.value.code, e.value.status) == ("idempotency_conflict", 409)
    # The same key from another client is a different job.
    other = await _client(maker, "other")
    job2, created3 = await _submit(maker, cfg, other, _body(t.id))
    assert created3 and job2.id != job.id
    async with maker() as db:
        assert await jobs.get_job(db, v, job.id) is not None
        assert await jobs.get_job(db, other, job.id) is None
        admin = Viewer(client_id=None, client_slug=None, scopes=frozenset({"music:admin"}))
        assert await jobs.get_job(db, admin, job.id) is not None
        stats = await jobs.render_stats(db, v)
        assert stats["by_status"]["queued"] == 1
        assert (await jobs.render_stats(db, admin))["by_status"]["queued"] == 2
    out = jobs.job_out(cfg, job)
    assert out.mode == "image" and out.output is None


async def test_submit_refusals(maker: async_sessionmaker[AsyncSession], cfg: Settings) -> None:
    v = await _client(maker, "aquakart")
    other = await _client(maker, "other")
    admin = Viewer(client_id=None, client_slug=None, scopes=frozenset({"music:admin"}))
    with pytest.raises(MusicError) as e:
        await _submit(maker, cfg, admin, _body(None))
    assert e.value.status == 403
    not_cleared = await _track(maker, cfg, eligible=False)
    with pytest.raises(MusicError) as e:
        await _submit(maker, cfg, v, _body(not_cleared.id))
    assert e.value.code == "licence_not_eligible" and e.value.status == 422
    # Internal draft (commercial False) may use it.
    _, created = await _submit(
        maker, cfg, v, _body(not_cleared.id, key="draft-0001", commercial=False)
    )
    assert created
    private = await _track(maker, cfg, private_to=other.client_id)
    with pytest.raises(MusicError) as e:
        await _submit(maker, cfg, v, _body(private.id, key="private-0001"))
    assert (e.value.code, e.value.status) == ("track_not_found", 404)
    _, ok = await _submit(maker, cfg, other, _body(private.id, key="private-0001"))
    assert ok
    pending = await _track(maker, cfg, status="pending")
    with pytest.raises(MusicError) as e:
        await _submit(maker, cfg, v, _body(pending.id, key="pending-0001"))
    assert e.value.code == "track_not_ready"
    with pytest.raises(MusicError) as e:
        bad = _body(None, key="host-00001", images=[{"url": "https://evil.example.net/a.png"}])
        await _submit(maker, cfg, v, bad)
    assert e.value.status == 422
    off = cfg.model_copy(update={"MUSIC_FETCH_HOSTS": []})
    with pytest.raises(MusicError) as e:
        await _submit(maker, off, v, _body(None, key="off-000001"))
    assert e.value.code == "fetch_disabled" and "MUSIC_FETCH_HOSTS" in e.value.message
    with pytest.raises(MusicError) as e:
        long = _body(None, key="long-00001", output={"duration_seconds": 500})
        await _submit(maker, cfg, v, long)
    assert e.value.code == "duration_too_long"


async def test_caps(maker: async_sessionmaker[AsyncSession], cfg: Settings) -> None:
    v = await _client(maker, "aquakart", cap=2)
    for i in range(2):
        await _submit(maker, cfg, v, _body(None, key=f"cap-{i:06d}"))
    with pytest.raises(MusicError) as e:
        await _submit(maker, cfg, v, _body(None, key="cap-999999"))
    assert (e.value.code, e.value.status) == ("too_many_active_jobs", 429)
    small = cfg.model_copy(update={"MUSIC_RENDER_QUEUE_MAX": 2})
    w = await _client(maker, "other")
    with pytest.raises(MusicError) as e:
        await _submit(maker, small, w, _body(None, key="queue-0001"))
    assert (e.value.code, e.value.status) == ("queue_full", 429)


async def test_cancel_and_remove(maker: async_sessionmaker[AsyncSession], cfg: Settings) -> None:
    v = await _client(maker, "aquakart")
    queued, _ = await _submit(maker, cfg, v, _body(None, key="cancel-0001"))
    async with maker() as db, db.begin():
        job = await jobs.cancel_or_remove(db, cfg, queued)
    assert job.status == "cancelled" and job.cancel_requested
    # As the route does it: the job loaded in the same session.
    attached, _ = await _submit(maker, cfg, v, _body(None, key="cancel-0004"))
    async with maker() as db, db.begin():
        loaded = await jobs.get_job(db, v, attached.id)
        assert loaded is not None
        job = await jobs.cancel_or_remove(db, cfg, loaded)
    assert job.status == "cancelled"

    running, _ = await _submit(maker, cfg, v, _body(None, key="cancel-0002"))
    async with maker() as db, db.begin():
        await db.execute(
            update(MusicRenderJob).where(MusicRenderJob.id == running.id).values(status="running")
        )
        running = await db.get(MusicRenderJob, running.id)  # type: ignore[assignment]
        job = await jobs.cancel_or_remove(db, cfg, running)
    assert job.status == "running" and job.cancel_requested

    done, _ = await _submit(maker, cfg, v, _body(None, key="cancel-0003"))
    out_dir = storage.render_job_dir(cfg, done.id)
    out_dir.mkdir(parents=True)
    (out_dir / "output.mp4").write_bytes(b"x")
    keep = storage.library_dir(cfg) / "keep.wav"
    keep.parent.mkdir(parents=True, exist_ok=True)
    keep.write_bytes(b"x")
    async with maker() as db, db.begin():
        await db.execute(
            update(MusicRenderJob)
            .where(MusicRenderJob.id == done.id)
            .values(
                status="succeeded",
                output_path=storage.render_output_relpath(done.id),
                output_size=1,
                finished_at=func.now(),
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        done = await db.get(MusicRenderJob, done.id)  # type: ignore[assignment]
        await db.refresh(done)
        out = jobs.job_out(cfg, done)
        assert out.output is not None and out.output.url is not None
        exp = int(out.output.url.split("exp=")[1].split("&")[0])
        sig = out.output.url.split("sig=")[1]
        assert jobs.verify(cfg, done.id, exp, sig)
        assert exp <= int((datetime.now(UTC) + timedelta(hours=1)).timestamp())
        job = await jobs.cancel_or_remove(db, cfg, done)
    assert job.status == "expired"
    assert not out_dir.exists() and keep.exists()
    assert jobs.job_out(cfg, job).output is not None
    assert jobs.job_out(cfg, job).output.url is None  # type: ignore[union-attr]
    async with maker() as db, db.begin():
        again = await jobs.cancel_or_remove(db, cfg, job)
    assert again.status == "expired"


async def test_wake(cfg: Settings, db_clean: str) -> None:
    from redis.asyncio import Redis

    redis = Redis.from_url(cfg.REDIS_URL)
    try:
        for _ in range(105):
            await jobs.wake(redis, cfg)
        assert await redis.llen(cfg.MUSIC_QUEUE_KEY) == 100
    finally:
        await redis.delete(cfg.MUSIC_QUEUE_KEY)
        await redis.aclose()


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
async def test_worker_cycle(
    maker: async_sessionmaker[AsyncSession],
    cfg: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage.ensure_dirs(cfg)
    src = tmp_path / "photo.png"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "color=c=teal:s=640x480",
        "-frames:v",
        "1",
        "-f",
        "image2",
        "-c:v",
        "png",
        str(src),
    )
    fetched: list[str] = []

    async def fake_download(url: str, dest: Path, **_kw: Any) -> int:
        fetch.check_url(url, cfg.MUSIC_FETCH_HOSTS)
        fetched.append(url)
        return _copy(src, dest)

    monkeypatch.setattr(fetch, "download", fake_download)
    v = await _client(maker, "aquakart")
    t = await _track(maker, cfg, audio=True)
    job, _ = await _submit(maker, cfg, v, _body(t.id, key="worker-0001", external_ref="post-42"))
    worker = MusicWorker(cfg, maker)
    assert await worker.run_once()
    assert not await worker.run_once()  # queue empty
    async with maker() as db:
        done = await db.get(MusicRenderJob, job.id)
        assert done is not None
        assert done.status == "succeeded", (done.error_code, done.error)
        assert done.progress == 100 and done.attempts == 1
        assert done.output_probe["faststart"] and done.output_probe["width"] == 320
        assert done.output_sha256 and done.output_size
        usage = (await db.scalars(select(MusicTrackUsage))).all()
    assert fetched == [f"https://{HOST}/a.png"]
    work = storage.render_job_dir(cfg, job.id)
    assert sorted(p.name for p in work.iterdir()) == ["output.mp4"]
    assert len(usage) == 1
    assert (usage[0].context, usage[0].job_id, usage[0].external_ref) == (
        "render",
        job.id,
        "post-42",
    )
    out = jobs.job_out(cfg, done)
    assert out.output is not None and out.output.url and out.output.probe is not None

    # Recovery: a running job with a lapsed lease is requeued; one out of attempts fails.
    j2, _ = await _submit(maker, cfg, v, _body(None, key="worker-0002"))
    j3, _ = await _submit(maker, cfg, v, _body(None, key="worker-0003"))
    async with maker() as db, db.begin():
        await db.execute(
            update(MusicRenderJob)
            .where(MusicRenderJob.id == j2.id)
            .values(
                status="running", attempts=1, locked_until=datetime.now(UTC) - timedelta(seconds=5)
            )
        )
        await db.execute(
            update(MusicRenderJob)
            .where(MusicRenderJob.id == j3.id)
            .values(status="running", attempts=2, locked_until=None)
        )
    assert await worker.recover() == 1
    async with maker() as db:
        assert (await db.get(MusicRenderJob, j2.id)).status == "queued"  # type: ignore[union-attr]
        failed = await db.get(MusicRenderJob, j3.id)
        assert failed is not None and failed.status == "failed"
        assert failed.error_code == "worker_stopped"


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
async def test_worker_input_failure_cleans_up(
    maker: async_sessionmaker[AsyncSession],
    cfg: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage.ensure_dirs(cfg)

    async def junk_download(url: str, dest: Path, **_kw: Any) -> int:
        return _write_junk(dest)

    monkeypatch.setattr(fetch, "download", junk_download)
    v = await _client(maker, "aquakart")
    job, _ = await _submit(maker, cfg, v, _body(None, key="junk-00001"))
    worker = MusicWorker(cfg, maker)
    assert await worker.run_once()
    async with maker() as db:
        done = await db.get(MusicRenderJob, job.id)
    assert done is not None and done.status == "failed" and done.error_code
    assert "Traceback" not in (done.error or "")
    assert not storage.render_job_dir(cfg, job.id).exists()
