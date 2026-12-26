"""Phase 5, Workstream E: the HDD artifact store against the test database and a temporary
DATA_ROOT (with its marker, as the real HDD has).

Fail closed (disabled, marker missing, root outside DATA_ROOT, low space: refused, nothing
written anywhere); upload / read / verify / delete through the API with owner isolation;
concurrent uploads never exceed an agent's quota; a short body leaves no file and no live
row; retention and abandoned uploads are swept; orphan files are reported; checksums and
identity are immutable; migration 0058's downgrade keeps data."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.artifacts import store
from app.artifacts.config import StoreConfig, get_artifact_store_settings, store_config
from app.core.config import Settings
from app.models.ai import BlobObject
from app.models.auth import User
from tests import test_finance_db as fin_db
from tests.conftest import TEST_DATABASE_URL

make_env = fin_db.make_env
pytestmark = pytest.mark.db
ROOT = Path(__file__).resolve().parents[1]
A = "/api/v1/artifact-store"
NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)


@pytest.fixture
def cfg(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> Iterator[StoreConfig]:
    """The store switched on for the conftest settings' data disk, through the same
    ARTIFACT_STORE_* environment variables production reads (the API gets them too)."""
    root = settings.DATA_ROOT / "ai-storage" / "artifacts"
    root.mkdir(parents=True)
    for k, v in {
        "ARTIFACT_STORE_ENABLED": "true",
        "ARTIFACT_STORE_QUOTA_MB_PER_AGENT": "1",
        "ARTIFACT_STORE_MAX_OBJECT_MB": "1",
        "ARTIFACT_STORE_MIN_FREE_GB": "0",
    }.items():
        monkeypatch.setenv(k, v)
    get_artifact_store_settings.cache_clear()
    try:
        yield store_config(settings)
    finally:
        get_artifact_store_settings.cache_clear()


def test_settings_stay_out_of_the_plugin_closure() -> None:
    """app/core/config.py is in built-in plugin closures; the store's cfg must not be."""
    from app.core.config import Settings as S

    assert not any(k.startswith("ARTIFACT_STORE") for k in S.model_fields)
    assert get_artifact_store_settings.__wrapped__().ARTIFACT_STORE_ENABLED in (True, False)


