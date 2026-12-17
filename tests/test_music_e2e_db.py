"""Aureon Music end to end (docs/46-music.md): HTTP API + the in-process music worker + Postgres.

Admin-managed clients and keys, uploads with licence evidence, worker analysis, browsing,
previews with Range, recommendations, renders (small and full default spec, FFprobe-checked),
signed downloads, silent renders, licence refusals, cancellation (queued and mid-render), usage
history, cleanup, a restart on the same DB and DATA_ROOT, concurrency, and hostile inputs.

No network: every medium is generated with ffmpeg lavfi in tmp dirs, and fetch.download is
replaced by a copy of a local PNG (the real check_url still runs, so the host allowlist and
the IP-literal rules are exercised; it does no DNS).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import shutil
import subprocess
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.main import create_app
from app.music import cleanup, fetch, jobs, storage
from app.music.scopes import CONSUMER_SCOPES
from app.workers.music import MusicWorker
from tests.conftest import TEST_DATABASE_URL, TEST_REDIS_URL
from tests.test_finance_db import Env, EnvFactory, make_env

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg/ffprobe"),
]
__all__ = ["make_env"]  # the fixture, re-exported for this module

ADMIN = "/api/v1/music/admin"
API = "/api/v1/music"
CDN = "cdn.aquakart.example"
PUBLIC_BASE = "https://api.music.example"
MAX_UPLOAD = 2 * 1024 * 1024
OPS_SCOPES = ["music:upload", "music:admin"]


# --- fixtures --------------------------------------------------------------------------------


@pytest.fixture
def settings(data_root: Path) -> Settings:
    return Settings(
        ENV="test",
        DATABASE_URL=TEST_DATABASE_URL or "postgresql+asyncpg://x:x@127.0.0.1:1/none",
        REDIS_URL=TEST_REDIS_URL,
        DATA_ROOT=data_root,
        SECRET_KEY="t" * 40,
        CORS_ORIGINS="http://localhost:5173",
        HEALTH_CHECK_TIMEOUT=1.0,
        GITHUB_TOKEN=None,
        DISCORD_WEBHOOK_URL=None,
        ANTHROPIC_API_KEY=None,
        IMAGE_PAUSE_WINDOWS=[],
        MUSIC_FETCH_HOSTS=[CDN],
        MUSIC_PUBLIC_BASE_URL=PUBLIC_BASE,
        MUSIC_MIN_FREE_GB=0.0,
        MUSIC_MAX_UPLOAD_BYTES=MAX_UPLOAD,
        MUSIC_POLL_SECONDS=0.2,
        MUSIC_RATE_PER_MINUTE=10_000,
        MUSIC_FAILED_AUTH_PER_MINUTE=1000,
    )


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


@dataclass(frozen=True)
class Media:
    sine: Path  # 440 Hz tone, no beat
    click: Path  # clicks every 0.5 s: 120 BPM
    pulse: Path  # bass + clicks every 0.6 s: 100 BPM (FLAC)
    unknown: Path  # a tremolo tone, uploaded with licence_status "unknown"
    png: Path  # a 640x480 render input


@pytest.fixture(scope="module")
def media(tmp_path_factory: pytest.TempPathFactory) -> Media:
    d = tmp_path_factory.mktemp("e2e-media")
    mp3 = ["-c:a", "libmp3lame", "-b:a", "128k"]
    _ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=20", *mp3, str(d / "sine.mp3"))
    _ffmpeg(
        "-f", "lavfi", "-i",
        r"aevalsrc=0.9*sin(2*PI*1000*t)*exp(-40*mod(t\,0.5)):s=44100:d=20",
        *mp3, str(d / "click.mp3"),
    )  # fmt: skip
    _ffmpeg(
        "-f", "lavfi", "-i",
        r"aevalsrc=0.6*sin(2*PI*110*t)+0.4*sin(2*PI*1500*t)*exp(-30*mod(t\,0.6)):s=44100:d=20",
        "-c:a", "flac", str(d / "pulse.flac"),
    )  # fmt: skip
    _ffmpeg(
        "-f", "lavfi", "-i",
        "aevalsrc=0.5*sin(2*PI*330*t)*(0.5+0.5*sin(2*PI*2*t)):s=44100:d=20",
        *mp3, str(d / "unknown.mp3"),
    )  # fmt: skip
    _ffmpeg(
        "-f", "lavfi", "-i", "color=c=teal:s=640x480", "-frames:v", "1",
        "-f", "image2", "-c:v", "png", str(d / "product.png"),
    )  # fmt: skip
    return Media(
        sine=d / "sine.mp3",
        click=d / "click.mp3",
        pulse=d / "pulse.flac",
        unknown=d / "unknown.mp3",
        png=d / "product.png",
    )


@pytest.fixture
def fetched(monkeypatch: pytest.MonkeyPatch, media: Media) -> list[str]:
    """Render inputs come from the local PNG; the real URL check still applies."""
    seen: list[str] = []

    async def fake_download(url: str, dest: Path, *, allowed_hosts: Any, **_kw: Any) -> int:
        fetch.check_url(url, allowed_hosts)
        seen.append(url)
        await asyncio.to_thread(shutil.copy, media.png, dest)
        return media.png.stat().st_size

    monkeypatch.setattr(fetch, "download", fake_download)
    return seen


@pytest.fixture
async def env(make_env: EnvFactory) -> AsyncIterator[Env]:
    async with make_env() as e:
        storage.ensure_dirs(e.app.state.settings)
        yield e


# --- helpers ---------------------------------------------------------------------------------


def _bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def anon(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="https://test")


async def make_client(env: Env, slug: str, scopes: list[str], **extra: Any) -> tuple[str, str]:
    """(client id, plaintext key), created through the admin routes like an operator would."""
    body = {"slug": slug, "name": slug.title(), "scopes": scopes, **extra}
    r = await env.send("admin", "POST", f"{ADMIN}/clients", json=body)
    assert r.status_code == 201, r.text
    cid = r.json()["id"]
    r = await env.send("admin", "POST", f"{ADMIN}/clients/{cid}/keys", json={"name": "e2e"})
    assert r.status_code == 201, r.text
    assert r.headers["cache-control"] == "no-store"
    key = r.json()["api_key"]
    assert key.startswith("amk_") and sorted(r.json()["key"]["scopes"]) == sorted(scopes)
    return cid, key


def licensed(title: str, **over: Any) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "title": title,
        "artist": "Aureon Test Studio",
        "provider": "manual",
        "licence_name": "Commissioned music agreement (test)",
        "licence_status": "allowed",
        "commercial_use": True,
        "attribution_required": False,
        "rights_confirmed": True,
        "licence_evidence": {
            "document_url": "https://contracts.example.com/music/agreement-001",
            "captured_at": "2026-12-01T00:00:00Z",
            "reference": f"CONTRACT-{title.upper().replace(' ', '-')}",
            "notes": "e2e test evidence",
        },
        "instrumental": True,
        "genre": "ambient",
        "moods": ["calm", "clean"],
        "categories": ["nature-water", "ambient"],
        "tags": ["e2e"],
    }
    meta.update(over)
    return meta


@dataclass
class Library:
    aquakart: str  # key
    ops: str  # key
    aquakart_id: str
    tracks: dict[str, str] = field(default_factory=dict)  # name -> track id


async def upload(c: AsyncClient, key: str, path: Path, meta: dict[str, Any]) -> Any:
    return await c.post(
        f"{API}/tracks/upload",
        headers=_bearer(key),
        files={"file": (path.name, await asyncio.to_thread(path.read_bytes), "audio/mpeg")},
        data={"metadata": json.dumps(meta)},
    )


async def analyse_pending(env: Env) -> list[str]:
    """Run the worker's pending-track step until nothing is pending. Returns the outcomes."""
    worker = MusicWorker(env.app.state.settings, env.maker)
    outcomes: list[str] = []
    for _ in range(20):
        track = await worker.claim_track()
        if track is None:
            break
        outcomes.append(await worker.analyse_track(track))
    return outcomes


