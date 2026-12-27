"""The Studio library on PostgreSQL and real files: one copy, rights, brands, templates."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from app.core.config import Settings
from app.studio.creative_delivery import example_timeline
from app.studio.settings import set_studio_settings
from tests.studio_helpers import (
    API,
    BRAND,
    STUDIO,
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

pytestmark = pytest.mark.db
B = f"{API}/{BRAND}"
P = f"{B}/projects/reel-1"
ITEM = {"project_id": "reel-1", "asset_id": "cover2", "kind": "image", "name": "Gym",
        "rights": "licensed", "license": "Stock 42", "tags": ["gym"]}  # fmt: skip


@pytest.fixture(autouse=True)
def _studio() -> Any:
    set_studio_settings(STUDIO)
    yield
    set_studio_settings(None)


async def _ok(
    env: Env, method: str, path: str, status: int = 200, who: str = "a", **kw: Any
) -> Any:
    r = await env.send(who, method, path, **kw)
    assert r.status_code == status, r.text
    return r.json()


async def _no(env: Env, method: str, path: str, code: str, who: str = "a", **kw: Any) -> None:
    r = await env.send(who, method, path, **kw)
    assert r.status_code >= 400 and r.json()["detail"]["code"] == code, r.text


async def _keep(env: Env, settings: Settings, **body: Any) -> Any:
    job = await _ok(env, "POST", f"{B}/library", 202, json=ITEM | body)
    await drain(worker(settings, env.maker))
    got = (await env.get("a", f"{B}/jobs/{job['id']}")).json()
    assert got["status"] == "succeeded", got
    return got["result"]


def _stored(settings: Settings) -> list[Path]:
    return [p for p in (studio_root(settings) / "library").rglob("*") if p.is_file()]


async def _second(env: Env, settings: Settings) -> None:
    make_folder(settings, folder="reel-2", project="reel-2")
    await import_project(env, settings, folder="reel-2")


async def test_a_file_is_kept_once_and_used_without_a_copy(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        make_folder(settings)
        await grant(env, "a")
        await import_project(env, settings)
        await _second(env, settings)
        first = await _keep(env, settings)
        assert first["reused"] is False
        assert (await _keep(env, settings, name="Same bytes")) == {**first, "reused": True}
        assert len(_stored(settings)) == 1
        page = (await env.get("a", f"{B}/library?kind=image&tag=gym&q=gy")).json()
        assert page["total"] == 1 and page["items"][0]["id"] == first["item_id"]
        item = page["items"][0]
        found = await _ok(env, "POST", f"{B}/library/lookup", json={"sha256": item["sha256"]})
        assert found["item"]["id"] == item["id"]
        r = await env.get("a", item["url"])
        assert r.status_code == 200 and r.content == b"cover two reel-1"

        use = {"item_id": item["id"]}
        a = await _ok(env, "POST", f"{B}/projects/reel-2/library-assets", json=use)
        again = await _ok(env, "POST", f"{B}/projects/reel-2/library-assets", json=use)
        assert a == again and (a["role"], a["license"]) == ("image", "Stock 42")
        assert (await env.get("a", a["url"])).content == b"cover two reel-1"
        assert len(_stored(settings)) == 1
        one = (await env.get("a", f"{B}/library/{item['id']}")).json()
        assert one["used_in"] == ["reel-2"] and one["origin"]["project"] == "reel-1"

        # Retired: not offered to other projects, but those that have it keep it.
        await _ok(env, "PATCH", f"{B}/library/{item['id']}", json={"retired": True})
        assert (await env.get("a", f"{B}/library")).json()["total"] == 0
        await _no(env, "POST", f"{P}/library-assets", "library_item_retired", json=use)
        await _ok(env, "POST", f"{B}/projects/reel-2/library-assets", json=use)

        # After a restore from a copy the file has a new inode; its content decides.
        path = _stored(settings)[0]
        data = path.read_bytes()
        path.rename(path.with_suffix(".old"))
        path.write_bytes(data)
        os.utime(path, (1, 1))
        assert (await env.get("a", item["url"])).status_code == 409
        await _ok(env, "POST", f"{B}/media/recheck", 202, json={"idempotency_key": "recheck-1"})
        await drain(worker(settings, env.maker))
        assert (await env.get("a", item["url"])).status_code == 200
        assert (await env.get("a", a["url"])).status_code == 200


async def test_an_ended_licence_stops_new_use_and_approval(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        make_folder(settings)
        await grant(env, "a")
        await import_project(env, settings)
        await _second(env, settings)
        await _no(env, "POST", f"{B}/library", "wrong_kind", json=ITEM | {"kind": "music"})
        await _no(
            env, "POST", f"{B}/library", "attribution_required", json=ITEM | {"rights": "cc_by"}
        )
        iid = (await _keep(env, settings, license_expires="2099-01-01"))["item_id"]
        use = {"item_id": iid, "asset_id": "bought"}
        await _ok(env, "POST", f"{B}/projects/reel-2/library-assets", json=use)
        body = {"base_revision": 1, "cover_asset_id": "bought"}
        await _ok(env, "POST", f"{B}/projects/reel-2/revisions", json=body)
        account = await add_account(env)
        project = (await env.get("a", f"{B}/projects/reel-2")).json()
        assert (await approve(env, project, account)).status_code == 201
        await _ok(env, "PATCH", f"{B}/library/{iid}", json={"license_expires": "2020-01-01"})
        r = await approve(env, project, account)
        assert r.json()["detail"]["code"] == "license_expired", r.text
        await _no(env, "POST", f"{P}/library-assets", "license_expired", json={"item_id": iid})
        assert await env.sql(
            "SELECT count(*) FROM audit.audit_events WHERE event_type = 'studio.library_changed'"
        ) == [(1,)]


async def test_brands_see_only_what_is_shared(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        make_folder(settings)
        make_folder(settings, brand="svskhd", folder="other", project="other")
        await grant(env, "a", caps=["view", "edit"])
        await grant(env, "b", "svskhd")
        await import_project(env, settings)
        await import_project(env, settings, "b", "svskhd", "other")
        iid = (await _keep(env, settings))["item_id"]
        other = f"{API}/svskhd"
        use: dict[str, Any] = {"json": {"item_id": iid}}
        assert (await env.get("b", f"{other}/library")).json()["total"] == 0
        for method, path, kw in (
            ("GET", f"{other}/library/{iid}", {}),
            ("GET", f"{other}/library/{iid}/content", {}),
            ("POST", f"{other}/projects/other/library-assets", use),
        ):
            await _no(env, method, path, "library_item_not_found", "b", **kw)
        share = {"json": {"shared": True}}
        await _no(env, "PATCH", f"{B}/library/{iid}", "capability_required", **share)
        await env.sql("DELETE FROM studio.brand_grants WHERE brand_id = 'motiondozze'")
        await grant(env, "a")
        await _ok(env, "PATCH", f"{B}/library/{iid}", **share)

        seen = (await env.get("b", f"{other}/library")).json()["items"][0]
        assert seen["own"] is False and seen["origin"] == {}
        assert (await env.get("b", seen["url"])).status_code == 200
        await _no(env, "PATCH", f"{other}/library/{iid}", "library_item_not_found", "b", **share)
        a = await _ok(env, "POST", f"{other}/projects/other/library-assets", who="b", **use)
        assert (await env.get("b", a["url"])).status_code == 200


async def test_an_animation_is_found_by_its_settings(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        d = make_folder(settings)
        (d / "muscle.blend").write_bytes(b"BLENDER")
        await grant(env, "a")
        await import_project(env, settings)
        body = {"path": "muscle.blend", "asset_id": "blend", "role": "source"}
        await _ok(env, "POST", f"{P}/assets", 202, json=body)
        await drain(worker(settings, env.maker))
        source = await _keep(env, settings, asset_id="blend", kind="blender", rights="own")
        recipe = {"seed": 3, "frames": [1, 90]}
        ask = {"json": {"recipe": {"frames": [1, 90], "seed": 3}}}
        assert (await _ok(env, "POST", f"{B}/library/lookup", **ask))["item"] is None
        made = await _keep(env, settings, kind="motion", source_id=source["item_id"], recipe=recipe)
        got = (await _ok(env, "POST", f"{B}/library/lookup", **ask))["item"]
        assert (got["id"], got["source_id"]) == (made["item_id"], source["item_id"])


async def test_a_scene_becomes_a_template_and_a_scene_again(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        t = example_timeline(BRAND, "reel-1")
        for c in t["clips"]:
            if c.get("assetId"):
                c["assetId"] = "cover"
        title = next(c for c in t["clips"] if c["id"] == "hook-title")
        title["parentId"] = "hook-picture"
        title["keyframes"] = [{"frame": 0, "prop": "y", "value": 80}]
        make_folder(settings, timeline=t)
        await grant(env, "a")
        await import_project(env, settings)
        body: dict[str, Any] = {
            "project_id": "reel-1", "revision": 1, "scene_id": "hook", "name": "Hook"
        }  # fmt: skip
        item = await _ok(env, "POST", f"{B}/library/templates", 201, json=body)
        assert item["slots"]["slot-1"]["type"] == "image" and item["url"] is None
        path = f"{P}/template-edits"
        use: dict[str, Any] = {"item_id": item["id"], "revision": 1, "index": 1}
        await _no(env, "POST", path, "slot_empty", json=use)
        await _no(env, "POST", path, "slot_type", json=use | {"assets": {"slot-1": "video"}})
        await _no(env, "POST", path, "unknown_slot", json=use | {"assets": {"slot-9": "cover"}})
        use["assets"] = {"slot-1": "cover2"}
        got = await _ok(env, "POST", path, json=use)
        assert [e["op"] for e in got["edits"]] == ["scene.add", "clip.add", "clip.add"]
        assert await env.sql("SELECT count(*) FROM studio.revisions") == [(1,)]
        for n in (1, 2):  # used twice: new ids each time
            got = await _ok(env, "POST", path, json=use | {"revision": n})
            send = {"base_revision": n, "edits": got["edits"]}
            out = await _ok(env, "POST", f"{P}/edits", json=send)
            assert out["changed_parts"][0] == f"scene:{got['scene_id']}"
        new = (await env.get("a", f"{P}/revisions/3")).json()["timeline"]
        assert [s["id"] for s in new["scenes"]] == [
            "hook", "tpl2-scene", "tpl1-scene", "explanation",
        ]  # fmt: skip
        mine = {c["id"]: c for c in new["clips"] if c["sceneId"] == "tpl1-scene"}
        assert mine["tpl1-clip1"]["assetId"] == "cover2"
        assert mine["tpl1-clip2"]["parentId"] == "tpl1-clip1"
        assert mine["tpl1-clip2"]["keyframes"] == title["keyframes"]
        await _no(env, "POST", f"{P}/library-assets", "is_template", json={"item_id": item["id"]})
