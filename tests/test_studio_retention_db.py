"""Studio retention on PostgreSQL and real files: archive, restore, delete, crash, recheck."""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Any

import pytest

from app.core.config import Settings
from app.studio import retention
from app.studio.files import StudioFiles
from app.studio.settings import set_studio_settings
from app.workers import studio as ws
from tests.studio_helpers import API, BRAND, drain, grant, studio_root
from tests.studio_platforms import FakePlatforms
from tests.test_finance_db import Env, EnvFactory, make_env  # noqa: F401
from tests.test_studio_publishing_db import STUDIO as PUB
from tests.test_studio_publishing_db import (  # noqa: F401
    _studio,
    ready,
    schedule,
    show,
    step,
)

pytestmark = pytest.mark.db
STUDIO = PUB.model_copy(
    update={"STUDIO_RETENTION_ENABLED": True, "STUDIO_DELETE_NEEDS_BACKUP": False}
)
URL = f"{API}/{BRAND}/projects/reel-1/media"
VIDEO = f"projects/{BRAND}/reel-1/reel.mp4"


def make_worker(settings: Settings, env: Env, fake: FakePlatforms) -> ws.StudioWorker:
    return ws.StudioWorker(settings, STUDIO, env.maker, transport=fake.transport)


async def published(env: Env, settings: Settings) -> tuple[ws.StudioWorker, Any]:
    set_studio_settings(STUDIO)
    w = make_worker(settings, env, FakePlatforms())
    pub, acc = await ready(env, settings)
    for _ in range(6):
        await step(env, w)
    assert (await show(env, pub))["status"] == "published"
    return w, acc


async def ask(env: Env, w: ws.StudioWorker, what: str, key: str) -> Any:
    r = await env.send("a", "POST", f"{URL}/{what}", json={"idempotency_key": key})
    assert r.status_code == 202, r.text
    await drain(w)
    return (await env.get("a", f"{API}/{BRAND}/jobs/{r.json()['id']}")).json()


async def night(env: Env, w: ws.StudioWorker) -> dict[str, int]:
    """The nightly task on a new day."""
    await env.sql("DELETE FROM studio.jobs WHERE kind = 'retention'")
    got = await retention.plan_night(env.maker, STUDIO)
    await drain(w)
    return got


