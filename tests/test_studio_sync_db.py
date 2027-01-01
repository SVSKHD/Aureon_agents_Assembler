"""Projects that follow a production folder, archiving, and versions of an export."""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select, update

from app.core.config import Settings
from app.models.auth import AuditEvent
from app.models.studio import (
    StudioApproval,
    StudioAsset,
    StudioContentItem,
    StudioJob,
    StudioPublication,
)
from app.studio import retention, sync, watch
from app.studio.errors import StudioError
from app.studio.files import StudioFiles
from app.studio.settings import SyncRule, set_studio_settings
from tests.studio_helpers import (
    API,
    BRAND,
    STUDIO,
    add_account,
    approve,
    drain,
    facts_file,
    grant,
    import_project,
    make_folder,
    studio_root,
    worker,
)
from tests.test_finance_db import Env, EnvFactory, make_env  # noqa: F401
from tests.test_studio_discovery import SLOT, campaign, write

pytestmark = pytest.mark.db
URL = f"{API}/{BRAND}"
PID = f"mdz-{SLOT}"
CAPTION = "Go deeper\n\n3D anatomy adapted from BodyParts3D, © DBCLS, CC BY 4.0."


def video(n: int, **facts: Any) -> bytes:
    return facts_file(take=n, **facts)


def reel(
    root: Path, slot: str = SLOT, n: int = 1, stage: str = "completed", **manifest: Any
) -> None:
    folder, made = root / "reels" / slot, root / "state/production.json"
    known = json.loads(made.read_text())["reels"] if made.exists() else {}
    write(made, {"at": "2026-12-30T10:00:00+05:30", "reels": {**known, slot: stage}})
    write(folder / "final.mp4", video(n))
    write(folder / "cover.jpg", facts_file(kind="image", take=n))
    path = folder / "manifest.json"
    doc = json.loads(path.read_text()) if path.exists() else {"title": slot}
    doc.pop("sha256", None)
    write(path, {**doc, "instagram": {"caption": CAPTION}, **manifest})


class Follow:
    """A campaign on disk, and what the worker does in its minutes."""

    def __init__(self, env: Env, settings: Settings, root: Path) -> None:
        self.env, self.settings, self.root = env, settings, root
        self.studio = STUDIO.model_copy(
            update={
                "STUDIO_CONTENT_ROOTS": {BRAND: {"campaign": str(root)}},
                "STUDIO_CONTENT_SYNC": {
                    BRAND: {"campaign": SyncRule(prefix="mdz-", license="Own work")}
                },
            }
        )
        set_studio_settings(self.studio)

    async def minutes(self) -> list[dict[str, Any]]:
        """A changed folder is scanned, and its content is taken. The results of the sync jobs."""
        eye = watch.Watcher(self.studio, self.env.maker)
        before = await self.jobs()
        for _ in range(3):
            await eye.once()
            await drain(worker(self.settings, self.env.maker, studio=self.studio))
        done = [j for k, j in (await self.jobs()).items() if k not in before]
        assert all(j.status == "succeeded" for j in done), [(j.error_code, j.error) for j in done]
        return [dict(j.result or {}) for j in done]

    async def jobs(self) -> dict[Any, StudioJob]:
        async with self.env.maker() as db:
            rows = await db.scalars(
                select(StudioJob).where(StudioJob.kind == "sync").order_by(StudioJob.created_at)
            )
            return {j.id: j for j in rows}

    async def project(self, pid: str = PID) -> dict[str, Any]:
        r = await self.env.get("a", f"{URL}/projects/{pid}")
        assert r.status_code == 200, r.text
        return dict(r.json())

    async def revise(self, pid: str = PID, **body: Any) -> Any:
        base = (await self.project(pid))["current_revision"]
        return await self.env.send(
            "a", "POST", f"{URL}/projects/{pid}/revisions", json={"base_revision": base, **body}
        )


@pytest.fixture
async def follow(make_env: EnvFactory, settings: Settings, tmp_path: Path) -> Any:  # noqa: F811
    root = tmp_path / "campaign"
    campaign(root)
    reel(root)
    studio_root(settings)
    async with make_env() as env:
        await grant(env, "a")
        try:
            yield Follow(env, settings, root)
        finally:
            set_studio_settings(None)