async def bootstrap(env: Env, media: Media) -> Library:
    """Clients + keys, three licensed tracks and one with an unknown licence, all analysed."""
    aq_id, aq_key = await make_client(
        env, "aquakart", sorted(CONSUMER_SCOPES), rate_limit_per_minute=10_000
    )
    _, ops_key = await make_client(env, "ops", OPS_SCOPES, rate_limit_per_minute=10_000)
    lib = Library(aquakart=aq_key, ops=ops_key, aquakart_id=aq_id)
    uploads = {
        "sine": (media.sine, licensed("Still Water", categories=["nature-water", "luxury"])),
        "click": (
            media.click,
            licensed("Clean Pulse", categories=["technology", "nature-water"], moods=["modern"]),
        ),
        "pulse": (
            media.pulse,
            licensed("Pure Flow", categories=["nature-water", "upbeat"], genre="electronic"),
        ),
        "unknown": (
            media.unknown,
            licensed(
                "Unverified Tide",
                licence_status="unknown",
                commercial_use=False,
                licence_evidence={},
                categories=["nature-water", "luxury"],
            ),
        ),
    }
    async with anon(env.app) as c:
        for name, (path, meta) in uploads.items():
            r = await upload(c, ops_key, path, meta)
            assert r.status_code == 201, r.text
            body = r.json()
            assert body["created"] is True and body["track"]["status"] == "pending"
            assert body["track"]["visibility"] == "shared"  # an admin (ops) upload
            lib.tracks[name] = body["track"]["id"]
    assert await analyse_pending(env) == ["ready"] * 4
    return lib


