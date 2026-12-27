"""Phase 2 on PostgreSQL: new projects, the editor's patches, a Claude package, and the editor's 36
tool names, all through the API and the worker (docs/58-studio-phase2.md)."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.core.config import Settings
from app.studio import compositor
from app.studio.settings import set_studio_settings
from app.workers.studio import StudioWorker
from tests.studio_helpers import (
    API,
    BRAND,
    STUDIO,
    FakeTools,
    add_account,
    approve,
    drain,
    facts_file,
    grant,
    import_project,
    studio_root,
    worker,
)
from tests.test_finance_db import PASSWORD, Env, EnvFactory, make_env  # noqa: F401
from tests.test_studio_mcp import mcp

pytestmark = pytest.mark.db
FIXTURES = Path(__file__).parent / "fixtures" / "studio_phase2"
NEW = f"{API}/{BRAND}/projects"
P = f"{NEW}/reel-1"
SHAPE = {"kind": "rect", "fill": "#ff0000", "stroke": "#000000", "strokeWidth": 0, "w": 50, "h": 50}


@pytest.fixture(autouse=True)
def _studio() -> Any:
    set_studio_settings(STUDIO)
    yield
    set_studio_settings(None)


async def ok(env: Env, method: str, path: str, status: int = 200, **kw: Any) -> Any:
    r = await env.send("a", method, path, **kw)
    assert r.status_code == status, r.text
    return r.json() if r.content else None


async def refused(env: Env, status: int, code: str, method: str, path: str, **kw: Any) -> None:
    r = await env.send("a", method, path, **kw)
    assert (r.status_code, r.json()["detail"]["code"]) == (status, code), r.text


def two_scenes(blank: dict[str, Any], pid: str = "reel-1") -> dict[str, Any]:
    """The empty project with a second scene and shapes instead of text."""
    t = copy.deepcopy(blank) | {"id": pid}
    clip = {k: v for k, v in t["clips"][0].items() if k not in ("text", "style")}
    t["scenes"] = [{**t["scenes"][0], "id": f"s{i}", "name": f"S{i}"} for i in (1, 2)]
    t["clips"] = [
        {**clip, "id": f"c{i}", "sceneId": f"s{i}", "track": "shape", "trackId": "shape",
         "shape": SHAPE}
        for i in (1, 2)
    ]  # fmt: skip
    if not any(x["id"] == "shape" for x in t["tracks"]):
        t["tracks"].append({**t["tracks"][0], "id": "shape", "type": "shape", "name": "Shapes"})
    return t


async def two_scene_project(env: Env) -> dict[str, Any]:
    made = await ok(env, "POST", NEW, 201, json={"title": "Reel"})
    path = f"{NEW}/{made['project_id']}/revisions/1"
    t = two_scenes((await ok(env, "GET", path))["timeline"])
    await ok(env, "POST", NEW, 201, json={"timeline": t})
    return t


async def test_a_project_starts_without_a_folder(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    studio_root(settings)
    async with make_env() as env:
        await grant(env, "a")
        await grant(env, "b", brand="svskhd")
        body = {"title": "Leg day", "aspect": "4:5", "fps": 25, "brief": "Squats"}
        made = await ok(env, "POST", NEW, 201, json=body)
        rev = await ok(env, "GET", f"{NEW}/{made['project_id']}/revisions/1")
        t = rev["timeline"]
        assert (t["schema"], t["fps"], t["width"], t["height"]) == (5, 25, 1080, 1350)
        assert (t["name"], t["brief"], rev["timeline_validation"]) == (
            "Leg day",
            "Squats",
            "schema5",
        )

        # The browser's own first save: again is the same project, another content is not.
        t = two_scenes(t)
        assert (await ok(env, "POST", NEW, 201, json={"timeline": t}))["created"] is True
        assert (await ok(env, "POST", NEW, 200, json={"timeline": t}))["created"] is False
        other = {"timeline": {**t, "brief": "Something else"}}
        await refused(env, 409, "project_exists", "POST", NEW, json=other)
        for change, code in (
            ({"brandId": "svskhd", "id": "x-1"}, "identity_mismatch"),
            ({"schema": 4, "id": "x-1"}, None), ({"id": "a.b"}, "invalid_project_id"),
        ):  # fmt: skip
            r = await env.send("a", "POST", NEW, json={"timeline": {**t, **change}})
            assert r.status_code == 422, r.text
            assert code is None or r.json()["detail"]["code"] == code, r.text
        assert (await env.send("a", "POST", NEW, json={})).status_code == 422
        # Another brand's person sees nothing of it, and may use the same ID for their own.
        assert (await env.send("b", "GET", P)).status_code == 404
        assert (await env.send("b", "POST", NEW, json=body)).status_code == 404
        r = await env.send(
            "b", "POST", f"{API}/svskhd/projects", json={"timeline": {**t, "brandId": "svskhd"}}
        )
        assert r.status_code == 201, r.text


async def test_patches_through_the_api(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    studio_root(settings)
    async with make_env() as env:
        await grant(env, "a")
        await grant(env, "b", caps=["view"])
        await two_scene_project(env)
        split = [{"op": "split", "clipId": "c1", "frame": 30}]
        body = {"base_revision": 1, "patches": split}

        # Trying changes nothing, and needs no right to edit.
        r = await env.send("b", "POST", f"{P}/patches/preview", json=body)
        assert r.status_code == 200, r.text
        blue = [{"op": "update", "clipId": "c2", "value": {"shape": {**SHAPE, "fill": "#00f"}}}]
        seen = await ok(env, "POST", f"{P}/patches/preview",
                        json={"base_revision": 1, "patches": blue})  # fmt: skip
        assert (seen["changed_parts"], seen["kept_parts"]) == (["scene:s2"], ["scene:s1"])
        bad = {"base_revision": 1, "patches": [{"op": "delete", "clipId": "nope"}]}
        seen = await ok(env, "POST", f"{P}/patches/preview", json=bad)
        assert (seen["ok"], seen["problem_code"]) == (False, "patch_refused")
        assert (await ok(env, "GET", P))["current_revision"] == 1

        assert (await env.send("b", "POST", f"{P}/patches", json=body)).status_code == 403
        await refused(env, 422, "patch_out_of_scope", "POST", f"{P}/patches",
                      json={**body, "scope": {"clipId": "c2"}})  # fmt: skip
        out = await ok(env, "POST", f"{P}/patches", json=body)
        assert out["revision"]["number"] == 2 and len(out["new_clips"]) == 1
        assert out["new_scenes"] == []
        await refused(env, 409, "revision_conflict", "POST", f"{P}/patches", json=body)
        # All or none: the first of these two would have worked.
        both = [*blue, {"op": "delete", "clipId": "nope"}]
        await refused(env, 422, "patch_refused", "POST", f"{P}/patches",
                      json={"base_revision": 2, "patches": both})  # fmt: skip
        assert (await ok(env, "GET", P))["current_revision"] == 2


def package(settings: Settings, folder: str = "sample", brand: str = BRAND) -> Path:
    """The Phase 2 sample package as it lies on the server, with stand-in media."""
    doc = json.loads((FIXTURES / "claude-project.json").read_text()) | {"brandId": brand}
    d = studio_root(settings) / "projects" / brand / folder
    for s in doc["scenes"]:
        (d / s["clip"]).parent.mkdir(parents=True, exist_ok=True)
        (d / s["clip"]).write_bytes(facts_file(frames=90, seconds=3.0, n=s["id"]))
        (d / s["narration"]).parent.mkdir(parents=True, exist_ok=True)
        sound = {"kind": "audio", "codec": "pcm_s16le", "seconds": 3.0, "n": s["id"]}
        (d / s["narration"]).write_bytes(facts_file(**sound))
    (d / "final.mp4").write_bytes(facts_file(frames=270, seconds=9.0))
    (d / "cover.jpg").write_bytes(facts_file(kind="image", codec="mjpeg", frames=1))
    (d / "source").mkdir()
    (d / "source" / "scene.py").write_text("# nothing\n")
    (d / "claude-project.json").write_text(json.dumps(doc))
    return d


async def test_a_claude_package_is_imported_once(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    package(settings)
    async with make_env() as env:
        await grant(env, "a")
        await grant(env, "a", brand="svskhd")
        p = await import_project(env, settings, folder="sample")
        assert (p["title"], p["native"]) == ("Sample reel: brace first", True)
        assert p["caption"].startswith("Brace first, then squat.") and "#squat" in p["caption"]
        rev = await ok(env, "GET", f"{NEW}/{p['id']}/revisions/1")
        t = rev["timeline"]
        assert (t["schema"], len(t["scenes"]), t["hashtags"]) == (5, 3, "#MotionDozze #squat")
        assert t["scenes"][1]["meta"]["sources"][0]["url"] == "https://example.com/source"
        assert rev["cover_asset_id"] and t["origin"]["warnings"] == []
        # The finished video of the package is the export until something changes.
        plan = await ok(env, "GET", f"{NEW}/{p['id']}/revisions/1/render-plan")
        assert plan["mode"] == "original" and plan["export"]["role"] == "original_video"

        # The same folder again is the same project and the same revision.
        body = {"folder": "sample", "idempotency_key": "import-again"}
        await ok(env, "POST", f"{API}/{BRAND}/imports", 202, json=body)
        await drain(worker(settings, env.maker))
        assert await env.sql("SELECT count(*) FROM studio.projects") == [(1,)]
        assert (await ok(env, "GET", f"{NEW}/{p['id']}"))["current_revision"] == 1

        # A package of another brand is refused, whoever puts it there.
        d = package(settings, brand="svskhd")
        doc = json.loads((d / "claude-project.json").read_text()) | {"brandId": BRAND}
        (d / "claude-project.json").write_text(json.dumps(doc))
        job = await ok(env, "POST", f"{API}/svskhd/imports", 202, json=body)
        await drain(worker(settings, env.maker))
        job = await ok(env, "GET", f"{API}/svskhd/jobs/{job['id']}")
        assert job["status"] == "failed" and "another brand" in job["error"], job


# --- the editor's tool names ---------------------------------------------------------------------


class Editor:
    """An MCP client that checks every answer against the editor's own contract."""

    def __init__(self, server: mcp.Server) -> None:
        self.server, self.used = server, set[str]()

    async def __call__(self, tool: str, no: str | None = None, /, **args: Any) -> Any:
        name = f"studio_{tool}"
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": name, "arguments": {"brandId": BRAND, **args}}}  # fmt: skip
        r = await self.server.handle(message)
        assert r is not None and "result" in r, r
        text = r["result"]["content"][0]["text"]
        assert r["result"]["isError"] == (no is not None), (name, text)
        if no is not None:
            assert re.search(no, text), text
            return text
        out = json.loads(text)
        assert mcp.editor.problem(self.server.editor[name]["output"], out) is None, (name, out)
        self.used.add(name)
        return out