async def test_archive_and_restore_after_publishing(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    async with make_env() as env:
        w, acc = await published(env, settings)
        root = studio_root(settings)
        before = (root / VIDEO).stat()
        state = (await env.get("a", URL)).json()
        assert state["can_archive"] and state["files"] == 1 and state["archive_at"] is None
        job = await ask(env, w, "archive", "archive-1")
        assert job["status"] == "succeeded" and job["result"]["moved"] == ["video"]
        assert not (root / VIDEO).exists() and (root / "archive" / VIDEO).exists()
        assert (root / f"projects/{BRAND}/reel-1/cover.jpg").exists()  # only large videos
        state = (await env.get("a", URL)).json()
        assert (state["archived_files"], state["reasons"]) == (1, ["archived"])
        assert state["delete_at"] is not None
        p = (await env.get("a", f"{API}/{BRAND}/projects/reel-1")).json()
        video = next(a for a in p["assets"] if a["id"] == "video")
        assert (video["available"], video["archived"], video["url"]) == (False, True, None)
        # Nothing can be planned with an archived video.
        await env.sql("UPDATE studio.publications SET status = 'cancelled'")
        ((approval,),) = await env.sql("SELECT id FROM studio.approvals WHERE status = 'active'")
        r = await schedule(env, str(approval), acc, key="again-123")
        assert (r.status_code, r.json()["detail"]["code"]) == (409, "asset_archived")
        await env.sql("UPDATE studio.publications SET status = 'published'")
        job = await ask(env, w, "restore", "restore-1")
        assert job["result"]["moved"] == ["video"]
        after = (root / VIDEO).stat()
        assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
        r = await env.get("a", f"{API}/{BRAND}/projects/reel-1/assets/video/content")
        assert r.status_code == 200
        # A restored project is kept until someone says otherwise.
        assert (await env.get("a", URL)).json()["reasons"] == ["kept"]


async def test_only_finished_projects_are_archived(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    """D3 of the review: a cancelled destination does not keep a project forever."""
    async with make_env() as env:
        w, _ = await published(env, settings)
        await env.sql(
            "INSERT INTO studio.social_accounts (brand_id, platform, external_id, username) "
            "VALUES (:b, 'threads', '9', 'x')", b=BRAND,
        )  # fmt: skip
        await env.sql(
            "INSERT INTO studio.publications (brand_id, project_id, approval_id, account_id, "
            "platform, post_type, title, content_hash, status, publish_at, expires_at, "
            "idempotency_key, request_hash) SELECT p.brand_id, p.project_id, p.approval_id, a.id, "
            "'threads', 'video', 't', 'h', 'failed', now(), now() + interval '1 hour', 'k', 'h' "
            "FROM studio.publications p, studio.social_accounts a WHERE a.platform = 'threads'"
        )
        job = await ask(env, w, "archive", "archive-1")
        assert (job["status"], job["error_code"]) == ("failed", "not_archivable")
        assert (await env.get("a", URL)).json()["reasons"] == ["posts_open"]
        await env.sql("UPDATE studio.publications SET status = 'cancelled' WHERE status = 'failed'")
        assert (await env.get("a", URL)).json()["can_archive"]
        await env.sql("UPDATE studio.projects SET current_revision = 2")
        async with env.maker() as db:
            assert (await retention.inspect(db, BRAND, "reel-1")).reasons == ["edited_since"]
        assert (studio_root(settings) / VIDEO).exists()


async def test_nightly_archive_then_delete_after_the_quarantine(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    async with make_env() as env:
        w, _ = await published(env, settings)
        root = studio_root(settings)
        url = f"{API}/{BRAND}/retention"
        assert (await env.send("a", "PUT", url, json={"days": 30})).status_code == 403
        await env.sql("UPDATE studio.publications SET published_at = now() - interval '20 days'")
        assert (await night(env, w))["archive"] == 0  # no retention time set
        await grant(env, "admin")
        r = await env.send("admin", "PUT", url, json={"days": 30})
        assert r.json() == {"days": 30, "quarantine_days": 14, "enabled": True}
        assert (await env.send("admin", "PUT", url, json={"days": 3})).status_code == 422
        assert (await night(env, w))["archive"] == 0  # too recent
        assert (await env.get("a", URL)).json()["archive_at"] is not None
        await env.sql("UPDATE studio.publications SET published_at = now() - interval '31 days'")
        assert (await night(env, w))["archive"] == 1
        archived = root / "archive" / VIDEO
        assert archived.exists() and not (root / VIDEO).exists()
        assert (await night(env, w))["purge"] == 0 and archived.exists()
        await env.sql("UPDATE studio.assets SET quarantined_at = quarantined_at - interval "
                      "'15 days' WHERE quarantined_at IS NOT NULL")  # fmt: skip
        r = await env.send("a", "PUT", URL, json={"keep": True})
        assert r.json()["delete_at"] is None
        assert (await night(env, w))["purge"] == 0 and archived.exists()
        await env.send("a", "PUT", URL, json={"keep": False})
        assert (await night(env, w))["purge"] == 1 and not archived.exists()
        state = (await env.get("a", URL)).json()
        assert (state["deleted_files"], state["archived_files"]) == (1, 0)
        r = await env.get("a", f"{API}/{BRAND}/projects/reel-1/assets/video/content")
        assert (r.status_code, r.json()["detail"]["code"]) == (410, "asset_purged")


async def test_interrupted_moves_are_finished_in_the_night(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    async with make_env() as env:
        w, _ = await published(env, settings)
        root = studio_root(settings)
        archived = root / "archive" / VIDEO
        # The decision was stored, then the machine stopped: in each direction.
        await env.sql("UPDATE studio.assets SET quarantined_at = now() WHERE id = 'video'")
        await night(env, w)
        assert archived.exists() and not (root / VIDEO).exists()
        await env.sql("UPDATE studio.assets SET quarantined_at = NULL")
        await night(env, w)
        assert (root / VIDEO).exists() and not archived.exists()
        # Another file at the archive path is neither overwritten nor deleted.
        archived.write_bytes(b"something else")
        await env.sql("UPDATE studio.assets SET quarantined_at = now() - interval '1 day', "
                      "purged_at = now() WHERE id = 'video'")  # fmt: skip
        await night(env, w)
        assert archived.read_bytes() == b"something else" and (root / VIDEO).exists()


async def test_leftovers_of_crashes_are_removed(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    async with make_env() as env:
        w, _ = await published(env, settings)
        root = studio_root(settings)
        old = time.time() - 8 * 86400

        def put(path: str, age: float = old) -> Path:
            f = root / path
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b"x" * 10)
            os.utime(f, (age, age))
            return f

        orphan, new = (
            put(f"renders/{BRAND}/reel-1/a.mp4"),
            put(f"renders/{BRAND}/b.mp4", time.time()),
        )
        paid = put(f"generated/{BRAND}/reel-1/c.png")
        other = put("renders/unknown/d.mp4")
        work = put("temp/work-1/e.mp4").parent
        os.utime(work, (old, old))
        await night(env, w)
        assert not orphan.exists() and not work.exists()
        assert new.exists() and paid.exists() and other.exists()
        rows = await env.sql(
            "SELECT result FROM studio.jobs WHERE kind = 'retention' AND brand_id = :b "
            "AND payload->>'action' = 'tidy'", b=BRAND,
        )  # fmt: skip
        assert rows[0][0]["orphan_bytes_removed"] == 10
        assert rows[0][0]["unregistered"] == [f"generated/{BRAND}/reel-1/c.png"]


async def test_files_restored_from_a_backup_are_accepted_by_content(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    async with make_env() as env:
        w, _ = await published(env, settings)
        folder = studio_root(settings) / f"projects/{BRAND}/reel-1"
        shutil.copytree(folder, folder.with_name("copy"))
        shutil.rmtree(folder)
        folder.with_name("copy").rename(folder)
        (folder / "cover2.jpg").write_bytes(b"changed")
        (folder / "cover.jpg").unlink()
        content = f"{API}/{BRAND}/projects/reel-1/assets/video/content"
        assert (await env.get("a", content)).status_code == 409
        r = await env.send(
            "a", "POST", f"{API}/{BRAND}/media/recheck", json={"idempotency_key": "recheck-1"}
        )
        await drain(w)
        job = (await env.get("a", f"{API}/{BRAND}/jobs/{r.json()['id']}")).json()
        got = job["result"]
        assert (got["checked"], got["updated"]) == (3, 1), got
        assert (got["missing"], got["changed"]) == (["reel-1/cover"], ["reel-1/cover2"])
        assert (await env.get("a", content)).status_code == 200


def test_the_disk_must_be_there(settings: Settings) -> None:
    files = StudioFiles(settings, STUDIO)
    studio_root(settings)
    settings.data_marker_path.unlink(missing_ok=True)
    for call in (lambda: files.identity("a/b"), lambda: files.move("a/b", "c/d"),
                 lambda: files.old_files("renders", 1)):  # fmt: skip
        with pytest.raises(Exception, match="not available"):
            call()