async def run_jobs(env: Env) -> int:
    worker = MusicWorker(env.app.state.settings, env.maker)
    n = 0
    while await worker.run_once():
        n += 1
    return n


def render_body(key: str, track_id: str | None = None, **over: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "idempotency_key": key,
        "mode": "image",
        "images": [{"url": f"https://{CDN}/products/ro-purifier.png"}],
        "output": {"width": 540, "height": 960, "duration_seconds": 4, "preset": "ultrafast"},
        "external_ref": f"post-{key}",
    }
    if track_id is not None:
        body["music"] = {"track_id": track_id}
    body.update(over)
    return body


def local(url: str) -> str:
    assert url.startswith(PUBLIC_BASE + "/api/v1/music/renders/"), url
    return url.removeprefix(PUBLIC_BASE)


def ffprobe(path: Path) -> dict[str, Any]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        check=True,
        capture_output=True,
    ).stdout
    data: dict[str, Any] = json.loads(out)
    return data


def top_level_atoms(data: bytes) -> list[str]:
    atoms, pos = [], 0
    while pos + 8 <= len(data):
        size = int.from_bytes(data[pos : pos + 4], "big")
        kind = data[pos + 4 : pos + 8].decode("latin-1")
        if size == 1:
            size = int.from_bytes(data[pos + 8 : pos + 16], "big")
        atoms.append(kind)
        if size < 8:
            break
        pos += size
    return atoms


RECOMMEND = {
    "title": "Aquakart RO+UV water purifier for your kitchen",
    "description": "Pure, safe drinking water with a 7-stage RO purifier and mineral cartridge.",
    "product_category": "Water purifier",
    "caption": "Clean water, calm mind. Book a free demo today.",
    "brand_tone": "premium, calm, trustworthy",
    "target_duration_seconds": 10,
}


# --- the main flow ---------------------------------------------------------------------------