def file_of(p: dict[str, Any], key: str = "video_asset_id") -> dict[str, Any]:
    return next(a for a in p["assets"] if a["id"] == p[key])


async def test_a_finished_reel_becomes_a_project_and_a_replaced_video_a_revision(
    follow: Follow,
) -> None:
    before = {p: p.stat().st_mtime_ns for p in follow.root.rglob("*")}
    (made,) = await follow.minutes()
    assert made["result"] == "created"
    p = await follow.project()
    assert (p["title"], p["caption"], p["current_revision"]) == ("Squat depth", CAPTION, 1)
    assert p["labels"]["topic"] == "Squat"
    first = file_of(p)
    assert first["license"] == "Own work"
    assert first["attribution"] == "3D anatomy adapted from BodyParts3D, © DBCLS, CC BY 4.0."
    assert {a["role"] for a in p["assets"]} == {
        "original_video", "cover", "source", "narration",
    }  # fmt: skip
    assert p["campaign"]["current"] and p["campaign"]["waiting_asset_id"] is None
    assert {p: p.stat().st_mtime_ns for p in follow.root.rglob("*")} == before
    assert await follow.minutes() == []  # nothing changed, nothing to do

    reel(follow.root, n=2, title="Squat deeper")
    (again,) = await follow.minutes()
    assert (again["result"], again["changed"]) == ("revised", ["cover", "title", "video"])
    p = await follow.project()
    assert (p["title"], p["current_revision"], p["render_required"]) == ("Squat deeper", 2, False)
    assert file_of(p)["sha256"] != first["sha256"]
    assert file_of(p)["attribution"] == first["attribution"]
    # The older revision and its video are still there.
    old = (await follow.env.get("a", f"{URL}/projects/{PID}/revisions/1")).json()
    assert old["video_asset_id"] == first["id"]
    assert (await follow.env.get("a", first["url"])).status_code == 200
    # The content names the project, whichever video it had when it was linked.
    (item,) = (await follow.env.get("a", f"{URL}/content")).json()["items"]
    assert (item["project_id"], item["project_waiting"]) == (PID, False)


async def test_what_a_person_changed_stays_and_the_new_video_waits(follow: Follow) -> None:
    await follow.minutes()
    assert (await follow.revise(title="My title")).status_code == 200
    reel(follow.root, n=2, title="Their title")
    (one,) = await follow.minutes()
    assert (one["result"], one["changed"], one["kept"]) == ("revised", ["cover", "video"],
                                                             ["title"])  # fmt: skip
    p = await follow.project()
    assert (p["title"], p["current_revision"]) == ("My title", 3)

    # Cuts belong to one video: the next one waits.
    r = await follow.env.send(
        "a", "POST", f"{URL}/projects/{PID}/cuts",
        json={"base_revision": 3, "segments": [[0, 300]]},
    )  # fmt: skip
    assert r.status_code == 200, r.text
    reel(follow.root, n=3)
    (two,) = await follow.minutes()
    assert two["result"] == "waiting"
    p = await follow.project()
    assert (p["current_revision"], p["render_required"]) == (4, True)
    waiting = p["campaign"]["waiting_asset_id"]
    assert waiting and waiting != p["video_asset_id"] and not p["campaign"]["current"]
    (item,) = (await follow.env.get("a", f"{URL}/content")).json()["items"]
    assert item["project_waiting"]

    url = f"{URL}/projects/{PID}/campaign-version"
    stale = await follow.env.send("a", "POST", url, json={"base_revision": 3})
    assert stale.json()["detail"]["code"] == "revision_conflict"
    r = await follow.env.send("a", "POST", url, json={"base_revision": 4})
    assert r.status_code == 200, r.text
    p = await follow.project()
    assert (p["video_asset_id"], p["title"], p["render_required"]) == (waiting, "My title", False)
    assert p["campaign"]["current"] and p["campaign"]["waiting_asset_id"] is None
    r = await follow.env.send("a", "POST", url, json={"base_revision": 5})
    assert r.json()["detail"]["code"] == "nothing_newer"
    assert await follow.minutes() == []
    # From here on it follows again by itself.
    reel(follow.root, n=4)
    assert (await follow.minutes())[0]["result"] == "revised"