@pytest.fixture
async def maker(db_clean: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(db_clean, pool_size=10)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def _user(maker: async_sessionmaker[AsyncSession]) -> uuid.UUID:
    async with maker() as db, db.begin():
        u = User(email=f"{uuid.uuid4().hex[:8]}@spasta.online", password_hash="x", role_id=2)
        db.add(u)
        await db.flush()
        return u.id


async def _chunks(data: bytes, size: int = 100_000) -> AsyncIterator[bytes]:
    for i in range(0, len(data), size):
        await asyncio.sleep(0)
        yield data[i : i + size]


async def _put(maker: Any, cfg: StoreConfig, owner: uuid.UUID, data: bytes, **kw: Any) -> Any:
    args: dict[str, Any] = {
        "agent_id": "research", "owner_user_id": owner, "name": "report.bin",
        "content_type": "application/octet-stream", "size": len(data), "now": NOW,
    }  # fmt: skip
    return await store.put(maker, cfg, chunks=_chunks(data), **{**args, **kw})


def _files(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


# --- fail closed --------------------------------------------------------------------------------


async def test_fail_closed_without_the_hdd(maker: Any, cfg: StoreConfig) -> None:
    owner = await _user(maker)
    data_root = cfg.DATA_ROOT
    for setting, code in (
        ({"ARTIFACT_STORE_ENABLED": False}, "disabled"),
        ({"ARTIFACT_STORE_ROOT": Path("/tmp")}, "outside_data_root"),
        ({"ARTIFACT_STORE_ROOT": data_root / "nowhere"}, "root_missing"),
        ({"ARTIFACT_STORE_MIN_FREE_GB": 10_000_000.0}, "low_space"),
    ):
        s = dataclasses.replace(cfg, **setting)
        with pytest.raises(store.StoreUnavailable) as err:
            await _put(maker, s, owner, b"x" * 10)
        assert err.value.code == code
    (data_root / ".spasta-data-mounted").unlink()  # the HDD is not mounted
    with pytest.raises(store.StoreUnavailable) as err:
        await _put(maker, cfg, owner, b"x" * 10)
    assert err.value.code == "marker_missing"
    assert _files(data_root) == []  # nothing was written anywhere: no fallback
    async with maker() as db:
        assert (await db.execute(select(BlobObject))).first() is None


# --- the API ------------------------------------------------------------------------------------


async def test_upload_read_verify_delete_with_isolation(make_env: Any, cfg: StoreConfig) -> None:
    data = os.urandom(200_000)
    async with make_env() as env:
        up = await env.send(
            "admin", "POST", f"{A}/objects?agent_id=research&name=r.bin", content=data
        )
        assert up.status_code == 201, up.text
        obj = up.json()
        assert obj["state"] == "stored" and obj["size_bytes"] == len(data)
        assert obj["sha256"] == hashlib.sha256(data).hexdigest() and obj["verify_ok"] is True
        oid = obj["id"]
        # Users cannot upload over HTTP, nor see another owner's object.
        r = await env.send("a", "POST", f"{A}/objects?agent_id=research&name=x", content=b"x")
        assert r.status_code == 403
        assert (await env.get("a", f"{A}/objects/{oid}")).status_code == 404
        assert (await env.get("a", f"{A}/objects/{oid}/content")).status_code == 404
        assert (await env.get("a", f"{A}/objects")).json()["total"] == 0

        got = await env.get("admin", f"{A}/objects/{oid}/content")
        assert got.status_code == 200 and got.content == data
        assert got.headers["x-content-sha256"] == obj["sha256"]

        st = (await env.get("admin", f"{A}/status")).json()
        assert st["available"] and st["free_bytes"] is not None
        (u,) = st["usage"]
        assert (u["agent_id"], u["stored_objects"], u["stored_bytes"]) == (
            "research", 1, len(data)
        )  # fmt: skip
        mine = (await env.get("a", f"{A}/status")).json()
        assert mine["usage"] == [] and mine["root"] is None and mine["free_bytes"] is None

        root = cfg.artifact_store_root
        h = uuid.UUID(oid).hex
        path = root / "research" / h[:2] / h
        assert oct(path.stat().st_mode & 0o777) == "0o640"
        path.write_bytes(b"tampered")  # bit rot / tampering on the disk
        v = await env.send("admin", "POST", f"{A}/objects/{oid}/verify")
        assert v.json() == {"id": oid, "verify_ok": False}
        st = (await env.get("admin", f"{A}/status")).json()
        assert st["usage"][0]["verify_failed"] == 1

        gone = await env.send("admin", "DELETE", f"{A}/objects/{oid}")
        assert gone.json()["state"] == "deleted" and gone.json()["delete_reason"] == "user"
        assert not path.exists()
        # Unmounted HDD: reads answer 503, never another location.
        (cfg.DATA_ROOT / ".spasta-data-mounted").unlink()
        st = (await env.get("admin", f"{A}/status")).json()
        assert not st["available"] and st["code"] == "marker_missing"
        r = await env.send("admin", "POST", f"{A}/objects?agent_id=research&name=r", content=b"x")
        assert r.status_code == 503 and r.json()["detail"]["reason"] == "marker_missing"


# --- quotas, failures, retention ----------------------------------------------------------------


async def test_concurrent_uploads_respect_the_quota(maker: Any, cfg: StoreConfig) -> None:
    owner = await _user(maker)
    blob = os.urandom(300_000)  # quota 1 MiB: three fit, a fourth does not

    async def one() -> str:
        try:
            await _put(maker, cfg, owner, blob)
        except store.StoreRefused as exc:
            return exc.code
        return "stored"

    out = await asyncio.gather(*(one() for _ in range(6)))
    assert sorted(out) == ["quota_exceeded"] * 3 + ["stored"] * 3
    async with maker() as db:
        assert await store.used_bytes(db, "research") == 3 * len(blob)
    # Another agent has its own quota.
    assert (await _put(maker, cfg, owner, blob, agent_id="images")).state == "stored"
    with pytest.raises(store.StoreRefused) as err:
        await _put(maker, cfg, owner, os.urandom(2 * store.MB), agent_id="big")
    assert err.value.code == "too_large"
    with pytest.raises(store.StoreRefused) as err:
        await _put(maker, cfg, owner, b"x", agent_id="../etc")
    assert err.value.code == "bad_agent"


async def test_short_body_leaves_nothing(maker: Any, cfg: StoreConfig) -> None:
    owner = await _user(maker)
    with pytest.raises(store.StoreRefused):
        await store.put(
            maker, cfg, agent_id="research", owner_user_id=owner, name="r",
            content_type="x/y", size=1000, chunks=_chunks(b"x" * 10), now=NOW,
        )  # fmt: skip
    root = cfg.artifact_store_root
    assert _files(root) == []
    async with maker() as db:
        (row,) = (await db.scalars(select(BlobObject))).all()
        assert (row.state, row.delete_reason) == ("deleted", "write_failed")
        assert await store.used_bytes(db, "research") == 0


async def test_sweep_and_orphans(maker: Any, cfg: StoreConfig) -> None:
    owner = await _user(maker)
    keep = await _put(maker, cfg, owner, b"keep")
    old = await _put(maker, cfg, owner, b"old", now=NOW - timedelta(days=400))
    abandoned = await store.reserve(
        maker, cfg, agent_id="research", owner_user_id=owner, name="crash",
        content_type="x/y", size=50, now=NOW,
    )  # fmt: skip
    async with maker() as db, db.begin():  # backdate (the guard forbids it to the app)
        await db.execute(text("ALTER TABLE ai.blob_objects DISABLE TRIGGER USER"))
        await db.execute(
            text("UPDATE ai.blob_objects SET created_at = now() - interval '2 days' WHERE id = :i"),
            {"i": abandoned.id},
        )
        await db.execute(text("ALTER TABLE ai.blob_objects ENABLE TRIGGER USER"))

    later = datetime.now(UTC)
    dry = await store.sweep(maker, cfg, now=later, dry_run=True)
    assert (dry.expired, dry.abandoned) == (1, 1)
    async with maker() as db:
        assert await store.used_bytes(db, "research") == 4 + 3 + 50  # nothing changed yet
    res = await store.sweep(maker, cfg, now=later)
    assert (res.expired, res.abandoned, res.dry_run) == (1, 1, False)
    async with maker() as db:
        states = {r.id: (r.state, r.delete_reason) for r in await db.scalars(select(BlobObject))}
    assert states[keep.id] == ("stored", None)
    assert states[old.id] == ("deleted", "retention")
    assert states[abandoned.id] == ("deleted", "abandoned_write")

    root = cfg.artifact_store_root
    stray = root / "research" / "zz" / "stray"
    stray.parent.mkdir(parents=True)
    stray.write_bytes(b"?")
    assert await store.orphans(maker, cfg) == ["research/zz/stray"]
    assert stray.exists()  # reported, never deleted


async def test_identity_and_checksum_are_immutable(maker: Any, cfg: StoreConfig) -> None:
    owner = await _user(maker)
    row = await _put(maker, cfg, owner, b"abc")
    for sql in (
        "UPDATE ai.blob_objects SET sha256 = repeat('0', 64)",
        "UPDATE ai.blob_objects SET agent_id = 'other'",
        "UPDATE ai.blob_objects SET state = 'writing'",
    ):
        async with maker() as db:
            with pytest.raises(DBAPIError, match=r"immutable|cannot go"):
                await db.execute(text(sql))
    await store.delete(maker, cfg, row, reason="user", now=NOW)
    async with maker() as db:
        with pytest.raises(DBAPIError, match="cannot go"):
            await db.execute(text("UPDATE ai.blob_objects SET state = 'stored'"))


# --- migration 0058 -----------------------------------------------------------------------------


def _psql(url: str, sql: str) -> str:
    out = subprocess.run(
        ["psql", "-X", "-At", "-v", "ON_ERROR_STOP=1", url, "-c", sql],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    return out.stdout.strip()


def _alembic(url: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "DATABASE_URL": url, "MIGRATIONS_DATABASE_URL": url}
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=ROOT, capture_output=True, text=True, env=env, timeout=600,
    )  # fmt: skip


@pytest.fixture
def scratch() -> Iterator[str]:
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    server = TEST_DATABASE_URL.replace("+asyncpg", "").rsplit("/", 1)[0]
    name = f"aureon_e_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    _psql(f"{server}/postgres", f'CREATE DATABASE "{name}"')
    try:
        yield TEST_DATABASE_URL.rsplit("/", 1)[0] + f"/{name}"
    finally:
        _psql(f"{server}/postgres", f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def test_downgrade_keeps_data(scratch: str) -> None:
    pg = scratch.replace("+asyncpg", "")
    up = _alembic(scratch, "upgrade", "0058")
    assert up.returncode == 0, up.stderr[-3000:]
    _psql(
        pg,
        "INSERT INTO ai.blob_objects (id, agent_id, name, content_type, reserved_bytes, "
        "expires_at) VALUES (gen_random_uuid(), 'research', 'n', 'x/y', 1, now())",
    )
    refused = _alembic(scratch, "downgrade", "0057")
    assert refused.returncode != 0 and "refusing to drop it" in refused.stderr
    assert _psql(pg, "SELECT version_num FROM public.aureon_alembic_version") == "0058"
    _psql(pg, "ALTER TABLE ai.blob_objects DISABLE TRIGGER USER")
    _psql(pg, "DELETE FROM ai.blob_objects")
    down = _alembic(scratch, "downgrade", "0057")
    assert down.returncode == 0, down.stderr[-3000:]
    assert _psql(pg, "SELECT to_regclass('ai.blob_objects') IS NULL") == "t"
    again = _alembic(scratch, "upgrade", "head")
    assert again.returncode == 0, again.stderr[-3000:]