async def test_library_browse_preview_recommend_render_usage_cleanup_restart(
    env: Env, media: Media, fetched: list[str], settings: Settings
) -> None:
    lib = await bootstrap(env, media)
    aq = _bearer(lib.aquakart)
    unknown_id = lib.tracks["unknown"]
    eligible = {lib.tracks[n] for n in ("sine", "click", "pulse")}
    data_root = env.app.state.settings.DATA_ROOT

    async with anon(env.app) as c:
        # --- browse: pagination, filters, detail ---
        p1 = (await c.get(f"{API}/tracks?page_size=2&sort=title&order=asc", headers=aq)).json()
        p2 = (
            await c.get(f"{API}/tracks?page_size=2&page=2&sort=title&order=asc", headers=aq)
        ).json()
        assert (p1["total"], p2["total"], p1["page_size"]) == (4, 4, 2)
        titles = [t["title"] for t in p1["items"] + p2["items"]]
        assert titles == sorted(titles) and len(set(titles)) == 4
        assert "storage_path" not in json.dumps(p1) and "music/library" not in json.dumps(p1)

        com = (await c.get(f"{API}/tracks?commercial_only=true", headers=aq)).json()
        assert {t["id"] for t in com["items"]} == eligible
        tech = (await c.get(f"{API}/tracks?category=technology", headers=aq)).json()
        assert [t["id"] for t in tech["items"]] == [lib.tracks["click"]]
        fast = (await c.get(f"{API}/tracks?min_bpm=110&max_bpm=130", headers=aq)).json()
        assert lib.tracks["click"] in {t["id"] for t in fast["items"]}
        assert lib.tracks["pulse"] not in {t["id"] for t in fast["items"]}
        found = (await c.get(f"{API}/tracks?q=flow", headers=aq)).json()
        assert [t["id"] for t in found["items"]] == [lib.tracks["pulse"]]
        assert (await c.get(f"{API}/tracks?page_size=500", headers=aq)).status_code == 422

        details: dict[str, Any] = {}
        for name, tid in lib.tracks.items():
            r = await c.get(f"{API}/tracks/{tid}", headers=aq)
            assert r.status_code == 200, r.text
            t = details[name] = r.json()
            assert t["status"] == "ready" and t["duration_ms"] == pytest.approx(20_000, abs=150)
            assert t["energy"] is not None and 0 <= t["energy"] <= 1
            assert t["waveform"] is not None and len(t["waveform"]) == 200
            assert max(t["waveform"]) > 0
            assert t["segments"] and all(s["end_ms"] <= t["duration_ms"] for s in t["segments"])
            assert t["preview_url"] == f"/api/v1/music/tracks/{tid}/preview"
            assert t["usage_count"] == 0
        assert details["click"]["bpm"] == pytest.approx(120, abs=2)
        assert details["pulse"]["bpm"] == pytest.approx(100, abs=2)
        assert details["pulse"]["audio_format"] == "flac"
        bad = details["unknown"]["licence"]
        assert bad["eligible_for_commercial_use"] is False and bad["problems"]
        assert all(details[n]["licence"]["eligible_for_commercial_use"] for n in ("sine", "click"))

        # --- preview: MP3 with Range, never the master ---
        pv = f"{API}/tracks/{lib.tracks['sine']}/preview"
        full = await c.get(pv, headers=aq)
        assert full.status_code == 200 and full.headers["content-type"] == "audio/mpeg"
        assert full.headers.get("accept-ranges") == "bytes"
        assert full.content != media.sine.read_bytes()
        part = await c.get(pv, headers={**aq, "Range": "bytes=100-1099"})
        assert part.status_code == 206
        assert part.content == full.content[100:1100]
        assert part.headers["content-range"] == f"bytes 100-1099/{len(full.content)}"
        r = await c.get(pv, headers={**aq, "Range": f"bytes={len(full.content) + 10}-"})
        assert r.status_code == 416

        # --- categories ---
        cats = {x["id"]: x for x in (await c.get(f"{API}/categories", headers=aq)).json()["items"]}
        assert cats["nature-water"]["track_count"] == 4
        assert cats["technology"]["track_count"] == 1 and cats["cinematic"]["track_count"] == 0

        # --- recommend: water purifier ---
        r = await c.post(f"{API}/recommend", json=RECOMMEND, headers=aq)
        assert r.status_code == 200, r.text
        rec = r.json()
        assert 1 <= len(rec["items"]) <= 5 and rec["strategy"] == "deterministic"
        assert "nature-water" in rec["inferred_categories"]
        ids = [i["track"]["id"] for i in rec["items"]]
        assert unknown_id not in ids and set(ids) == eligible
        assert [i["rank"] for i in rec["items"]] == list(range(1, len(ids) + 1))
        for item in rec["items"]:
            seg = item["segment"]
            assert 0 <= seg["start_ms"] < seg["end_ms"] <= item["track"]["duration_ms"]
            assert item["reasons"]
        # Asking for non-commercial too lets the unknown track in; never by default.
        r = await c.post(
            f"{API}/recommend", json={**RECOMMEND, "commercial_only": False}, headers=aq
        )
        assert unknown_id in [i["track"]["id"] for i in r.json()["items"]]

        # --- render with music (small output) ---
        music_id = lib.tracks["click"]
        r = await c.post(f"{API}/render", json=render_body("aq-music-0001", music_id), headers=aq)
        assert r.status_code == 202, r.text
        job_id = r.json()["job"]["id"]
        assert r.json()["job"]["status"] == "queued" and r.json()["job"]["track_id"] == music_id
        assert await run_jobs(env) == 1
        assert fetched == [f"https://{CDN}/products/ro-purifier.png"]
        r = await c.get(f"{API}/jobs/{job_id}", headers=aq)
        job = r.json()
        assert job["status"] == "succeeded", job
        assert (job["progress"], job["attempts"], job["external_ref"]) == (
            100, 1, "post-aq-music-0001"
        )  # fmt: skip
        out = job["output"]
        probe = out["probe"]
        assert (probe["width"], probe["height"], probe["video_codec"]) == (540, 960, "h264")
        assert probe["audio_codec"] == "aac" and probe["faststart"] is True
        assert probe["duration_seconds"] == pytest.approx(4, abs=0.25)
        link = local(out["url"])
        assert "sig=" in link and "exp=" in link

        # --- download via the signed URL, no API key ---
        dl = await c.get(link)
        assert dl.status_code == 200 and dl.headers["content-type"] == "video/mp4"
        assert len(dl.content) == out["size_bytes"]
        assert hashlib.sha256(dl.content).hexdigest() == out["sha256"]
        rng = await c.get(link, headers={"Range": "bytes=0-1023"})
        assert rng.status_code == 206 and rng.content == dl.content[:1024]
        tampered = link[:-2] + ("AA" if not link.endswith("AA") else "BB")
        assert (await c.get(tampered)).status_code == 403
        past = int(time.time()) - 10
        sig = jobs.sign(env.app.state.settings, uuid.UUID(job_id), past)
        r = await c.get(f"{API}/renders/{job_id}/file", params={"exp": past, "sig": sig})
        assert r.status_code == 403 and r.json()["detail"]["code"] == "invalid_signature"
        other = jobs.sign(env.app.state.settings, uuid.uuid4(), past + 3600)
        r = await c.get(f"{API}/renders/{job_id}/file", params={"exp": past + 3600, "sig": other})
        assert r.status_code == 403

        # --- silent render ---
        r = await c.post(f"{API}/render", json=render_body("aq-silent-001"), headers=aq)
        assert r.status_code == 202, r.text
        silent_id = r.json()["job"]["id"]
        assert await run_jobs(env) == 1
        silent = (await c.get(f"{API}/jobs/{silent_id}", headers=aq)).json()
        assert silent["status"] == "succeeded", silent
        assert silent["track_id"] is None and silent["output"]["probe"]["audio_codec"] is None
        mp4 = data_root / storage.render_output_relpath(uuid.UUID(silent_id))
        streams = ffprobe(mp4)["streams"]
        assert [s["codec_type"] for s in streams] == ["video"]

        # --- licence refusal ---
        r = await c.post(f"{API}/render", json=render_body("aq-unknown-01", unknown_id), headers=aq)
        assert r.status_code == 422 and r.json()["detail"]["code"] == "licence_not_eligible"

        # --- usage history, then recommendations avoid the recently used track ---
        t = (await c.get(f"{API}/tracks/{music_id}", headers=aq)).json()
        assert t["usage_count"] == 1 and t["last_used_at"] is not None
        (row,) = await env.sql(
            "SELECT context, job_id::text, external_ref, client_id::text FROM music.track_usage"
        )
        assert row == ("render", job_id, "post-aq-music-0001", lib.aquakart_id)
        rec2 = (await c.post(f"{API}/recommend", json=RECOMMEND, headers=aq)).json()
        assert music_id not in [i["track"]["id"] for i in rec2["items"]]
        assert rec2["excluded_recent"] == 1 and len(rec2["items"]) == 2
        stats = (await c.get(f"{API}/stats", headers=aq)).json()
        assert stats["scope"] == "client" and stats["renders"]["by_status"]["succeeded"] == 2

        # --- cleanup: an expired output goes, the library stays ---
        await env.sql(
            "UPDATE music.render_jobs SET expires_at = now() - interval '1 minute' WHERE id = :i",
            i=job_id,
        )
        report = await cleanup.cleanup_once(env.app.state.settings, env.maker)
        assert report["expired"] == 1, report
        gone = (await c.get(f"{API}/jobs/{job_id}", headers=aq)).json()
        assert gone["status"] == "expired" and gone["output"]["url"] is None
        assert not storage.render_job_dir(env.app.state.settings, uuid.UUID(job_id)).exists()
        r = await c.get(link)  # the signature is still valid; the file is gone
        assert r.status_code in (404, 410) and r.json()["detail"]["code"] == "not_available"
        assert mp4.is_file()  # the silent render has not expired
        masters = await env.sql("SELECT storage_path, preview_path FROM music.tracks")
        assert len(masters) == 4
        for master, preview in masters:
            assert (data_root / master).is_file() and (data_root / preview).is_file()

    events = {r[0] for r in await env.sql("SELECT event_type FROM audit.audit_events")}
    assert {
        "music_client_created",
        "music_key_created",
        "music_track_uploaded",
        "music_render_submitted",
    } <= events

    # --- restart: a fresh app instance on the same DB and DATA_ROOT ---
    app2 = create_app(settings)
    async with LifespanManager(app2) as mgr, anon(mgr.app) as c2:
        page = (await c2.get(f"{API}/tracks?page_size=100", headers=aq)).json()
        assert page["total"] == 4 and {t["id"] for t in page["items"]} == set(lib.tracks.values())
        assert (await c2.get(f"{API}/jobs/{job_id}", headers=aq)).json()["status"] == "expired"
        again = (await c2.get(f"{API}/jobs/{silent_id}", headers=aq)).json()
        assert again["status"] == "succeeded" and again["output"]["url"]
        dl2 = await c2.get(local(again["output"]["url"]))
        assert dl2.status_code == 200 and dl2.content == mp4.read_bytes()
        pv2 = await c2.get(pv, headers=aq)
        assert pv2.status_code == 200 and pv2.content == full.content
        # The replay of an earlier submission still answers with the stored job.
        r = await c2.post(f"{API}/render", json=render_body("aq-silent-001"), headers=aq)
        assert r.status_code == 200 and r.json()["job"]["id"] == silent_id