async def test_an_approved_video_is_not_swapped(follow: Follow) -> None:
    await follow.minutes()
    account = await add_account(follow.env)
    r = await approve(follow.env, await follow.project(), account)
    assert r.status_code == 201, r.text
    reel(follow.root, n=2)
    (one,) = await follow.minutes()
    assert one["result"] == "waiting"
    p = await follow.project()
    assert p["approval"] and p["current_revision"] == 1
    assert "approved" in p["in_use"]


async def posted(env: Env, approval: str, account: Any) -> None:
    """Studio posted what was approved for this account."""
    async with env.maker() as db, db.begin():
        a = await db.scalar(select(StudioApproval).where(StudioApproval.id == uuid.UUID(approval)))
        assert a is not None
        now = datetime.now(UTC)
        db.add(
            StudioPublication(
                brand_id=BRAND, project_id=a.project_id, approval_id=a.id, account_id=account,
                platform="instagram", post_type="reel", title="x", content_hash="0" * 64,
                status="published", publish_at=now, expires_at=now + timedelta(hours=1),
                published_at=now, idempotency_key="posted-1", request_hash="0" * 64, post_id="p1",
            )
        )  # fmt: skip


async def test_an_approval_holds_until_every_account_has_its_post(follow: Follow) -> None:
    """What the campaign changed meanwhile arrives when the approval has ended, words included."""
    env = follow.env
    await follow.minutes()
    first, second = await add_account(env), await add_account(env, external_id="178400002")
    p = await follow.project()
    r = await env.send(
        "a", "POST", f"{URL}/projects/{PID}/approvals",
        json={"revision": 1, "video_asset_id": p["video_asset_id"],
              "destinations": [{"account_id": str(first), "post_type": "reel"},
                               {"account_id": str(second), "post_type": "reel"}]},
    )  # fmt: skip
    assert r.status_code == 201, r.text
    await posted(env, r.json()["id"], first)
    reel(follow.root, n=2, title="New title")
    (one,) = await follow.minutes()
    assert (one["result"], one["changed"]) == ("waiting", [])
    p = await follow.project()
    assert (p["current_revision"], p["in_use"]) == (1, ["approved", "campaign"])
    assert p["approval"]
    assert await follow.minutes() == []  # held back, and not asked for at every look

    r = await env.send("a", "DELETE", f"{URL}/projects/{PID}/approvals/{r.json()['id']}")
    assert r.status_code == 200, r.text
    reel(follow.root, n=3)
    await follow.minutes()
    p = await follow.project()
    assert (p["title"], p["campaign"]["current"]) == ("New title", True)
    cover = (follow.root / "reels" / SLOT / "cover.jpg").read_bytes()
    assert file_of(p, "cover_asset_id")["sha256"] == hashlib.sha256(cover).hexdigest()


async def test_a_title_that_an_approval_held_back_arrives_later(follow: Follow) -> None:
    env = follow.env
    await follow.minutes()
    r = await approve(env, await follow.project(), await add_account(env))
    reel(follow.root, title="New title")
    assert [x["result"] for x in await follow.minutes()] == ["kept"]
    r = await env.send("a", "DELETE", f"{URL}/projects/{PID}/approvals/{r.json()['id']}")
    assert r.status_code == 200, r.text
    await follow.minutes()  # nothing in the folder changed
    assert (await follow.project())["title"] == "New title"


async def test_words_that_cuts_held_back_come_with_the_next_video(follow: Follow) -> None:
    env = follow.env
    await follow.minutes()
    cut = {"base_revision": 1, "segments": [[0, 300]]}
    r = await env.send("a", "POST", f"{URL}/projects/{PID}/cuts", json=cut)
    assert r.status_code == 200, r.text
    reel(follow.root, n=2, title="New title")
    assert [x["result"] for x in await follow.minutes()] == ["waiting"]
    p = await follow.project()
    frames = next(a for a in p["assets"] if a["id"] == p["video_asset_id"])["media"]["frames"]
    whole = {"base_revision": 2, "segments": [[0, frames]]}
    r = await env.send("a", "POST", f"{URL}/projects/{PID}/cuts", json=whole)
    assert r.status_code == 200, r.text
    reel(follow.root, n=3)
    assert (await follow.minutes())[0]["changed"] == ["cover", "title", "video"]
    assert (await follow.project())["title"] == "New title"