async def editor(env: Env, *allow: str, who: str = "a") -> Editor:
    t = httpx.ASGITransport(app=env.app)
    session = await mcp.login("https://test", f"{who}@spasta.online", PASSWORD, t)
    return Editor(mcp.Server(session, allow, transport=t, with_editor=True))


async def test_the_editors_tools_do_what_their_contract_says(
    make_env: EnvFactory, settings: Settings, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:  # fmt: skip
    drawn: list[int] = []

    def draw(st: Any, t: Any, index: int, out: Path, fps: Any, on_frame: Any) -> None:
        drawn.append(index)
        out.write_bytes(facts_file(frames=t["scenes"][index]["duration"], audio=None))

    monkeypatch.setattr(compositor, "draw", draw)
    on = STUDIO.model_copy(update={"STUDIO_COMPOSITOR_ENABLED": True})
    set_studio_settings(on)
    package(settings)
    async with make_env() as env:
        await grant(env, "a")
        w = StudioWorker(settings, on, env.maker, tools=FakeTools(settings))

        async def no_wait(_: float) -> None:  # the bridge waits for the import: work meanwhile
            await drain(w)

        monkeypatch.setattr(mcp.editor.asyncio, "sleep", no_wait)
        e = await editor(env, "edit")
        assert (await e("list_brands"))["brands"][0]["id"] == BRAND
        new = await e("create_project", name="Leg day", fps=30, aspect="9:16", brief="")
        assert await e(
            "create_project", "whole number", name="x", fps=29.97, aspect="9:16", brief=""
        )
        timeline = two_scenes(
            (await e("get_project", projectId=new["projectId"]))["project"], "reel-1"
        )
        await ok(env, "POST", NEW, 201, json={"timeline": timeline})
        p: dict[str, Any] = {"projectId": "reel-1"}
        assert {x["id"] for x in (await e("list_projects"))["projects"]} == {
            "reel-1", new["projectId"]
        }  # fmt: skip
        assert (await e("list_projects", kind="audio"))["projects"] == []
        n = 1

        async def edit(tool: str, /, **args: Any) -> Any:
            nonlocal n
            out = await e(tool, baseRevision=n, **p, **args)
            assert out["revision"] == n + 1
            n += 1
            return out

        # Rendering: the plan, the job, and only the changed scene after an edit.
        size = {"width": 1080, "height": 1920, "fps": 30, "format": "mp4-h264"}
        await e("render_project", "own size", **p, **{**size, "width": 720})
        await e("render_project", "H.264", **p, **{**size, "format": "webm"})
        await e("render_project", "frames per second", **p, **{**size, "fps": 60})
        job = await e("render_project", **p, **size)
        assert (await e("render_project", **p, **size))["jobId"] == job["jobId"]  # not twice
        assert (await e("get_job_status", jobId=job["jobId"]))["status"] == "queued"
        await drain(w)
        assert await e("get_job_status", jobId=job["jobId"]) == {"status": "done", "progress": 1}
        assert (await e("get_render_plan", **p))["kind"] == "exported"
        await e("render_project", "its video already", **p, **size)
        await edit("apply_effect", clipId="c2", effectId="blur", params={})
        impact = await e("get_render_impact", **p)
        assert (impact["changedSceneIds"], impact["cachedSceneIds"]) == (["s2"], ["s1"])
        plan = await e("get_render_plan", **p)
        assert (plan["kind"], plan["changedSceneIds"]) == ("render", ["s2"])

        # Clips and effects.
        clip = (await e("get_scene_context", sceneId="s2", **p))["clips"][0]
        fx = clip["effects"][0]["iid"]
        await edit("update_effect", clipId="c2", instanceId=fx, on=False)
        await e("update_effect", "no effect", baseRevision=n, clipId="c2", instanceId="zz", **p)
        await edit("add_keyframe", clipId="c1", property="x", frame=0, value=10, easing="linear")
        await edit("add_keyframe", clipId="c1", property="x", frame=0, value=20, easing="out")
        keys = (await e("get_scene_context", sceneId="s1", **p))["clips"][0]["keyframes"]
        assert keys == [{"frame": 0, "prop": "x", "value": 20, "easing": "out"}]
        added = await edit("add_clip", clip={**timeline["clips"][0], "id": "c3"})
        assert added["clipId"] == "c3" and added["invalidatedSceneIds"] == ["s1"]
        cut = await edit("split_clip", clipId="c3", frame=40)
        await edit("trim_clip", clipId=cut["newClipId"], edge="end", deltaFrames=-10)
        await edit("remove_clip", clipId="c3")

        # Scenes and time.
        await edit("update_scene", sceneId="s1", value={"name": "Hook"})
        between = await edit("create_scene", index=1, name="Middle", durationFrames=45)
        scenes = (await e("get_project", **p))["project"]["scenes"]
        assert [(s["name"], s["duration"]) for s in scenes] == [
            ("Hook", 90), ("Middle", 45), ("S2", 90)
        ]  # fmt: skip
        assert scenes[1]["id"] == between["sceneId"]
        last = await edit("create_scene", index=99, name="End", durationFrames=30)
        scenes = (await e("get_project", **p))["project"]["scenes"]
        assert scenes[-1]["id"] == last["sceneId"] and len(scenes) == 4
        await edit("delete_scene", sceneId=between["sceneId"])
        await edit("delete_scene", sceneId=last["sceneId"])
        await e("delete_scene", "no scene", baseRevision=n, sceneId="zz", **p)
        await edit("insert_frames", atFrame=10, frames=15, mode="gap")
        await edit("remove_frames", fromFrame=10, toFrame=25)
        scenes = (await e("get_project", **p))["project"]["scenes"]
        assert [(s["id"], s["duration"]) for s in scenes] == [("s1", 90), ("s2", 90)]

        # Patches: tried, then applied; outside their scope or on an old revision not at all.
        patch = [{"op": "delete", "clipId": "c2"}]
        seen = await e("preview_patch", patches=patch, **p)
        assert seen == {"invalidatedSceneIds": ["s2"], "audioRemix": False, "problems": []}
        bad = [{"op": "delete", "clipId": "zz"}]
        assert (await e("preview_patch", patches=bad, **p))["problems"]
        await e("apply_patch", "patch_out_of_scope", baseRevision=n, scope={"sceneId": "s1"},
                patches=patch, **p)  # fmt: skip
        await e("apply_patch", "revision_conflict", baseRevision=1, scope={}, patches=patch, **p)
        await edit("apply_patch", scope={"sceneId": "s2"}, patches=patch)

        # A package on the server, then one of its files in place of another.
        ref = f"spasta://projects/{BRAND}/sample"
        for wrong in ("spasta://projects/svskhd/sample", "spasta://projects/../sample"):
            await e("import_claude_project", "folder of this brand", manifestRef=wrong,
                    manifestVersion=1, idempotencyKey="import-01")  # fmt: skip
        got = await e("import_claude_project", manifestRef=ref, manifestVersion=1,
                      idempotencyKey="any words, and spaces")  # fmt: skip
        assert got["revision"] == 1 and got["warnings"] == []
        again = await e("import_claude_project", manifestRef=ref, manifestVersion=1,
                        idempotencyKey="another key")  # fmt: skip
        assert again == got
        there: dict[str, Any] = {"projectId": got["projectId"]}
        clips = [c for c in (await e("get_project", **there))["project"]["clips"]
                 if c["track"] == "video"]  # fmt: skip
        await e("replace_asset", baseRevision=1, clipId=clips[0]["id"],
                assetId=clips[1]["assetId"], **there)  # fmt: skip
        assert (await e("list_assets"))["assets"] == []

        # Every name of the contract was either used here or is refused with a reason.
        assert e.used == set(mcp.editor.TOOLS)
        assert e.used | set(mcp.editor.NOT_OFFERED) == set(mcp.editor.contracts())
        assert await env.sql("SELECT count(*) FROM ai.usage") == [(0,)]


async def test_the_editors_tools_keep_rights_and_brands_apart(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    studio_root(settings)
    async with make_env() as env:
        await grant(env, "a")
        await grant(env, "b", caps=["view"])
        await two_scene_project(env)
        looks = await editor(env, "edit", who="b")
        p: dict[str, Any] = {"projectId": "reel-1"}
        assert (await looks("get_project", **p))["revision"] == 1
        await looks("remove_clip", "403", baseRevision=1, clipId="c1", **p)
        await looks("list_projects", "404", brandId="svskhd")
        assert (await ok(env, "GET", P))["current_revision"] == 1


async def test_a_patch_ends_the_approval(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    package(settings)
    async with make_env() as env:
        await grant(env, "a")
        p = await import_project(env, settings, folder="sample")
        r = await approve(env, p, await add_account(env))
        assert r.status_code == 201, r.text
        first = (await ok(env, "GET", f"{NEW}/{p['id']}/revisions/1"))["timeline"]["scenes"][0]
        patch = {"op": "update", "sceneId": first["id"], "value": {"name": "New name"}}
        await ok(env, "POST", f"{NEW}/{p['id']}/patches",
                 json={"base_revision": 1, "patches": [patch]})  # fmt: skip
        (a,) = await ok(env, "GET", f"{NEW}/{p['id']}/approvals")
        assert a["status"] == "invalidated"