# --- the full default output spec -------------------------------------------------------------


async def test_default_render_meets_the_social_video_spec(
    env: Env, media: Media, fetched: list[str], tmp_path: Path
) -> None:
    lib = await bootstrap(env, media)
    aq = _bearer(lib.aquakart)
    body = {
        "idempotency_key": "aq-default-0001",
        "mode": "image",
        "images": [{"url": f"https://{CDN}/products/softener.png"}],
        "music": {"track_id": lib.tracks["pulse"]},
    }
    async with anon(env.app) as c:
        r = await c.post(f"{API}/render", json=body, headers=aq)
        assert r.status_code == 202, r.text
        jid = r.json()["job"]["id"]
        assert await run_jobs(env) == 1
        job = (await c.get(f"{API}/jobs/{jid}", headers=aq)).json()
        assert job["status"] == "succeeded", job
        dl = await c.get(local(job["output"]["url"]))
        assert dl.status_code == 200
    out = tmp_path / "default.mp4"
    out.write_bytes(dl.content)
    info = ffprobe(out)
    video = next(s for s in info["streams"] if s["codec_type"] == "video")
    audio = next(s for s in info["streams"] if s["codec_type"] == "audio")
    assert len(info["streams"]) == 2
    assert (video["width"], video["height"]) == (1080, 1920)
    assert video["codec_name"] == "h264" and video["pix_fmt"] == "yuv420p"
    assert video["r_frame_rate"] in ("30/1", "30000/1000")
    assert video["avg_frame_rate"] in ("30/1", "30000/1000")
    assert audio["codec_name"] == "aac" and audio["profile"] == "LC"
    assert int(audio["sample_rate"]) == 48000 and int(audio["channels"]) == 2
    assert int(audio["bit_rate"]) <= 128_000 * 1.03  # AAC VBR overshoot of a few percent
    assert float(info["format"]["duration"]) == pytest.approx(10, abs=0.1)
    assert "mp4" in info["format"]["format_name"]
    atoms = top_level_atoms(dl.content)
    assert atoms.index("moov") < atoms.index("mdat"), atoms  # faststart
    assert job["output"]["probe"]["faststart"] is True