async def test_a_video_that_is_taken_back_the_same_day_is_followed(follow: Follow) -> None:
    await follow.minutes()
    first = file_of(await follow.project())["sha256"]
    for n in (2, 1, 2, 1):
        reel(follow.root, n=n)
        await follow.minutes()
        assert (file_of(await follow.project())["sha256"] == first) == (n == 1)
    p = await follow.project()
    assert p["current_revision"] == 5
    assert len([a for a in p["assets"] if a["role"] == "original_video"]) == 2  # copied once


async def test_an_archived_file_is_copied_again_only_to_be_shown(
    follow: Follow, settings: Settings
) -> None:
    await follow.minutes()
    files = StudioFiles(settings, STUDIO)
    a = StudioAsset

    async def assets() -> list[StudioAsset]:
        async with follow.env.maker() as db:
            q = select(a).where(a.role == "original_video").order_by(a.created_at, a.id)
            return list(await db.scalars(q))

    async with follow.env.maker() as db, db.begin():
        await db.execute(
            update(a).where(a.role == "original_video").values(quarantined_at=func.now())
        )
    assert retention.settle(files, await assets())["moved"]
    reel(follow.root, title="Only words")
    await follow.minutes()
    assert (await follow.project())["title"] == "Only words"
    assert len(await assets()) == 1
    reel(follow.root, n=2)
    await follow.minutes()
    reel(follow.root, n=1)
    await follow.minutes()
    old, _, again = await assets()
    assert old.sha256 == again.sha256 and old.path != again.path
    async with follow.env.maker() as db, db.begin():
        await db.execute(update(a).values(quarantined_at=None))
    done = retention.settle(files, await assets())
    assert (done["moved"], done["missing"]) == ([old.id], [])


