"""Music API against the DB (docs/46-music.md): admin-managed clients and keys, API-key auth,
scopes, limits, isolation between clients, uploads, previews, renders, signed downloads, audit."""

from __future__ import annotations

import json
import shutil
import subprocess
import time
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.music import jobs, storage
from tests.conftest import TEST_DATABASE_URL, TEST_REDIS_URL
from tests.test_finance_db import Env, EnvFactory, make_env

pytestmark = pytest.mark.db
__all__ = ["make_env"]  # the fixture, re-exported for this module

ADMIN = "/api/v1/music/admin"
API = "/api/v1/music"
FAILED_AUTH_LIMIT = 5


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
        MUSIC_FETCH_HOSTS=["media.example.com"],
        MUSIC_FAILED_AUTH_PER_MINUTE=FAILED_AUTH_LIMIT,
        MUSIC_MIN_FREE_GB=0.0,
    )


@pytest.fixture(autouse=True)
def _no_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Render inputs are only host-checked at submit; never resolve names in tests."""
    from urllib.parse import urlsplit

    from app.music import fetch

    monkeypatch.setattr(fetch, "check_url", lambda url, hosts: urlsplit(url).hostname or "")


@pytest.fixture
async def env(make_env: EnvFactory) -> AsyncIterator[Env]:
    async with make_env() as e:
        storage.ensure_dirs(e.app.state.settings)
        yield e


@pytest.fixture(scope="module")
def mp3(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    out = tmp_path_factory.mktemp("audio") / "tone.mp3"
    if shutil.which("ffmpeg") is None:  # as the other music tests (TD-08)
        pytest.skip("needs ffmpeg")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
         "sine=frequency=440:duration=8", "-c:a", "libmp3lame", "-b:a", "96k", str(out)],
        check=True,
    )  # fmt: skip
    return out.read_bytes()


def _bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def anon(env: Env) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=env.app), base_url="https://test")


async def make_client(
    env: Env, slug: str, scopes: list[str], *, key_scopes: list[str] | None = None, **extra: Any
) -> tuple[str, str]:
    """(client id, plaintext key), created through the admin routes."""
    r = await env.send(
        "admin", "POST", f"{ADMIN}/clients", json={"slug": slug, "name": slug, "scopes": scopes,
                                                     **extra}
    )  # fmt: skip
    assert r.status_code == 201, r.text
    cid = r.json()["id"]
    body: dict[str, Any] = {"name": "default"}
    if key_scopes is not None:
        body["scopes"] = key_scopes
    r = await env.send("admin", "POST", f"{ADMIN}/clients/{cid}/keys", json=body)
    assert r.status_code == 201, r.text
    return cid, r.json()["api_key"]


ALL = ["music:read", "music:preview", "music:recommend", "music:render", "music:upload",
       "music:write", "music:delete"]  # fmt: skip


def _meta(**over: Any) -> str:
    meta = {"title": "Tone", "artist": "Test", "provider": "manual", "rights_confirmed": True}
    return json.dumps({**meta, **over})


def _render(key: str = "job-0001-abcdef") -> dict[str, Any]:
    return {
        "idempotency_key": key,
        "mode": "image",
        "images": [{"url": "https://media.example.com/a.jpg"}],
        "output": {"duration_seconds": 5, "width": 320, "height": 240},
    }


# --- admin key management ------------------------------------------------------------------


async def test_admin_creates_a_key_once_and_lists_only_prefixes(env: Env) -> None:
    r = await env.send(
        "admin", "POST", f"{ADMIN}/clients",
        json={"slug": "aquakart", "name": "Aquakart", "scopes": ["music:read", "music:render"]},
    )  # fmt: skip
    assert r.status_code == 201, r.text
    cid = r.json()["id"]
    r = await env.send(
        "admin",
        "POST",
        f"{ADMIN}/clients/{cid}/keys",
        json={"name": "p", "scopes": ["music:upload"]},
    )
    assert r.status_code == 422 and r.json()["detail"]["code"] == "scope_not_allowed"
    r = await env.send("admin", "POST", f"{ADMIN}/clients/{cid}/keys", json={"name": "prod"})
    assert r.status_code == 201, r.text
    assert r.headers["cache-control"] == "no-store"
    created = r.json()
    key = created["api_key"]
    assert key.startswith(created["key"]["prefix"] + "_")
    assert created["key"]["scopes"] == ["music:read", "music:render"]
    listed = await env.get("admin", f"{ADMIN}/clients/{cid}/keys")
    assert listed.status_code == 200
    text = listed.text
    assert key not in text and "key_hash" not in text
    assert listed.json()["items"][0]["prefix"] == created["key"]["prefix"]
    # Not for ordinary users, and duplicate slugs are refused.
    assert (await env.get("a", f"{ADMIN}/clients")).status_code == 403
    dup = {"slug": "aquakart", "name": "x", "scopes": ["music:read"]}
    r = await env.send("admin", "POST", f"{ADMIN}/clients", json=dup)
    assert r.status_code == 409
    # A key never appears in the audit log, only its prefix.
    rows = await env.sql(
        "SELECT event_type, details::text FROM audit.audit_events WHERE event_type LIKE 'music_%'"
    )
    assert {r[0] for r in rows} >= {"music_client_created", "music_key_created"}
    assert all(key not in r[1] for r in rows)


async def test_admin_regenerates_a_key_and_lists_only_active_ones(env: Env) -> None:
    cid, old_key = await make_client(env, "aquakart", ["music:read", "music:render"])
    keys = (await env.get("admin", f"{ADMIN}/clients/{cid}/keys")).json()["items"]
    old = keys[0]
    assert old["active"] is True
    url = f"{ADMIN}/clients/{cid}/keys/{old['id']}/regenerate"
    # Admins only.
    assert (await env.send("a", "POST", url)).status_code == 403
    r = await env.send("admin", "POST", url)
    assert r.status_code == 201, r.text
    assert r.headers["cache-control"] == "no-store"
    created = r.json()
    new_key, new = created["api_key"], created["key"]
    assert new_key != old_key and new_key.startswith(new["prefix"] + "_")
    assert new["name"] == old["name"] and new["scopes"] == old["scopes"]
    assert new["id"] != old["id"] and new["active"] is True
    # Same 365-day lifetime as the key it replaces.
    lifetime = datetime.fromisoformat(new["expires_at"]) - datetime.fromisoformat(new["created_at"])
    assert abs(lifetime - timedelta(days=365)) < timedelta(minutes=1)
    # The old key stops working at once; the new one works.
    async with anon(env) as c:
        assert (await c.get(f"{API}/categories", headers=_bearer(old_key))).status_code == 401
        assert (await c.get(f"{API}/categories", headers=_bearer(new_key))).status_code == 200
    # A revoked key cannot be regenerated again.
    r = await env.send("admin", "POST", url)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "key_revoked"
    # ?active=true hides revoked keys; the full list shows both.
    every = (await env.get("admin", f"{ADMIN}/clients/{cid}/keys")).json()["items"]
    assert {k["id"]: k["active"] for k in every} == {old["id"]: False, new["id"]: True}
    live = (await env.get("admin", f"{ADMIN}/clients/{cid}/keys?active=true")).json()["items"]
    assert [k["id"] for k in live] == [new["id"]]
    # An explicit lifetime wins; a key of another client is 404.
    r = await env.send(
        "admin",
        "POST",
        f"{ADMIN}/clients/{cid}/keys/{new['id']}/regenerate",
        json={"expires_in_days": 30},
    )
    assert r.status_code == 201, r.text
    third = r.json()["key"]
    lifetime = datetime.fromisoformat(third["expires_at"]) - datetime.fromisoformat(
        third["created_at"]
    )
    assert abs(lifetime - timedelta(days=30)) < timedelta(minutes=1)
    other, _ = await make_client(env, "other", ["music:read"])
    r = await env.send("admin", "POST", f"{ADMIN}/clients/{other}/keys/{third['id']}/regenerate")
    assert r.status_code == 404
    # Audited with prefixes only, never a key.
    rows = await env.sql(
        "SELECT details::text FROM audit.audit_events WHERE event_type = 'music_key_regenerated'"
    )
    assert len(rows) == 2
    for (details,) in rows:
        assert old_key not in details and new_key not in details
        assert "replaced_key_prefix" in details


# --- authentication ------------------------------------------------------------------------


async def test_missing_bad_revoked_and_expired_keys_are_401(env: Env) -> None:
    cid, key = await make_client(env, "aquakart", ["music:read"])
    async with anon(env) as c:
        assert (await c.get(f"{API}/categories")).status_code == 401
        r = await c.get(
            f"{API}/categories", headers=_bearer(key[:-1] + ("A" if key[-1] != "A" else "B"))
        )
        assert r.status_code == 401 and r.json()["detail"]["code"] == "unauthorized"
        assert (await c.get(f"{API}/categories", headers=_bearer(key))).status_code == 200
        # expired
        await env.sql("UPDATE music.api_keys SET expires_at = now() - interval '1 minute'")
        assert (await c.get(f"{API}/categories", headers=_bearer(key))).status_code == 401
        await env.sql("UPDATE music.api_keys SET expires_at = NULL")
        # inactive client
        r = await env.send("admin", "PATCH", f"{ADMIN}/clients/{cid}", json={"active": False})
        assert r.status_code == 200 and r.json()["active"] is False
        assert (await c.get(f"{API}/categories", headers=_bearer(key))).status_code == 401
        await env.send("admin", "PATCH", f"{ADMIN}/clients/{cid}", json={"active": True})
        assert (await c.get(f"{API}/categories", headers=_bearer(key))).status_code == 200
        # revoked
        key_id = (await env.get("admin", f"{ADMIN}/clients/{cid}/keys")).json()["items"][0]["id"]
        r = await env.send("admin", "DELETE", f"{ADMIN}/clients/{cid}/keys/{key_id}")
        assert r.status_code == 200 and r.json()["revoked_at"] is not None
        r = await c.get(f"{API}/categories", headers=_bearer(key))
        assert (
            r.status_code == 401 and r.json()["detail"]["message"] == "invalid or expired API key"
        )
    (used,) = await env.sql("SELECT last_used_at FROM music.api_keys")
    assert used[0] is not None
    rows = await env.sql(
        "SELECT event_type FROM audit.audit_events WHERE event_type = 'music_key_revoked'"
    )
    assert len(rows) == 1


async def test_missing_scope_is_403(env: Env) -> None:
    _, key = await make_client(env, "reader", ["music:read"])
    async with anon(env) as c:
        r = await c.post(f"{API}/render", json=_render(), headers=_bearer(key))
    assert r.status_code == 403
    assert r.json()["detail"]["code"] == "insufficient_scope"
    assert r.json()["detail"]["required"] == "music:render"


async def test_failed_auth_limiter_blocks_even_a_good_key(env: Env) -> None:
    _, key = await make_client(env, "aquakart", ["music:read"])
    async with anon(env) as c:
        for _ in range(FAILED_AUTH_LIMIT):
            r = await c.get(f"{API}/categories", headers=_bearer("amk_nope"))
            assert r.status_code == 401
        r = await c.get(f"{API}/categories", headers=_bearer(key))
    assert r.status_code == 429
    assert r.json()["detail"]["code"] == "too_many_failed_attempts"
    assert int(r.headers["retry-after"]) >= 1


async def test_per_client_rate_limit(env: Env) -> None:
    _, key = await make_client(env, "slow", ["music:read"], rate_limit_per_minute=3)
    _, other = await make_client(env, "fast", ["music:read"])
    async with anon(env) as c:
        codes = [
            (await c.get(f"{API}/categories", headers=_bearer(key))).status_code for _ in range(4)
        ]
        if codes[3] != 429:  # the 4 calls straddled a minute boundary; try once more
            codes = [
                (await c.get(f"{API}/categories", headers=_bearer(key))).status_code
                for _ in range(4)
            ]
        assert codes[-1] == 429, codes
        r = await c.get(f"{API}/categories", headers=_bearer(key))
        assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1
        # Another client is unaffected.
        assert (await c.get(f"{API}/categories", headers=_bearer(other))).status_code == 200


async def test_music_disabled_is_503(env: Env) -> None:
    _, key = await make_client(env, "aquakart", ["music:read"])
    env.app.state.settings = env.app.state.settings.model_copy(update={"MUSIC_ENABLED": False})
    async with anon(env) as c:
        r = await c.get(f"{API}/categories", headers=_bearer(key))
    assert r.status_code == 503 and r.json()["detail"]["code"] == "music_disabled"


# --- reads ---------------------------------------------------------------------------------


async def test_health_categories_and_stats_shapes(env: Env) -> None:
    _, key = await make_client(env, "aquakart", ["music:read"])
    async with anon(env) as c:
        h = await c.get(f"{API}/health", headers=_bearer(key))
        assert h.status_code == 200, h.text
        body = h.json()
        assert body["enabled"] is True and body["database"] is True
        assert body["worker"]["status"] == "unknown"
        assert body["queue"] == {"queued": 0, "running": 0}
        assert body["status"] in ("ok", "degraded") and "ok" in body["storage"]
        cats = (await c.get(f"{API}/categories", headers=_bearer(key))).json()["items"]
        assert {x["id"] for x in cats} >= {"luxury", "nature-water"}
        assert all(x["track_count"] == 0 for x in cats)
        s = await c.get(f"{API}/stats", headers=_bearer(key))
        assert s.status_code == 200, s.text
        stats = s.json()
        assert stats["scope"] == "client" and stats["storage"] is None
        assert {"tracks", "renders", "usage"} <= set(stats)
        page = (await c.get(f"{API}/tracks?page_size=100", headers=_bearer(key))).json()
        assert page == {"items": [], "total": 0, "page": 1, "page_size": 100}
        assert (await c.get(f"{API}/tracks?page_size=101", headers=_bearer(key))).status_code == 422


# --- uploads, previews, isolation ----------------------------------------------------------


async def test_upload_duplicate_preview_and_isolation(env: Env, mp3: bytes) -> None:
    _, key_a = await make_client(env, "client-a", ALL)
    _, key_b = await make_client(env, "client-b", ALL)
    async with anon(env) as c:
        r = await c.post(
            f"{API}/tracks/upload",
            headers=_bearer(key_a),
            files={"file": ("tone.mp3", mp3, "audio/mpeg")},
            data={"metadata": _meta()},
        )
        assert r.status_code == 201, r.text
        out = r.json()
        assert out["created"] is True and out["track"]["visibility"] == "private"
        assert out["track"]["owned_by_you"] is True
        assert "storage_path" not in r.text and "music/library" not in r.text
        tid = out["track"]["id"]
        # The same audio again: nothing new stored.
        r = await c.post(
            f"{API}/tracks/upload",
            headers=_bearer(key_a),
            files={"file": ("again.mp3", mp3, "audio/mpeg")},
            data={"metadata": _meta(title="Again")},
        )
        assert r.status_code == 200, r.text
        assert r.json()["created"] is False and r.json()["duplicate_of"] == tid
        # Bad metadata JSON is a 422.
        r = await c.post(
            f"{API}/tracks/upload",
            headers=_bearer(key_a),
            files={"file": ("x.mp3", mp3, "audio/mpeg")},
            data={"metadata": "{not json"},
        )
        assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_metadata"

        got = await c.get(f"{API}/tracks/{tid}", headers=_bearer(key_a))
        assert got.status_code == 200 and got.json()["waveform"] is not None
        # Client B cannot see A's private track, its preview, or edit/delete it.
        assert (await c.get(f"{API}/tracks/{tid}", headers=_bearer(key_b))).status_code == 404
        assert (
            await c.get(f"{API}/tracks/{tid}/preview", headers=_bearer(key_b))
        ).status_code == 404
        r = await c.patch(f"{API}/tracks/{tid}", json={"title": "Mine"}, headers=_bearer(key_b))
        assert r.status_code == 404
        assert (await c.delete(f"{API}/tracks/{tid}", headers=_bearer(key_b))).status_code == 404

        # Preview: 404 until the worker made one; then 200/206 with Range.
        r = await c.get(f"{API}/tracks/{tid}/preview", headers=_bearer(key_a))
        assert r.status_code == 404 and r.json()["detail"]["code"] == "preview_not_ready"
        rel = storage.preview_relpath(uuid.UUID(tid))
        (env.app.state.settings.DATA_ROOT / rel).write_bytes(mp3)
        await env.sql("UPDATE music.tracks SET preview_path = :p WHERE id = :i", p=rel, i=tid)
        r = await c.get(
            f"{API}/tracks/{tid}/preview", headers={**_bearer(key_a), "Range": "bytes=0-9"}
        )
        assert r.status_code == 206, r.text
        assert r.headers["content-type"] == "audio/mpeg" and len(r.content) == 10
        assert r.headers["content-range"] == f"bytes 0-9/{len(mp3)}"
        # A preview path outside the previews dir is never served.
        await env.sql("UPDATE music.tracks SET preview_path = storage_path WHERE id = :i", i=tid)
        r = await c.get(f"{API}/tracks/{tid}/preview", headers=_bearer(key_a))
        assert r.status_code == 404

        # Owner edits and archives; purge needs an admin.
        r = await c.patch(f"{API}/tracks/{tid}", json={"title": "Renamed"}, headers=_bearer(key_a))
        assert r.status_code == 200 and r.json()["title"] == "Renamed"
        r = await c.delete(f"{API}/tracks/{tid}?purge=true", headers=_bearer(key_a))
        assert r.status_code == 403 and r.json()["detail"]["code"] == "purge_requires_admin"
        r = await c.post(f"{API}/tracks/{tid}/usage", json={}, headers=_bearer(key_a))
        assert r.status_code == 204
        assert (await c.delete(f"{API}/tracks/{tid}", headers=_bearer(key_a))).status_code == 204
        # Inbox import is admin-only.
        r = await c.post(
            f"{API}/tracks/import",
            json={"inbox_file": "x.mp3", "metadata": json.loads(_meta())},
            headers=_bearer(key_a),
        )
        assert r.status_code == 403 and r.json()["detail"]["code"] == "inbox_requires_admin"
    events = {r[0] for r in await env.sql("SELECT event_type FROM audit.audit_events")}
    assert {"music_track_uploaded", "music_track_updated", "music_track_archived"} <= events
    (n,) = await env.sql(
        "SELECT count(*) FROM audit.audit_events WHERE event_type = 'music_track_uploaded'"
    )
    assert n[0] == 1  # the duplicate stored nothing and is not audited as an upload


# --- renders and signed downloads ----------------------------------------------------------


async def test_render_submit_replay_read_cancel_and_isolation(env: Env) -> None:
    _, key_a = await make_client(env, "client-a", ["music:render"])
    _, key_b = await make_client(env, "client-b", ["music:render"])
    async with anon(env) as c:
        r = await c.post(f"{API}/render", json=_render(), headers=_bearer(key_a))
        assert r.status_code == 202, r.text
        job = r.json()["job"]
        assert r.json()["created"] is True and job["status"] == "queued"
        assert "lease_owner" not in r.text and "output_path" not in r.text
        again = await c.post(
            f"{API}/render",
            json=_render(),
            headers={**_bearer(key_a), "Idempotency-Key": "job-0001-abcdef"},
        )
        assert again.status_code == 200 and again.json()["job"]["id"] == job["id"]
        assert again.json()["created"] is False
        r = await c.post(
            f"{API}/render",
            json=_render(),
            headers={**_bearer(key_a), "Idempotency-Key": "job-9999-other"},
        )
        assert r.status_code == 422 and r.json()["detail"]["code"] == "idempotency_key_mismatch"
        r = await c.post(
            f"{API}/render", json={**_render(), "external_ref": "x"}, headers=_bearer(key_a)
        )
        assert r.status_code == 409 and r.json()["detail"]["code"] == "idempotency_conflict"

        r = await c.get(f"{API}/jobs/{job['id']}", headers=_bearer(key_a))
        assert r.status_code == 200 and r.json()["id"] == job["id"]
        assert (await c.get(f"{API}/jobs/{job['id']}", headers=_bearer(key_b))).status_code == 404
        assert (
            await c.delete(f"{API}/jobs/{job['id']}", headers=_bearer(key_b))
        ).status_code == 404

        r = await c.delete(f"{API}/jobs/{job['id']}", headers=_bearer(key_a))
        assert r.status_code == 200 and r.json()["status"] == "cancelled"

        # Signed download: bad or expired signatures are 403; a valid one for a job with no
        # output is 404. No API key is needed or used.
        url = f"{API}/renders/{job['id']}/file"
        exp = int(time.time()) + 600
        r = await c.get(url, params={"exp": exp, "sig": "A" * 43})
        assert r.status_code == 403 and r.json()["detail"]["code"] == "invalid_signature"
        settings = env.app.state.settings
        past = int(time.time()) - 5
        r = await c.get(
            url, params={"exp": past, "sig": jobs.sign(settings, uuid.UUID(job["id"]), past)}
        )
        assert r.status_code == 403
        r = await c.get(
            url, params={"exp": exp, "sig": jobs.sign(settings, uuid.UUID(job["id"]), exp)}
        )
        assert r.status_code == 404
    events = [r[0] for r in await env.sql("SELECT event_type FROM audit.audit_events")]
    assert events.count("music_render_submitted") == 1
    assert events.count("music_render_cancelled") == 1


async def test_signed_download_serves_a_succeeded_render(env: Env) -> None:
    _, key = await make_client(env, "client-a", ["music:render"])
    async with anon(env) as c:
        r = await c.post(f"{API}/render", json=_render("job-0002-abcdef"), headers=_bearer(key))
        jid = r.json()["job"]["id"]
        settings = env.app.state.settings
        rel = storage.render_output_relpath(uuid.UUID(jid))
        out = settings.DATA_ROOT / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"\x00" * 2048)
        await env.sql(
            "UPDATE music.render_jobs SET status='succeeded', output_path=:p, output_size=2048, "
            "finished_at=now(), expires_at=now() + interval '1 hour' WHERE id=:i",
            p=rel,
            i=jid,
        )
        got = (await c.get(f"{API}/jobs/{jid}", headers=_bearer(key))).json()
        link = got["output"]["url"]
        assert link and "/renders/" in link and "sig=" in link
        r = await c.get(link.removeprefix(settings.MUSIC_PUBLIC_BASE_URL.rstrip("/")))
        assert r.status_code == 200, r.text
        assert r.headers["content-type"] == "video/mp4"
        assert r.headers["content-disposition"] == f'attachment; filename="render-{jid}.mp4"'
        assert "no-store" in r.headers["cache-control"]
        assert len(r.content) == 2048