# --- cancellation ----------------------------------------------------------------------------


async def test_cancel_queued_and_running_jobs(env: Env, media: Media, fetched: list[str]) -> None:
    lib = await bootstrap(env, media)
    aq = _bearer(lib.aquakart)
    cfg = env.app.state.settings
    async with anon(env.app) as c:
        r = await c.post(f"{API}/render", json=render_body("aq-cancel-q01"), headers=aq)
        queued = r.json()["job"]["id"]
        r = await c.delete(f"{API}/jobs/{queued}", headers=aq)
        assert r.status_code == 200 and r.json()["status"] == "cancelled"
        assert await run_jobs(env) == 0  # a cancelled job is never claimed

        # A long render (1080x1920, 120 s, preset medium) cancelled while FFmpeg runs.
        long = render_body(
            "aq-cancel-r01",
            lib.tracks["sine"],
            output={"duration_seconds": 120, "preset": "medium"},
        )
        r = await c.post(f"{API}/render", json=long, headers=aq)
        assert r.status_code == 202, r.text
        running = r.json()["job"]["id"]
        worker = MusicWorker(cfg, env.maker)
        task = asyncio.create_task(worker.run_once())
        work = storage.render_job_dir(cfg, uuid.UUID(running))
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            (status,) = (
                await env.sql("SELECT status FROM music.render_jobs WHERE id = :i", i=running)
            )[0]
            if status == "running" and work.is_dir() and any(work.glob("input-*")):
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(1.0)  # FFmpeg is encoding now
        assert not task.done()
        r = await c.delete(f"{API}/jobs/{running}", headers=aq)
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "running" and r.json()["cancel_requested"] is True
        started = time.monotonic()
        assert await asyncio.wait_for(task, 30) is True
        assert time.monotonic() - started < 10
        job = (await c.get(f"{API}/jobs/{running}", headers=aq)).json()
        assert job["status"] == "cancelled" and job["error_code"] == "cancelled"
        assert job["output"] is None
        assert not work.exists()
        # A cancelled render records no usage.
        assert await env.sql("SELECT * FROM music.track_usage") == []