async def test_a_side_file_that_changes_does_not_hold_up_the_video(
    follow: Follow, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = sync.copy_slowly

    def copy(root: Path, noted: dict[str, Any], out: Path, check: Any) -> None:
        if noted["role"] == "narration":
            raise StudioError(409, "asset_changed", "x")
        real(root, noted, out, check)

    monkeypatch.setattr(sync, "copy_slowly", copy)
    assert [x["result"] for x in await follow.minutes()] == ["created"]
    assert "narration" not in {x["role"] for x in (await follow.project())["assets"]}


async def test_an_imported_project_is_followed_by_its_name(
    follow: Follow, settings: Settings
) -> None:
    """The imported project shows an older video, of which the campaign keeps a copy elsewhere."""
    folder = make_folder(settings, folder=PID, project=PID, title="Imported")
    (folder / "reel.mp4").write_bytes(video(0))
    write(follow.root / "state/backup-1/final.mp4", video(0))
    p = await import_project(follow.env, settings, folder=PID)
    (one,) = await follow.minutes()
    assert (one["result"], one["project_id"]) == ("revised", PID)
    now = await follow.project()
    assert now["current_revision"] == 2 and file_of(now)["sha256"] != file_of(p)["sha256"]
    async with follow.env.maker() as db:
        rows = await db.scalars(
            select(StudioContentItem.project_id).order_by(StudioContentItem.source_key)
        )
        assert list(rows) == [PID, None]


async def test_an_imported_project_with_the_same_video_only_gets_the_link(
    follow: Follow, settings: Settings
) -> None:
    folder = make_folder(settings, folder="old", project="old-name", title="Imported")
    (folder / "reel.mp4").write_bytes(video(1))
    (folder / "cover.jpg").write_bytes(facts_file(kind="image", take=1))
    await import_project(follow.env, settings, folder="old")
    (one,) = await follow.minutes()
    assert (one["result"], one["project_id"]) == ("same", "old-name")
    p = await follow.project("old-name")
    assert (p["current_revision"], p["title"]) == (1, "Imported")
    # A title that changes later reaches it only while nobody else named it.
    reel(follow.root, n=1, title="New name")
    (two,) = await follow.minutes()
    assert (two["result"], two["changed"]) == ("revised", ["title"])


async def test_unfinished_and_unknown_reels_are_left_alone(follow: Follow) -> None:
    plan = json.loads((follow.root / "plan.json").read_text())
    plan["slots"]["2027-01-09-0600"] = {"topic": "Later"}
    write(follow.root / "plan.json", plan)
    write(follow.root / "reels/fix-1/final.mp4", video(8))
    assert len(await follow.minutes()) == 1
    ids = [p["id"] for p in (await follow.env.get("a", f"{URL}/projects")).json()["items"]]
    assert ids == [PID]
    # Another brand's setting does nothing here, and without the setting nothing happens.
    async with follow.env.maker() as db, db.begin():
        assert await sync.queue(db, follow.studio, "svskhd") == 0
        assert await sync.queue(db, STUDIO, BRAND) == 0


async def test_a_reel_that_is_drawn_again_is_taken_when_the_campaign_takes_it(
    follow: Follow,
) -> None:
    await follow.minutes()
    first = file_of(await follow.project())["sha256"]
    used = follow.root / "state/backup-used.json"
    write(used, {SLOT: f"old-{SLOT}"})
    reel(follow.root, n=2)  # drawn, not checked yet: the older version is still the one to post
    assert await follow.minutes() == []
    p = await follow.project()
    assert (p["current_revision"], file_of(p)["sha256"]) == (1, first)
    write(used, {})
    (one,) = await follow.minutes()
    assert one["result"] == "revised"
    assert file_of(await follow.project())["sha256"] != first


async def test_a_file_that_changes_while_it_is_copied_is_not_taken(
    follow: Follow, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, final = sync.copy_slowly, follow.root / "reels" / SLOT / "final.mp4"

    def copy(root: Path, noted: dict[str, Any], out: Path, check: Any) -> None:
        if noted["path"].endswith("final.mp4"):
            st = final.stat()
            final.write_bytes(video(1).replace(b'"take": 1', b'"take": 7'))
            os.utime(final, ns=(st.st_atime_ns, st.st_mtime_ns))
        real(root, noted, out, check)

    monkeypatch.setattr(sync, "copy_slowly", copy)
    eye = watch.Watcher(follow.studio, follow.env.maker)
    for _ in range(2):
        await eye.once()
        await drain(worker(follow.settings, follow.env.maker, studio=follow.studio))
    (job,) = (await follow.jobs()).values()
    assert (job.status, job.error_code) == ("failed", "asset_changed")
    assert (await follow.env.get("a", f"{URL}/projects/{PID}")).status_code == 404
    # It is not asked for again at every look.
    await eye.once()
    assert len(await follow.jobs()) == 1


async def test_a_project_in_use_cannot_be_archived(follow: Follow, settings: Settings) -> None:
    env = follow.env
    plan = json.loads((follow.root / "plan.json").read_text())
    later = "2027-01-09-0600"
    plan["slots"][later] = {"topic": "Later"}
    write(follow.root / "plan.json", plan)
    reel(follow.root, later, n=5)
    await follow.minutes()
    url = f"{URL}/projects/mdz-{later}"
    assert (await follow.project(f"mdz-{later}"))["in_use"] == ["campaign"]
    r = await env.send("a", "POST", f"{url}/archive")
    assert (r.status_code, r.json()["detail"]["code"]) == (409, "project_in_use")

    make_folder(settings)
    p = await import_project(env, settings)
    mine = f"{URL}/projects/{p['id']}"
    account = await add_account(env)
    a = await approve(env, p, account)
    assert a.status_code == 201, a.text
    r = await env.send("a", "POST", f"{mine}/archive")
    assert (r.status_code, r.json()["detail"]["code"]) == (409, "project_in_use")
    r = await env.send("a", "DELETE", f"{mine}/approvals/{a.json()['id']}")
    assert r.status_code == 200
    async with env.maker() as db, db.begin():
        db.add(StudioJob(brand_id=BRAND, project_id=p["id"], kind="proxy", idempotency_key="x" * 9,
                         request_hash="0" * 64, payload={}))  # fmt: skip
    assert (await follow.project(p["id"]))["in_use"] == ["work_running"]
    async with env.maker() as db, db.begin():
        await db.execute(update(StudioJob).values(status="cancelled"))

    await grant(env, "b", BRAND, ["view"])
    assert (await env.send("b", "POST", f"{mine}/archive")).status_code == 403
    for _ in range(2):
        r = await env.send("a", "POST", f"{mine}/archive")
        assert (r.status_code, r.json()["state"]) == (200, "archived")
    listed = (await env.get("a", f"{URL}/projects?state=archived")).json()["items"]
    assert [x["id"] for x in listed] == [p["id"]]
    r = await env.send("a", "POST", f"{mine}/revisions", json={"base_revision": 1, "title": "No"})
    assert r.json()["detail"]["code"] == "project_archived"
    assert (await env.get("a", p["assets"][0]["url"])).status_code == 200  # nothing was deleted
    r = await env.send("a", "POST", f"{mine}/restore")
    assert (r.status_code, r.json()["state"]) == (200, "active")
    after = await follow.project(p["id"])
    assert after["assets"] == p["assets"] and after["current_revision"] == 1
    async with env.maker() as db:
        names = await db.scalars(select(AuditEvent.event_type).order_by(AuditEvent.id))
        kinds = [e for e in names if e in ("studio.project_archived", "studio.project_restored")]
        assert kinds == ["studio.project_archived", "studio.project_restored"]


async def test_an_archived_project_is_not_followed(follow: Follow) -> None:
    await follow.minutes()
    reel(follow.root, stage="published")
    await follow.minutes()
    r = await follow.env.send("a", "POST", f"{URL}/projects/{PID}/archive")
    assert r.status_code == 200, r.text
    reel(follow.root, n=2, stage="published")
    assert await follow.minutes() == []
    assert (await follow.project())["current_revision"] == 1
    r = await follow.env.send("a", "POST", f"{URL}/projects/{PID}/restore")
    assert r.status_code == 200
    assert (await follow.minutes())[0]["result"] == "revised"


async def test_a_version_of_a_video_is_a_download_and_nothing_else(follow: Follow) -> None:
    await follow.minutes()
    env, p = follow.env, await follow.project()
    url, source = f"{URL}/projects/{PID}/versions", p["video_asset_id"]
    r = await env.send("a", "POST", url, json={"asset_id": source, "side": 1440})
    assert (r.status_code, r.json()["detail"]["code"]) == (422, "larger_than_video")
    r = await env.send("a", "POST", url, json={"asset_id": p["cover_asset_id"]})
    assert r.json()["detail"]["code"] == "not_an_export"
    wish = {"asset_id": source, "side": 720, "quality": "small", "codec": "h264"}
    r = await env.send("a", "POST", url, json=wish)
    assert r.status_code == 202, r.text
    await drain(worker(follow.settings, env.maker, studio=follow.studio))
    job = (await env.get("a", f"{URL}/jobs/{r.json()['id']}")).json()
    assert job["status"] == "succeeded", job
    made = next(a for a in (await follow.project())["assets"] if a["version_of"])
    assert made["version"] == {"side": 720, "quality": "small", "codec": "h264"}
    assert (made["version_of"], made["visual_hash"]) == (source, None)
    # It cannot be approved in place of the video, nor made of another version.
    account = await add_account(env)
    r = await env.send(
        "a", "POST", f"{URL}/projects/{PID}/approvals",
        json={"revision": 1, "video_asset_id": made["id"],
              "destinations": [{"account_id": str(account), "post_type": "reel"}]},
    )  # fmt: skip
    assert r.json()["detail"]["code"] == "render_required"
    r = await env.send(
        "a", "POST", f"{URL}/projects/{PID}/approvals",
        json={"revision": 1, "destinations": [
            {"account_id": str(account), "post_type": "story", "media_asset_ids": [made["id"]]}]},
    )  # fmt: skip
    assert r.json()["detail"]["code"] == "download_only"
    r = await env.send("a", "POST", url, json={"asset_id": made["id"]})
    assert r.json()["detail"]["code"] == "not_an_export"
    # The same wish again is the same file.
    r = await env.send("a", "POST", url, json=wish)
    await drain(worker(follow.settings, env.maker, studio=follow.studio))
    assert (await env.get("a", f"{URL}/jobs/{r.json()['id']}")).json()["result"] == {
        "asset_id": made["id"], "reused": True,
    }  # fmt: skip
    async with env.maker() as db:
        assert (
            len(list(await db.scalars(select(StudioAsset).where(StudioAsset.role == "export"))))
            == 1
        )
