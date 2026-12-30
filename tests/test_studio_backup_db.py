"""The media backup on PostgreSQL and real files (app/studio/backup.py). The two folders of these
tests are on one disk, so the check for another disk is replaced, except where it is tested."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from app.core.config import Settings
from app.studio import alerts, backup
from app.studio.errors import StudioError
from app.studio.files import StudioFiles
from app.studio.settings import StudioSettings, set_studio_settings
from app.workers import studio as ws
from tests.studio_helpers import API, BRAND, drain, grant, studio_root
from tests.test_finance_db import Env, EnvFactory, make_env  # noqa: F401
from tests.test_studio_publishing_db import _studio  # noqa: F401
from tests.test_studio_retention_db import STUDIO as RETENTION
from tests.test_studio_retention_db import URL, VIDEO, ask, night, published

pytestmark = pytest.mark.db
B = f"{API}/{BRAND}/backup"


@pytest.fixture
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "other-disk"
    folder.mkdir()
    (folder / backup.MARKER).touch()
    monkeypatch.setattr(backup, "same_disk", lambda a, b: False)
    return folder


def switched_on(folder: Path, **kw: Any) -> StudioSettings:
    return RETENTION.model_copy(
        update={"STUDIO_BACKUP_DIR": str(folder), "STUDIO_BACKUP_MIN_FREE_GB": 0,
                "STUDIO_BACKUP_MB_PER_S": 1000, "STUDIO_DELETE_NEEDS_BACKUP": True, **kw}
    )  # fmt: skip


def use(w: ws.StudioWorker, studio: StudioSettings) -> None:
    w.studio = studio
    set_studio_settings(studio)


async def run(env: Env, w: ws.StudioWorker, action: str, key: str, **kw: Any) -> Any:
    body = {"action": action, "idempotency_key": f"backup-{key}", **kw}
    r = await env.send("a", "POST", B, json=body)
    assert r.status_code == 202, r.text
    await drain(w)
    return (await env.get("a", f"{API}/{BRAND}/jobs/{r.json()['id']}")).json()


def objects(folder: Path) -> list[Path]:
    found = sorted((folder / "objects").glob("*/*"))
    assert all(len(p.name) == 64 for p in found)  # no unfinished copy
    return found


async def test_copies_are_checked_and_bring_lost_files_back(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    vault: Path,
) -> None:
    async with make_env() as env:
        w, _ = await published(env, settings)
        r = await env.send("a", "POST", B, json={"action": "copy", "idempotency_key": "backup-0"})
        assert (r.status_code, r.json()["detail"]["code"]) == (409, "backup_not_configured")
        assert (await env.get("a", B)).json()["configured"] is False
        use(w, switched_on(vault))
        job = await run(env, w, "copy", "1")
        assert job["status"] == "succeeded", job
        assert (job["result"]["copied"], job["result"]["left"]) == (3, 0)
        assert len(objects(vault)) == 3
        index = json.loads((vault / "index" / f"{BRAND}.json").read_text())
        assert VIDEO in {f["path"] for f in index["files"]}
        assert (await run(env, w, "copy", "2"))["result"]["copied"] == 0
        now = (await env.get("a", B)).json()
        assert (now["files"], now["copied_files"], now["last_restore_test_at"]) == (3, 3, None)
        assert now["bytes"] == now["copied_bytes"] > 0
        job = await run(env, w, "test", "3")
        assert (job["status"], job["result"]["restored"]) == ("succeeded", 3)
        root = studio_root(settings)
        assert not list((root / "temp").glob("work-*"))
        assert (await env.get("a", B)).json()["last_restore_test_at"]

        # One file is lost, one is damaged, one is untouched.
        original = (root / VIDEO).read_bytes()
        folder = (root / VIDEO).parent
        (root / VIDEO).unlink()
        (folder / "cover.jpg").write_bytes(b"damaged")
        content = f"{API}/{BRAND}/projects/reel-1/assets/video/content"
        assert (await env.get("a", content)).status_code == 404
        job = await run(env, w, "restore", "4")
        got = job["result"]
        assert (job["status"], got["restored_count"], got["moved_to_damaged"]) == (
            "succeeded", 2, 1,
        )  # fmt: skip
        assert (root / VIDEO).read_bytes() == original
        assert (await env.get("a", content)).status_code == 200
        (aside,) = [p for p in (root / "damaged").rglob("*") if p.is_file()]
        assert aside.read_bytes() == b"damaged"
        assert (await run(env, w, "restore", "5"))["result"]["restored_count"] == 0
        # Not for people without the permission, and not for another brand.
        body = {"action": "restore", "idempotency_key": "backup-6"}
        await grant(env, "b", BRAND, ["view", "edit"])
        assert (await env.send("b", "POST", B, json=body)).status_code == 403
        assert (await env.get("b", B.replace(BRAND, "svskhd"))).status_code == 404


async def test_a_damaged_copy_is_found_and_never_used(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    vault: Path,
) -> None:
    async with make_env() as env:
        w, _ = await published(env, settings)
        use(w, switched_on(vault))
        await run(env, w, "copy", "1")
        bad = max(objects(vault), key=lambda p: p.stat().st_size)
        good = bad.read_bytes()
        bad.write_bytes(good[:-1] + b"\x00")
        job = await run(env, w, "test", "2")
        assert (job["status"], job["error_code"]) == ("failed", "restore_test_failed")
        assert (await env.get("a", B)).json()["damaged_copies"] == 1
        assert [k for k, *_ in await alerts.collect(env.maker)] == ["studio_backup"]
        assert (await run(env, w, "copy", "3"))["result"]["copied"] == 1
        assert bad.read_bytes() == good
        # The monthly reading finds it too.
        bad.write_bytes(b"rotten")
        await env.sql("UPDATE studio.media_copies SET checked_at = now() - interval '31 days'")
        job = await run(env, w, "copy", "4")
        assert (job["error_code"], job["result"]["damaged"]) == ("backup_incomplete", 1)
        # A lost file whose copy is damaged stays lost, and says so.
        (studio_root(settings) / VIDEO).unlink()
        job = await run(env, w, "restore", "5")
        assert job["error_code"] == "restore_incomplete"
        assert job["result"]["lost"] == ["reel-1/video: copy_damaged"]


async def test_nothing_is_deleted_without_a_tested_copy(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    vault: Path,
) -> None:
    async with make_env() as env:
        w, _ = await published(env, settings)
        root = studio_root(settings)
        no_disk = RETENTION.model_copy(update={"STUDIO_DELETE_NEEDS_BACKUP": True})
        use(w, no_disk)
        assert (await ask(env, w, "archive", "archive-1"))["status"] == "succeeded"
        await env.sql("UPDATE studio.assets SET quarantined_at = quarantined_at - interval "
                      "'15 days' WHERE quarantined_at IS NOT NULL")  # fmt: skip
        archived = root / "archive" / VIDEO

        async def blocked(studio: StudioSettings) -> str | None:
            use(w, studio)
            await env.sql("DELETE FROM studio.jobs WHERE kind = 'retention'")
            got = await backup_night(env, w, studio)
            state = (await env.get("a", URL)).json()
            assert got == (0 if state["delete_blocked"] else 1)
            assert archived.exists() is bool(state["delete_blocked"])
            reason: str | None = state["delete_blocked"]
            return reason

        assert await blocked(no_disk) == "no_backup"
        on = switched_on(vault)
        assert await blocked(on) == "no_copy"
        assert (await run(env, w, "copy", "1"))["result"]["copied"] == 3
        assert await blocked(on) == "no_restore_test"
        assert (await run(env, w, "test", "2"))["status"] == "succeeded"
        assert await blocked(on) is None  # deleted now
        # A restore of everything leaves it deleted; asking for the project brings it back.
        assert (await run(env, w, "restore", "3"))["result"]["restored_count"] == 0
        job = await run(env, w, "restore", "4", project_id="reel-1")
        assert job["result"]["restored"] == ["reel-1/video"], job
        assert (root / VIDEO).exists()
        state = (await env.get("a", URL)).json()
        assert (state["deleted_files"], state["keep"]) == (0, True)


async def backup_night(env: Env, w: ws.StudioWorker, studio: StudioSettings) -> int:
    from app.studio import retention

    got = await retention.plan_night(env.maker, studio)
    await drain(w)
    return got["purge"]


async def test_the_night_plans_copies_and_monthly_tests_within_limits(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    vault: Path,
) -> None:
    async with make_env() as env:
        w, _ = await published(env, settings)
        assert await backup.plan_night(env.maker, RETENTION) == {"copy": 0, "test": 0}
        small = switched_on(vault, STUDIO_BACKUP_GB_PER_RUN=1e-9)
        use(w, small)
        assert await backup.plan_night(env.maker, small) == {"copy": 3, "test": 0}
        assert await backup.plan_night(env.maker, small) == {"copy": 0, "test": 0}  # once a day
        await drain(w)
        assert len(objects(vault)) == 1  # one file at least, however small the limit
        await env.sql("DELETE FROM studio.jobs WHERE kind = 'backup'")
        assert await backup.plan_night(env.maker, small) == {"copy": 3, "test": 1}
        await drain(w)
        full = switched_on(vault, STUDIO_BACKUP_MIN_FREE_GB=10_000)
        use(w, full)
        job = await run(env, w, "copy", "full")
        assert (job["status"], job["error_code"]) == ("failed", "backup_full")
        assert len(objects(vault)) == 2
        assert (await night(env, w))["purge"] == 0


def test_only_another_disk_with_its_marker_is_used(settings: Settings, tmp_path: Path) -> None:
    studio_root(settings)
    folder = tmp_path / "b"
    folder.mkdir()

    def code(path: Path | str) -> str:
        studio = RETENTION.model_copy(update={"STUDIO_BACKUP_DIR": str(path)})
        with pytest.raises(StudioError) as e:
            backup.Vault(StudioFiles(settings, studio), studio).require()
        return e.value.code

    assert code(tmp_path / "missing") == "backup_unavailable"
    assert code(folder) == "backup_unavailable"  # e.g. the disk is not mounted
    (folder / backup.MARKER).touch()
    assert code(folder) == "backup_same_disk"  # the real check: both are on one disk here
    assert code("") == "backup_not_configured"
    with pytest.raises(ValueError):
        StudioSettings(STUDIO_BACKUP_DIR="relative/path")


def test_a_copy_keeps_to_its_speed() -> None:
    pace, began = backup.Pace(1000, lambda: False), time.monotonic()
    pace(100)
    pace(100)
    assert 0.19 <= time.monotonic() - began < 2
    with pytest.raises(backup.Cancelled):
        backup.Pace(1000, lambda: True)(1)