# --- concurrency -----------------------------------------------------------------------------


async def test_concurrent_submissions_and_reads(env: Env, media: Media) -> None:
    lib = await bootstrap(env, media)
    aq = _bearer(lib.aquakart)
    body = render_body("aq-concurrent-1", lib.tracks["sine"])
    async with anon(env.app) as c:
        posts = await asyncio.gather(
            *(
                c.post(
                    f"{API}/render", json=body, headers={**aq, "Idempotency-Key": "aq-concurrent-1"}
                )
                for _ in range(10)
            )
        )
        assert all(r.status_code in (200, 202) for r in posts), [r.text for r in posts]
        assert sorted(r.status_code for r in posts) == [200] * 9 + [202]
        assert len({r.json()["job"]["id"] for r in posts}) == 1
        (n,) = (
            await env.sql(
                "SELECT count(*) FROM music.render_jobs WHERE idempotency_key = 'aq-concurrent-1'"
            )
        )[0]
        assert n == 1
        reads = await asyncio.gather(
            *(c.get(f"{API}/tracks?page_size=10", headers=aq) for _ in range(10))
        )
        assert [r.status_code for r in reads] == [200] * 10
        assert all(r.json()["total"] == 4 for r in reads)
    events = [r[0] for r in await env.sql("SELECT event_type FROM audit.audit_events")]
    assert events.count("music_render_submitted") == 1


# --- hostile and invalid inputs --------------------------------------------------------------


