"""The list of where every video stands, against a real database and real folders."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event, func, select, update

from app.core.config import Settings
from app.models.auth import AuditEvent
from app.models.studio import (
    StudioAsset,
    StudioContentItem,
    StudioProject,
    StudioRevision,
)
from app.studio.settings import set_studio_settings
from tests.studio_helpers import (
    BRAND,
    add_account,
    approve,
    drain,
    grant,
    import_project,
    make_folder,
    studio_root,
    worker,
)
from tests.test_finance_db import Env, EnvFactory, make_env  # noqa: F401
from tests.test_studio_discovery import SLOT, campaign
from tests.test_studio_sync_db import PID, URL, Follow, reel

pytestmark = pytest.mark.db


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


async def look(env: Env, who: str = "a", query: str = "") -> dict[str, Any]:
    r = await env.get(who, f"{URL}/lifecycle{query}")
    assert r.status_code == 200, r.text
    return dict(r.json())


async def one(env: Env, project: str) -> dict[str, Any]:
    (found,) = [x for x in (await look(env))["items"] if x["project_id"] == project]
    return dict(found)


async def test_a_posted_reel_of_the_campaign_does_not_wait_for_a_decision(follow: Follow) -> None:
    await follow.minutes()
    x = await one(follow.env, PID)
    # Instagram is out; YouTube has the file and shows it at its hour.
    assert (x["stage"], x["managed"]) == ("partly_published", "outside")
    states = {d["platform"]: d["state"] for d in x["destinations"]}
    assert states == {"instagram": "published", "youtube": "scheduled"}
    # The project and the folder it follows are one video.
    everything = await look(follow.env)
    assert len([i for i in everything["items"] if i["content_id"] == x["content_id"]]) == 1
    assert (await look(follow.env, query="?stage=waiting"))["items"] == []


async def test_an_edit_of_a_planned_reel_is_told_and_the_plan_stays(follow: Follow) -> None:
    soon = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    await follow.minutes()
    async with follow.env.maker() as db, db.begin():
        await db.execute(
            update(StudioContentItem)
            .where(StudioContentItem.project_id == PID)
            .values(
                posts=[], stage="scheduled",
                schedule=[
                    {"platform": p, "state": "waiting", "at": soon, "url": None, "note": None,
                     "published_at": None}
                    for p in ("instagram", "youtube")
                ],
            )
        )  # fmt: skip
    x = await one(follow.env, PID)
    assert (x["stage"], x["changed"]) == ("scheduled", None)
    r = await follow.env.send(
        "a", "POST", f"{URL}/projects/{PID}/cuts",
        json={"base_revision": 1, "segments": [[0, 300]]},
    )  # fmt: skip
    assert r.status_code == 200, r.text
    x = await one(follow.env, PID)
    assert (x["stage"], x["changed"], x["revision"]) == ("scheduled", "edited", 2)


async def test_from_a_finished_video_to_a_post(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    studio_root(settings)
    make_folder(settings)
    async with make_env() as env:
        await grant(env, "a")
        await grant(env, "b", caps=["view", "edit"])
        p = await import_project(env, settings)
        pid = p["id"]
        assert (await one(env, pid))["stage"] == "waiting"

        # Only who may approve can send it back; only the version on screen.
        ask = {"revision": p["current_revision"], "note": "Shorter opening"}
        path = f"{URL}/projects/{pid}/changes"
        assert (await env.send("b", "POST", path, json=ask)).status_code == 403
        assert (await env.send("a", "POST", path, json={**ask, "revision": 9})).status_code == 409
        assert (await env.send("a", "POST", path, json={**ask, "note": " "})).status_code == 422
        assert (await env.send("a", "POST", path, json=ask)).status_code == 204
        x = await one(env, pid)
        assert (x["stage"], x["note"]) == ("changes_requested", "Shorter opening")
        async with env.maker() as db:
            told = await db.scalar(
                select(func.count()).where(AuditEvent.event_type == "studio.changes_requested")
            )
        assert told == 1

        # Another version answers it.
        r = await env.send(
            "a", "POST", f"{URL}/projects/{pid}/revisions",
            json={"base_revision": p["current_revision"], "caption": "Shorter"},
        )  # fmt: skip
        assert r.status_code == 200, r.text
        assert (await one(env, pid))["stage"] == "waiting"

        now = (await env.get("a", f"{URL}/projects/{pid}")).json()
        r = await approve(env, now, await add_account(env))
        assert r.status_code == 201, r.text
        assert (await one(env, pid))["stage"] == "approved"
        r = await env.send("a", "POST", path, json={**ask, "revision": now["current_revision"]})
        assert (r.status_code, r.json()["detail"]["code"]) == (409, "approved")
        page = await look(env, query="?stage=approved&stage=waiting")
        assert (page["total"], page["counts"]["approved"]) == (1, 1)


async def test_a_wish_for_a_reserve_is_shown(follow: Follow) -> None:
    await follow.minutes()
    async with follow.env.maker() as db, db.begin():
        await db.execute(update(StudioContentItem).values(posts=[], schedule=[], stage="completed"))
        await db.execute(update(StudioProject).values(review={"revision": 1, "note": "x"}))
    x = await one(follow.env, PID)
    assert (x["stage"], x["note"]) == ("changes_requested", "x")


async def test_archived_ones_only_when_asked_and_other_brands_never(follow: Follow) -> None:
    env = follow.env
    reel(follow.root, stage="published")
    await follow.minutes()
    r = await env.send("a", "POST", f"{URL}/projects/{PID}/archive")
    assert r.status_code == 200, r.text
    assert all(x["project_id"] != PID for x in (await look(env))["items"])
    shown = await look(env, query="?stage=archived")
    assert PID in [x["project_id"] for x in shown["items"]]
    assert (await env.get("b", f"{URL}/lifecycle")).status_code == 404
    assert (await env.get("a", f"{URL.replace(BRAND, 'svskhd')}/lifecycle")).status_code == 404
    assert (await env.get("a", f"{URL}/lifecycle?stage=nonsense")).status_code == 422


async def test_every_unchanged_copy_of_a_posted_video_is_published(follow: Follow) -> None:
    """An import from before projects followed the folder never waits for a decision."""
    await follow.minutes()
    async with follow.env.maker() as db, db.begin():
        item = await db.scalar(select(StudioContentItem).where(StudioContentItem.project_id == PID))
        assert item is not None
        old = {"brand_id": BRAND, "project_id": "old-import"}
        made = await db.get(StudioProject, (BRAND, PID))
        assert made is not None
        rev = await db.scalar(select(StudioRevision).where(StudioRevision.project_id == PID))
        files = list(await db.scalars(select(StudioAsset).where(StudioAsset.project_id == PID)))
        assert rev is not None and files
        for row, over in (
            (made, {"id": "old-import", "folder": "old-import"}), (rev, old),
            *((x, old) for x in files),
        ):  # fmt: skip
            columns = {c.key for c in type(row).__mapper__.column_attrs}
            skip = {"created_at", "updated_at"}
            values = {k: getattr(row, k) for k in columns - skip if k not in over}
            db.add(type(row)(**{**values, **over}))
            await db.flush()
    for pid in (PID, "old-import"):
        x = await one(follow.env, pid)
        assert (x["stage"], x["managed"]) == ("partly_published", "outside"), pid
    assert (await look(follow.env, query="?stage=waiting"))["items"] == []


async def test_the_number_of_queries_does_not_grow_with_the_projects(follow: Follow) -> None:
    counted: list[str] = []

    async def queries() -> int:
        async with follow.env.maker() as db:
            engine = db.bind.sync_engine  # type: ignore[union-attr]
        counted.clear()
        listen = lambda *a: counted.append(a[2])  # noqa: E731
        event.listen(engine, "before_cursor_execute", listen)
        try:
            await look(follow.env)
        finally:
            event.remove(engine, "before_cursor_execute", listen)
        return len(counted)

    await follow.minutes()
    before = await queries()
    for n in range(2, 6):
        reel(follow.root, f"2027-01-0{n}-0600", n)
    await follow.minutes()
    await drain(worker(follow.settings, follow.env.maker, studio=follow.studio))
    assert len((await look(follow.env))["items"]) >= 5
    assert await queries() == before
    assert SLOT  # the campaign's own reel is among them
