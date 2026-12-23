"""The music library service (app/music/library.py) against PostgreSQL.

Ingest + SHA-256 dedup + file placement, staging refusals, client isolation, list filters,
pagination and sort, update permissions, archive and purge rules, usage recording.
"""

from __future__ import annotations

import importlib
import io
import shutil
import subprocess
import sys
import types
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.datastructures import UploadFile

import app.music as music_pkg
from app.core.config import Settings
from app.models.music import MusicClient, MusicRenderJob, MusicTrack, MusicTrackUsage
from app.music import storage
from app.music.contracts import MusicError, Viewer
from app.music.library import LibraryService, track_out
from app.schemas.music import TrackFilters, TrackMetadataIn, TrackUpdateIn

pytestmark = pytest.mark.db

ADMIN = Viewer(client_id=None, client_slug=None, scopes=frozenset({"music:admin"}))
EVIDENCE = {"document_url": "https://example.com/licence", "captured_at": "2026-11-01T00:00:00Z"}


def _sniff(head: bytes) -> str | None:
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head[:3] == b"ID3" or head[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return "mp3"
    if head[:4] == b"\x89PNG":
        return "png"
    return None


def _module(monkeypatch: pytest.MonkeyPatch, name: str) -> types.ModuleType:
    try:
        return importlib.import_module(f"app.music.{name}")
    except ImportError:
        mod = types.ModuleType(f"app.music.{name}")
        monkeypatch.setitem(sys.modules, f"app.music.{name}", mod)
        monkeypatch.setattr(music_pkg, name, mod, raising=False)
        return mod


@pytest.fixture
def refusal() -> dict[str, str | None]:
    return {"reason": None}


@pytest.fixture(autouse=True)
def stubs(monkeypatch: pytest.MonkeyPatch, refusal: dict[str, str | None]) -> Iterator[None]:
    media = _module(monkeypatch, "media")
    if not hasattr(media, "sniff"):
        monkeypatch.setattr(media, "sniff", _sniff, raising=False)
    cleanup = _module(monkeypatch, "cleanup")
    monkeypatch.setattr(
        cleanup, "write_refusal", lambda settings, *, for_render: refusal["reason"], raising=False
    )
    yield


@pytest.fixture
async def maker(db_clean: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(db_clean)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def db(maker: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    async with maker() as session:
        yield session


@pytest.fixture
async def clients(db: AsyncSession) -> tuple[Viewer, Viewer]:
    out = []
    for slug in ("aquakart", "other-app"):
        c = MusicClient(slug=slug, name=slug, scopes=["music:read", "music:upload"])
        db.add(c)
        await db.flush()
        out.append(
            Viewer(
                client_id=c.id,
                client_slug=slug,
                scopes=frozenset({"music:read", "music:upload", "music:write", "music:delete"}),
            )
        )
    await db.commit()
    return out[0], out[1]


@pytest.fixture
def svc(db: AsyncSession, settings: Settings) -> LibraryService:
    storage.ensure_dirs(settings)
    return LibraryService(db, settings)


_counter = iter(range(10_000))


def _wav(tmp_path: Path, seconds: float = 1.0) -> Path:
    freq = 200 + next(_counter) * 7  # different audio => different SHA-256
    out = tmp_path / f"tone{freq}.wav"
    if shutil.which("ffmpeg") is None:  # as the other music tests (TD-08)
        pytest.skip("needs ffmpeg")
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={freq}:duration={seconds}",
            str(out),
        ],
        check=True,
    )
    return out


def _upload(path: Path) -> UploadFile:
    return UploadFile(file=io.BytesIO(path.read_bytes()), filename="whatever.wav")


def _meta(**kw: Any) -> TrackMetadataIn:
    base: dict[str, Any] = {"title": "Calm Water", "artist": "Test Artist", "provider": "pixabay"}
    base.update(kw)
    return TrackMetadataIn.model_validate(base)


async def _add(
    svc: LibraryService, tmp_path: Path, viewer: Viewer = ADMIN, **kw: Any
) -> MusicTrack:
    staged, sha, size = await svc.stage_upload(_upload(_wav(tmp_path)))
    track, created = await svc.ingest(staged, sha, size, _meta(**kw), viewer)
    assert created
    await svc.db.commit()
    return track


async def _ready(db: AsyncSession, track: MusicTrack, **kw: Any) -> None:
    track.status = "ready"
    for k, v in kw.items():
        setattr(track, k, v)
    await db.commit()


# --- ingest ------------------------------------------------------------------------------


async def test_ingest_creates_pending_track_and_moves_file(
    svc: LibraryService, settings: Settings, tmp_path: Path
) -> None:
    wav = _wav(tmp_path)
    staged, sha, size = await svc.stage_upload(_upload(wav))
    assert staged.parent == storage.staging_dir(settings)
    assert size == wav.stat().st_size
    track, created = await svc.ingest(staged, sha, size, _meta(), ADMIN)
    await svc.db.commit()
    assert created
    assert track.status == "pending"
    assert track.visibility == "shared" and track.owner_client_id is None
    assert track.audio_format == "wav"
    assert track.storage_path == f"music/library/{sha[:2]}/{sha}.wav"
    master = settings.DATA_ROOT / track.storage_path
    assert master.read_bytes() == wav.read_bytes()
    assert oct(master.stat().st_mode & 0o777) == "0o640"
    assert not staged.exists()
    # Provider defaults fill the licence fields.
    assert track.licence_name == "Pixabay Content License"
    assert track.licence_url == "https://pixabay.com/service/license-summary/"
    out = track_out(settings, track, ADMIN)
    assert out.preview_url is None
    assert "storage_path" not in out.model_dump()
    assert out.licence.eligible_for_commercial_use is False
    assert out.licence.problems


async def test_duplicate_sha_returns_existing_and_removes_staged(
    svc: LibraryService, tmp_path: Path, clients: tuple[Viewer, Viewer]
) -> None:
    wav = _wav(tmp_path)
    s1, sha, size = await svc.stage_upload(_upload(wav))
    first, created = await svc.ingest(s1, sha, size, _meta(), ADMIN)
    await svc.db.commit()
    s2, sha2, _ = await svc.stage_upload(_upload(wav))
    assert sha2 == sha
    again, created2 = await svc.ingest(s2, sha, size, _meta(title="Other"), ADMIN)
    assert (created, created2) == (True, False)
    assert again.id == first.id and again.title == "Calm Water"
    assert not s2.exists()
    # A client uploading the same shared audio gets the shared track.
    s3, _, _ = await svc.stage_upload(_upload(wav))
    got, c3 = await svc.ingest(
        s3, sha, size, _meta(provider="manual", rights_confirmed=True), clients[0]
    )
    assert got.id == first.id and not c3
    # Archived: an admin still gets it back (left archived).
    await svc.archive(first, ADMIN)
    await svc.db.commit()
    s4, _, _ = await svc.stage_upload(_upload(wav))
    got, c4 = await svc.ingest(s4, sha, size, _meta(), ADMIN)
    assert got.status == "archived" and not c4 and not s4.exists()


async def test_duplicate_provider_track(svc: LibraryService, tmp_path: Path) -> None:
    await _add(svc, tmp_path, provider_track_id="px-1")
    staged, sha, size = await svc.stage_upload(_upload(_wav(tmp_path)))
    with pytest.raises(MusicError) as exc:
        await svc.ingest(staged, sha, size, _meta(provider_track_id="px-1"), ADMIN)
    assert (exc.value.code, exc.value.status) == ("duplicate_provider_track", 409)
    assert not staged.exists()


async def test_ingest_metadata_refusals(svc: LibraryService, tmp_path: Path) -> None:
    for meta, code in [
        (_meta(provider="manual"), "invalid_metadata"),
        (_meta(provider="nope"), "invalid_metadata"),
        (_meta(licence_status="allowed"), "invalid_metadata"),
        (_meta(commercial_use=True), "invalid_metadata"),
    ]:
        staged, sha, size = await svc.stage_upload(_upload(_wav(tmp_path)))
        with pytest.raises(MusicError) as exc:
            await svc.ingest(staged, sha, size, meta, ADMIN)
        assert exc.value.code == code
        assert not staged.exists()


async def test_rights_confirmed_by_recorded(
    svc: LibraryService, tmp_path: Path, clients: tuple[Viewer, Viewer]
) -> None:
    t = await _add(
        svc,
        tmp_path,
        clients[0],
        provider="manual",
        rights_confirmed=True,
        licence_status="allowed",
        commercial_use=True,
        licence_evidence={"reference": "C-1"},
    )
    assert t.licence_evidence["rights_confirmed_by"] == "aquakart"
    assert t.visibility == "private" and t.owner_client_id == clients[0].client_id
    await _ready(svc.db, t)
    assert track_out(svc.settings, t, clients[0]).licence.eligible_for_commercial_use
    assert track_out(svc.settings, t, clients[0]).owned_by_you
    a = await _add(svc, tmp_path, provider="manual", rights_confirmed=True)
    assert a.licence_evidence["rights_confirmed_by"] == "admin"


async def test_client_cannot_create_shared(
    svc: LibraryService, tmp_path: Path, clients: tuple[Viewer, Viewer]
) -> None:
    staged, sha, size = await svc.stage_upload(_upload(_wav(tmp_path)))
    with pytest.raises(MusicError) as exc:
        await svc.ingest(staged, sha, size, _meta(visibility="shared"), clients[0])
    assert (exc.value.code, exc.value.status) == ("shared_requires_admin", 403)


# --- staging -----------------------------------------------------------------------------


async def test_stage_refusals(
    svc: LibraryService, settings: Settings, tmp_path: Path, refusal: dict[str, str | None]
) -> None:
    png = tmp_path / "x.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 200)
    with pytest.raises(MusicError) as exc:
        await svc.stage_upload(_upload(png))
    assert (exc.value.code, exc.value.status) == ("unsupported_format", 415)
    assert list(storage.staging_dir(settings).iterdir()) == []

    small = LibraryService(svc.db, settings.model_copy(update={"MUSIC_MAX_UPLOAD_BYTES": 2048}))
    with pytest.raises(MusicError) as exc:
        await small.stage_upload(_upload(_wav(tmp_path)))
    assert (exc.value.code, exc.value.status) == ("too_large", 413)
    assert list(storage.staging_dir(settings).iterdir()) == []

    refusal["reason"] = "disk nearly full"
    with pytest.raises(MusicError) as exc:
        await svc.stage_upload(_upload(_wav(tmp_path)))
    assert (exc.value.code, exc.value.status) == ("insufficient_storage", 507)


async def test_stage_inbox_and_url(svc: LibraryService, settings: Settings, tmp_path: Path) -> None:
    wav = _wav(tmp_path)
    (storage.inbox_dir(settings) / "track one.wav").write_bytes(wav.read_bytes())
    staged, _sha, size = await svc.stage_inbox("track one.wav")
    assert staged.read_bytes() == wav.read_bytes() and size == wav.stat().st_size
    assert (storage.inbox_dir(settings) / "track one.wav").exists()
    for bad in ("missing.wav", "../etc/passwd", ".hidden"):
        with pytest.raises(MusicError) as exc:
            await svc.stage_inbox(bad)
        assert (exc.value.code, exc.value.status) == ("inbox_file_not_found", 404)
    with pytest.raises(MusicError) as exc:
        await svc.stage_url("https://example.com/a.mp3")
    assert (exc.value.code, exc.value.status) == ("url_import_disabled", 403)


# --- visibility, list, get ---------------------------------------------------------------


async def test_private_isolation(
    svc: LibraryService, tmp_path: Path, clients: tuple[Viewer, Viewer]
) -> None:
    a, b = clients
    shared = await _add(svc, tmp_path)
    mine = await _add(svc, tmp_path, a, provider="manual", rights_confirmed=True)
    theirs = await _add(svc, tmp_path, b, provider="manual", rights_confirmed=True)
    for t in (shared, mine, theirs):
        await _ready(svc.db, t)
    ids_a = {t.id for t in (await svc.list(TrackFilters(), a))[0]}
    ids_b = {t.id for t in (await svc.list(TrackFilters(), b))[0]}
    assert ids_a == {shared.id, mine.id}
    assert ids_b == {shared.id, theirs.id}
    assert await svc.get(theirs.id, a) is None
    assert (await svc.get(mine.id, a)) is not None
    assert (await svc.get(theirs.id, ADMIN)) is not None
    assert len((await svc.list(TrackFilters(), ADMIN))[0]) == 3
    # Duplicate of another client's private audio is refused without disclosing it.
    staged = svc.settings.DATA_ROOT / "x.part"
    staged.write_bytes(b"x")
    with pytest.raises(MusicError) as exc:
        await svc.ingest(
            staged, theirs.sha256, 1, _meta(provider="manual", rights_confirmed=True), a
        )
    assert exc.value.code == "duplicate_audio"
    # Category counts and stats are per viewer.
    counts = await svc.category_counts(a)
    assert sum(counts.values()) == 0


async def test_non_owners_cannot_read_unfinished_shared_tracks(
    svc: LibraryService, tmp_path: Path, clients: tuple[Viewer, Viewer]
) -> None:
    """A shared track that is pending or was rejected is invisible by id to non-owners, as in
    list(); the admin still reads it."""
    a, _ = clients
    track = await _add(svc, tmp_path)  # admin upload: shared, pending
    assert await svc.get(track.id, a) is None
    track.status = "rejected"
    await svc.db.commit()
    assert await svc.get(track.id, a) is None
    assert await svc.get(track.id, ADMIN) is not None
    await _ready(svc.db, track)
    assert await svc.get(track.id, a) is not None


async def test_list_filters_pagination_sort(
    svc: LibraryService, tmp_path: Path, clients: tuple[Viewer, Viewer]
) -> None:
    a, _ = clients
    specs = [
        ("Ocean Drift", "ambient", ["calm"], 30_000, 80, 0.2, True),
        ("City Pulse", "upbeat", ["energetic"], 60_000, 128, 0.9, True),
        ("Boardroom", "corporate", ["confident"], 120_000, 100, 0.5, False),
        ("Wave 100%", "nature-water", ["calm"], 15_000, 70, 0.1, True),
    ]
    tracks = []
    for title, cat, moods, ms, bpm, energy, commercial in specs:
        kw: dict[str, Any] = {
            "title": title,
            "categories": [cat],
            "moods": moods,
            "genre": "Electronic" if cat == "upbeat" else "Ambient",
        }
        if commercial:
            kw |= {
                "licence_status": "allowed",
                "commercial_use": True,
                "licence_evidence": EVIDENCE,
            }
        t = await _add(svc, tmp_path, **kw)
        await _ready(svc.db, t, duration_ms=ms, bpm=Decimal(bpm), energy=Decimal(str(energy)))
        tracks.append(t)
    pending = await _add(svc, tmp_path, title="Pending One")

    async def titles(**f: Any) -> list[str]:
        rows, _ = await svc.list(TrackFilters(**f), a)
        return [r.title for r in rows]

    assert sorted(await titles()) == sorted(s[0] for s in specs)
    assert "Pending One" not in await titles()
    assert await titles(q="ocean") == ["Ocean Drift"]
    assert await titles(q="100%") == ["Wave 100%"]
    assert await titles(q="%") == ["Wave 100%"]
    assert await titles(q="electronic") == ["City Pulse"]
    assert await titles(category="corporate") == ["Boardroom"]
    assert sorted(await titles(mood="calm")) == ["Ocean Drift", "Wave 100%"]
    assert await titles(genre="electronic") == ["City Pulse"]
    assert await titles(min_duration_s=50, max_duration_s=100) == ["City Pulse"]
    assert await titles(min_bpm=90, max_bpm=110) == ["Boardroom"]
    assert await titles(min_energy=0.8) == ["City Pulse"]
    assert await titles(max_energy=0.15) == ["Wave 100%"]
    assert "Boardroom" not in await titles(commercial_only=True)
    assert len(await titles(commercial_only=True)) == 3
    # Expired licences drop out of commercial_only.
    tracks[0].licence_expires_at = datetime.now(UTC) - timedelta(days=1)
    await svc.db.commit()
    assert "Ocean Drift" not in await titles(commercial_only=True)

    assert await titles(sort="title", order="asc") == [
        "Boardroom",
        "City Pulse",
        "Ocean Drift",
        "Wave 100%",
    ]
    assert (await titles(sort="duration", order="desc"))[:1] == ["Boardroom"]
    assert (await titles(sort="bpm", order="asc"))[0] == "Wave 100%"
    rows, total = await svc.list(TrackFilters(sort="title", order="asc", page=2, page_size=3), a)
    assert total == 4 and [r.title for r in rows] == ["Wave 100%"]
    rows, total = await svc.list(TrackFilters(page_size=1000), a)
    assert total == 4 and len(rows) == 4

    # Usage sort: a client ranks by its own usage.
    await svc.record_usage(tracks[2].id, a.client_id, "selected")
    await svc.record_usage(tracks[2].id, a.client_id, "render")
    await svc.record_usage(tracks[1].id, a.client_id, "selected")
    await svc.db.commit()
    assert (await titles(sort="usage", order="desc"))[:2] == ["Boardroom", "City Pulse"]

    # Admin: any status; a client asking for pending sees only its own.
    admin_rows, _ = await svc.list(TrackFilters(status="pending"), ADMIN)
    assert [r.id for r in admin_rows] == [pending.id]
    assert await titles(status="pending") == []


# --- update ------------------------------------------------------------------------------


async def test_update_permissions(
    svc: LibraryService, tmp_path: Path, clients: tuple[Viewer, Viewer]
) -> None:
    a, b = clients
    shared = await _add(svc, tmp_path)
    mine = await _add(svc, tmp_path, a, provider="manual", rights_confirmed=True)

    async def refused(track: MusicTrack, patch: dict[str, Any], viewer: Viewer) -> str:
        with pytest.raises(MusicError) as exc:
            await svc.update(track, TrackUpdateIn.model_validate(patch), viewer)
        return exc.value.code

    assert await refused(shared, {"title": "X"}, a) == "not_owner"
    assert await refused(mine, {"title": "X"}, b) == "not_owner"
    assert await refused(mine, {"status": "ready"}, a) == "status_requires_admin"
    assert await refused(mine, {"visibility": "shared"}, a) == "shared_requires_admin"
    assert await refused(mine, {"licence_status": "allowed"}, a) == "invalid_licence"
    assert await refused(mine, {"commercial_use": True}, a) == "invalid_licence"

    t = await svc.update(
        mine,
        TrackUpdateIn(
            title="Renamed",
            categories=["chill"],
            bpm=99.5,
            licence_status="allowed",
            commercial_use=True,
            licence_evidence={"reference": "INV-9"},
        ),
        a,
    )
    await svc.db.commit()
    assert t.title == "Renamed" and t.categories == ["chill"] and t.bpm == Decimal("99.50")
    # rights confirmation recorded at ingest survives an evidence edit
    assert t.licence_evidence == {"reference": "INV-9", "rights_confirmed_by": "aquakart"}

    s = await svc.update(
        shared,
        TrackUpdateIn(
            status="ready", licence_status="allowed", commercial_use=True, licence_evidence=EVIDENCE
        ),
        ADMIN,
    )
    assert s.status == "ready" and s.commercial_use
    assert track_out(svc.settings, s, a).licence.eligible_for_commercial_use
    assert await refused(shared, {"visibility": "private"}, ADMIN) == "private_requires_client"
    m = await svc.update(mine, TrackUpdateIn(visibility="shared"), ADMIN)
    assert m.visibility == "shared"


# --- archive / purge ---------------------------------------------------------------------


async def test_archive_and_purge(
    svc: LibraryService, settings: Settings, tmp_path: Path, clients: tuple[Viewer, Viewer]
) -> None:
    a, b = clients
    mine = await _add(svc, tmp_path, a, provider="manual", rights_confirmed=True)
    await _ready(svc.db, mine)
    with pytest.raises(MusicError) as exc:
        await svc.archive(mine, b)
    assert exc.value.code == "not_owner"
    with pytest.raises(MusicError) as exc:
        await svc.archive(mine, a, purge=True)
    assert (exc.value.code, exc.value.status) == ("purge_requires_admin", 403)

    await svc.archive(mine, a)
    await svc.db.commit()
    assert mine.status == "archived"
    assert await svc.get(mine.id, a) is not None  # the owner still sees it
    assert [r.id for r in (await svc.list(TrackFilters(), a))[0]] == []

    shared = await _add(svc, tmp_path)
    await _ready(svc.db, shared)
    await svc.archive(shared, ADMIN)
    await svc.db.commit()
    assert await svc.get(shared.id, a) is None

    # Purge: refused while a render job is active, then removes the row and both files.
    master = settings.DATA_ROOT / shared.storage_path
    preview = settings.DATA_ROOT / storage.preview_relpath(shared.id)
    preview.write_bytes(b"ID3preview")
    shared.preview_path = storage.preview_relpath(shared.id)
    job = MusicRenderJob(
        client_id=a.client_id,
        idempotency_key="job-00001",
        request_digest="0" * 64,
        spec={},
        track_id=shared.id,
        status="running",
    )
    svc.db.add(job)
    await svc.db.commit()
    with pytest.raises(MusicError) as exc:
        await svc.archive(shared, ADMIN, purge=True)
    assert (exc.value.code, exc.value.status) == ("track_in_use", 409)
    job.status = "succeeded"
    await svc.db.commit()
    await svc.archive(shared, ADMIN, purge=True)
    await svc.db.commit()
    assert not master.exists() and not preview.exists()
    assert await svc.db.scalar(select(MusicTrack).where(MusicTrack.id == shared.id)) is None


# --- usage -------------------------------------------------------------------------------


async def test_usage_recording_and_recent(
    svc: LibraryService, tmp_path: Path, clients: tuple[Viewer, Viewer]
) -> None:
    a, b = clients
    t1 = await _add(svc, tmp_path)
    t2 = await _add(svc, tmp_path)
    await _ready(svc.db, t1, categories=["ambient"])
    await _ready(svc.db, t2)
    job_id = uuid.uuid4()
    await svc.record_usage(t1.id, a.client_id, "render", job_id=job_id, external_ref="post-1")
    await svc.record_usage(t1.id, a.client_id, "selected")
    await svc.record_usage(t2.id, b.client_id, "recommended")
    old = MusicTrackUsage(
        track_id=t2.id,
        client_id=a.client_id,
        context="selected",
        used_at=datetime.now(UTC) - timedelta(days=40),
    )
    svc.db.add(old)
    await svc.db.commit()
    with pytest.raises(MusicError):
        await svc.record_usage(t1.id, a.client_id, "bogus")

    assert await svc.recent_track_ids(a.client_id, 14) == {t1.id}
    assert await svc.recent_track_ids(a.client_id, 60) == {t1.id, t2.id}
    assert await svc.recent_track_ids(b.client_id, 14) == {t2.id}
    assert await svc.recent_track_ids(a.client_id, 0) == set()

    summary = await svc.usage_summary([t1.id, t2.id])
    assert summary[t1.id][0] == 2 and summary[t2.id][0] == 2
    assert (await svc.usage_summary([t2.id], a.client_id))[t2.id][0] == 1
    assert await svc.usage_summary([]) == {}

    out = track_out(svc.settings, t1, a, usage=summary[t1.id], with_waveform=True)
    assert out.usage_count == 2 and out.waveform == []

    assert (await svc.category_counts(a))["ambient"] == 1
    stats_a = await svc.stats(a)
    assert stats_a["usage"]["total"] == 2
    assert stats_a["usage"]["by_context"] == {"render": 1, "selected": 1}
    assert stats_a["usage"]["top_tracks"][0]["track_id"] == str(t1.id)
    assert stats_a["tracks"]["ready"] == 2 and stats_a["tracks"]["own_private"] == 0
    stats_admin = await svc.stats(ADMIN)
    assert stats_admin["usage"]["total"] == 3
    assert stats_admin["tracks"]["total"] == 2


def _load_cli() -> Any:
    import importlib.util

    path = Path(__file__).resolve().parents[1] / "scripts" / "music_import.py"
    spec = importlib.util.spec_from_file_location("music_import_cli_db", path)
    assert spec and spec.loader
    cli = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = cli
    spec.loader.exec_module(cli)
    return cli


async def test_cli_import_rows(
    maker: async_sessionmaker[AsyncSession], settings: Settings, tmp_path: Path
) -> None:
    cli = _load_cli()
    storage.ensure_dirs(settings)
    wav = _wav(tmp_path)
    (storage.inbox_dir(settings) / "one.wav").write_bytes(wav.read_bytes())
    (storage.inbox_dir(settings) / "same.wav").write_bytes(wav.read_bytes())
    rows = [
        cli.Row(1, "one.wav", {"title": "One", "artist": "A", "provider": "mixkit"}),
        cli.Row(2, "same.wav", {"title": "Same", "artist": "A", "provider": "mixkit"}),
        cli.Row(3, "missing.wav", {"title": "M", "artist": "A", "provider": "mixkit"}),
        cli.Row(4, "one.wav", {"title": "X", "artist": "A"}),  # manual without rights
    ]
    dry = await cli.import_rows(maker, settings, rows, dry_run=True)
    assert [o.result for o in dry] == ["valid", "valid", "refused", "refused"]
    async with maker() as db:
        assert (await db.scalars(select(MusicTrack))).all() == []
    real = await cli.import_rows(maker, settings, rows)
    assert [o.result for o in real] == ["created", "duplicate", "refused", "refused"]
    assert cli.summary(real) == {"created": 1, "duplicate": 1, "valid": 0, "refused": 2}
    assert list(storage.staging_dir(settings).iterdir()) == []