async def test_malicious_and_invalid_inputs(env: Env, media: Media, tmp_path: Path) -> None:
    lib = await bootstrap(env, media)
    aq, ops = _bearer(lib.aquakart), _bearer(lib.ops)
    _, other_key = await make_client(env, "other-app", ["music:render"])
    async with anon(env.app) as c:
        # Inbox import: plain names only.
        storage.inbox_dir(env.app.state.settings).joinpath("ok.mp3").write_bytes(
            media.sine.read_bytes()
        )
        for name in ("../../etc/passwd", "/etc/passwd", "..", "sub/ok.mp3", "../inbox/ok.mp3"):
            r = await c.post(
                f"{API}/tracks/import",
                json={"inbox_file": name, "metadata": licensed("Inbox")},
                headers=ops,
            )
            assert r.status_code in (404, 422), (name, r.text)
            if r.status_code == 404:
                assert r.json()["detail"]["code"] == "inbox_file_not_found"
        # Not audio, whatever the name or content type says.
        not_audio = {
            "fake.mp3": media.png.read_bytes(),
            "page.mp3": b"<!doctype html><html><body><script>alert(1)</script></body></html>" * 4,
            "notes.wav": b"just some text, definitely not a RIFF/WAVE file\n" * 10,
            "tiny.mp3": b"<svg/>",
        }
        for name, data in not_audio.items():
            r = await c.post(
                f"{API}/tracks/upload",
                headers=ops,
                files={"file": (name, data, "audio/mpeg")},
                data={"metadata": json.dumps(licensed(name))},
            )
            assert r.status_code in (415, 422), (name, r.text)
            assert r.json()["detail"]["code"] == "unsupported_format"
        # A polyglot: an ID3 header in front of garbage is accepted for staging (magic bytes
        # only), then the worker's FFprobe validation rejects it.
        junk = b"ID3\x04\x00\x00\x00\x00\x00\x00" + random.Random(7).randbytes(200_000)
        r = await c.post(
            f"{API}/tracks/upload",
            headers=ops,
            files={"file": ("polyglot.mp3", junk, "audio/mpeg")},
            data={"metadata": json.dumps(licensed("Polyglot"))},
        )
        assert r.status_code == 201, r.text
        poly = r.json()["track"]["id"]
        assert await analyse_pending(env) == ["rejected"]
        t = (await c.get(f"{API}/tracks/{poly}", headers=ops)).json()
        assert t["status"] == "rejected" and t["status_reason"] and t["preview_url"] is None
        # Consumers never get it: not listed, not recommended, not renderable.
        body = render_body("aq-polyglot-01", poly)
        r = await c.post(f"{API}/render", json=body, headers=aq)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "track_not_ready"
        rec = (await c.post(f"{API}/recommend", json=RECOMMEND, headers=aq)).json()
        assert poly not in [i["track"]["id"] for i in rec["items"]]
        assert poly not in {
            x["id"]
            for x in (await c.get(f"{API}/tracks?page_size=100", headers=aq)).json()["items"]
        }
        # Oversized upload (MUSIC_MAX_UPLOAD_BYTES = 2 MiB here).
        big = b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\x00" * MAX_UPLOAD
        r = await c.post(
            f"{API}/tracks/upload",
            headers=ops,
            files={"file": ("big.mp3", big, "audio/mpeg")},
            data={"metadata": json.dumps(licensed("Big"))},
        )
        assert r.status_code == 413 and r.json()["detail"]["code"] == "too_large"
        staging = storage.staging_dir(env.app.state.settings)
        assert list(staging.iterdir()) == []  # refused uploads leave nothing behind
        # Unknown metadata fields.
        r = await c.post(
            f"{API}/tracks/upload",
            headers=ops,
            files={"file": ("x.mp3", media.sine.read_bytes(), "audio/mpeg")},
            data={"metadata": json.dumps({**licensed("X"), "storage_path": "/etc/passwd"})},
        )
        assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_metadata"

        # Render inputs: allowlisted https host names only, checked at submit.
        hostile = {
            "https://evil.example.net/a.png": "host_not_allowed",
            "http://cdn.aquakart.example/a.png": None,  # schema: https only
            "https://127.0.0.1/a.png": "ip_literal_refused",
            "https://[::1]/a.png": None,
            "https://2130706433/a.png": "ip_literal_refused",
            "https://localhost/a.png": "host_not_allowed",
            f"https://user:pw@{CDN}/a.png": None,
            f"https://{CDN}:8443/a.png": "port_refused",
        }
        for i, (url, code) in enumerate(hostile.items()):
            body = render_body(f"aq-hostile-{i:03d}", images=[{"url": url}])
            r = await c.post(f"{API}/render", json=body, headers=aq)
            assert r.status_code == 422, (url, r.text)
            detail = r.json()["detail"]
            if code is not None:
                assert detail["code"] == code, (url, detail)
        # Unknown JSON fields.
        r = await c.post(
            f"{API}/render",
            json={**render_body("aq-extra-0001"), "ffmpeg_args": "-i x"},
            headers=aq,
        )
        assert r.status_code == 422
        r = await c.post(f"{API}/recommend", json={**RECOMMEND, "model": "x"}, headers=aq)
        assert r.status_code == 422
        # Idempotency-Key header that differs from the body.
        r = await c.post(
            f"{API}/render",
            json=render_body("aq-header-0001"),
            headers={**aq, "Idempotency-Key": "something-else-1"},
        )
        assert r.status_code == 422 and r.json()["detail"]["code"] == "idempotency_key_mismatch"
        (n,) = (await env.sql("SELECT count(*) FROM music.render_jobs"))[0]
        assert n == 0  # nothing above queued anything

        # Another client's job is invisible.
        r = await c.post(
            f"{API}/render", json=render_body("other-job-0001"), headers=_bearer(other_key)
        )
        assert r.status_code == 202, r.text
        theirs = r.json()["job"]["id"]
        assert (await c.get(f"{API}/jobs/{theirs}", headers=aq)).status_code == 404
        assert (await c.delete(f"{API}/jobs/{theirs}", headers=aq)).status_code == 404
        assert (await c.get(f"{API}/jobs/{uuid.uuid4()}", headers=aq)).status_code == 404
        # Consumer keys cannot upload, and an upload key cannot render without music:render.
        r = await upload(c, lib.aquakart, media.sine, licensed("Nope"))
        assert r.status_code == 403 and r.json()["detail"]["required"] == "music:upload"
    tracks = await env.sql("SELECT status, count(*) FROM music.tracks GROUP BY status")
    assert dict(tracks) == {"ready": 4, "rejected": 1}
