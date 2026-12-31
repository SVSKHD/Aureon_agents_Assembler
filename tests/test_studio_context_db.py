"""What a project knows about itself and the tasks of AI agents (docs/59), through the API."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest

from app.core.config import Settings
from app.studio.settings import set_studio_settings
from tests.studio_helpers import (
    API,
    BRAND,
    STUDIO,
    grant,
    import_project,
    make_folder,
    timeline_v4,
)
from tests.test_finance_db import Env, EnvFactory, make_env  # noqa: F401

pytestmark = pytest.mark.db
P = f"{API}/{BRAND}/projects/reel-1"


@pytest.fixture(autouse=True)
def _studio() -> Any:
    set_studio_settings(STUDIO)
    yield
    set_studio_settings(None)


async def ready(env: Env, settings: Settings, scenes: int = 2) -> None:
    line = timeline_v4()
    line["scenes"] = [{"id": f"s{i + 1}", "duration": 60} for i in range(scenes)]
    line["clips"][1]["sceneId"] = "s2"
    make_folder(settings, timeline=line)
    await grant(env, "a")
    await grant(env, "b", caps=["view"])
    await import_project(env, settings)


async def by_task(env: Env, task: str, url: str, body: Any) -> Any:
    """A request as the MCP server sends it for a task."""
    return await env.clients["a"].post(
        url, json=body, headers={"x-csrf-token": env.csrf["a"], "X-Studio-Task": task}
    )


def edit(base: int, clip: str, words: str, **more: Any) -> dict[str, Any]:
    change = {"op": "clip.set", "id": clip, "changes": {"text": words}}
    return {"base_revision": base, "edits": [change], **more}


async def test_sections_are_patched_versioned_and_checked(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        await ready(env, settings)
        empty = (await env.get("b", f"{P}/context")).json()
        assert (empty["available"], empty["revision"], len(empty["scenes"])) == ([], 1, 2)
        source = {"title": "Study", "url": "https://example.org/1", "finding": "More volume"}
        first = {"base_version": 0, "changes": {"sources": {"a": source, "b": source}}}
        url = f"{P}/context/research"
        assert (await env.send("b", "PUT", url, json=first)).status_code == 403
        r = await env.send("a", "PUT", url, json=first)
        assert (r.status_code, r.json()["version"], r.json()["created"]) == (200, 1, True), r.text
        assert (await env.send("a", "PUT", url, json=first)).json()["detail"]["code"] == (
            "context_conflict"
        )
        # One source goes, the other gets a year; nothing else has to be sent.
        patch = {"base_version": 1, "changes": {"sources": {"b": None, "a": {"year": 2024}}}}
        r = await env.send("a", "PUT", url, json=patch)
        assert r.json()["body"] == {"sources": {"a": {**source, "year": 2024}}}, r.text
        same = {"base_version": 2, "changes": {"sources": {"a": {"year": 2024}}}}
        r = await env.send("a", "PUT", url, json=same)
        assert (r.json()["version"], r.json()["created"]) == (2, False)
        for bad in (
            {"sources": {"a": {"url": "javascript:alert(1)"}}},
            {"unknown": 1},
            {"more": {"x": "y" * 100_001}},
            {"more": {"x": "a\x00b"}},
        ):
            r = await env.send("a", "PUT", url, json={"base_version": 2, "changes": bad})
            assert r.status_code in (413, 422), r.text
        r = await env.get("b", f"{url}/versions")
        assert [v["version"] for v in r.json()] == [2, 1]
        got = (await env.get("b", f"{P}/context?sections=research&sections=brief")).json()
        assert [s["section"] for s in got["sections"]] == ["research"]
        assert got["available"][0]["version"] == 2 and got["available"][0]["bytes"] > 50
        # It is no part of what is published: no new revision.
        assert got["revision"] == 1


async def test_a_brand_has_its_own_rules_and_no_other_sees_them(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        await ready(env, settings)
        body = {"base_version": 0, "changes": {"allowed": ["original instrumental"]}}
        r = await env.send("a", "PUT", f"{API}/{BRAND}/context/music", json=body)
        assert r.status_code == 200, r.text
        assert (await env.get("a", f"{API}/svskhd/context")).status_code == 404
        await grant(env, "a", brand="svskhd")
        assert (await env.get("a", f"{API}/svskhd/context")).json() == []
        got = (await env.get("b", f"{P}/context?brand_sections=music")).json()
        assert got["brand_sections"][0]["body"] == {"allowed": ["original instrumental"]}


async def test_a_task_works_pauses_and_is_taken_up_by_a_later_session(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        await ready(env, settings)
        ask = {
            "agent": "Claude Code", "goal": "A stronger hook", "scene_ids": ["s1"],
            "steps": [{"id": "hook", "title": "Hook", "scene_id": "s1"}],
        }  # fmt: skip
        assert (await env.send("b", "POST", f"{P}/tasks", json=ask)).status_code == 403
        r = await env.send("a", "POST", f"{P}/tasks", json=ask)
        assert r.status_code == 201, r.text
        task = r.json()
        assert task["usage"]["input_tokens"] is None  # unknown is not 0
        again = await env.send("a", "POST", f"{P}/tasks", json=ask)
        assert (again.status_code, again.json()["id"]) == (200, task["id"])
        me, t = task["id"], f"{P}/tasks/{task['id']}"

        # Its own scene, with the wish kept; another scene is refused and changes nothing.
        mine = edit(1, "c0", "Stop scrolling", correction="Make the hook stronger", note="New hook")
        r = await by_task(env, me, f"{P}/edits", mine)
        assert (r.status_code, r.json()["revision"]["task_id"]) == (200, task["id"]), r.text
        r = await by_task(env, me, f"{P}/edits", edit(2, "c1", "No"))
        assert r.json()["detail"]["code"] == "task_out_of_scope", r.text
        for op in (
            {"op": "scene.move", "id": "s2", "index": 0},
            {"op": "timeline.set", "changes": {"name": "Other"}},
            {"op": "clip.set", "id": "c0", "changes": {"sceneId": "s2"}},
            {"op": "clip.remove", "id": "c1"},
        ):
            r = await by_task(env, me, f"{P}/edits", {"base_revision": 2, "edits": [op]})
            assert r.json()["detail"]["code"] == "task_out_of_scope", (op, r.text)

        # A person works meanwhile; the agent's next report tells it.
        r = await env.send("a", "POST", f"{P}/edits", json=edit(2, "c1", "By hand"))
        assert (r.status_code, r.json()["revision"]["task_id"]) == (200, None)
        said = {
            "steps": [{"id": "hook", "title": "Hook", "state": "done"}],
            "checkpoint": {"next": "check the captions"},
            "usage": {"input_tokens": 1000, "output_tokens": 50},
        }
        news = (await env.send("a", "POST", f"{t}/report", json=said)).json()
        assert (news["go_on"], news["current_revision"]) == (True, 3)
        assert [o["number"] for o in news["by_others"]] == [3]
        assert (await env.send("a", "POST", f"{t}/report", json={})).json()["by_others"] == []

        # Paused by a person: no edit, no going on, until it is let go.
        assert (await env.send("a", "POST", f"{t}/pause")).json()["status"] == "paused"
        for path, body in ((f"{P}/edits", edit(3, "c0", "x")), (f"{t}/continue", None)):
            r = await by_task(env, me, path, body)
            assert r.json()["detail"]["code"] == "task_paused", r.text
        assert (await env.send("a", "POST", f"{t}/report", json={})).json()["go_on"] is False
        # Nor any way round it: ending it, another goal, leaving the task out, or another route.
        wish = {"request": "x", "how": "agent"}
        for path, body in (
            (f"{t}/end", {"status": "done"}), (f"{P}/tasks", {"agent": "Codex", "goal": "Other"}),
        ):  # fmt: skip
            r = await env.send("a", "POST", path, json=body)
            assert r.json()["detail"]["code"] == "task_paused", (path, r.text)
        for head in ({"X-Studio-Agent": "1"}, {"X-Studio-Task": me}):
            for method, path, body in (
                ("POST", f"{P}/edits", edit(3, "c0", "x")), ("POST", f"{P}/corrections", wish),
                ("POST", f"{P}/motions", {"name": "x", "html": "x"}),
                ("PUT", f"{P}/assets/video/words", {"language": "en", "words": []}),
            ):  # fmt: skip
                h = {"x-csrf-token": env.csrf["a"], **head}
                r = await env.clients["a"].request(method, path, json=body, headers=h)
                assert r.json()["detail"]["code"] == "task_paused", (path, r.text)
        head = {"x-csrf-token": env.csrf["a"], "X-Studio-Agent": "1"}
        r = await env.send("a", "POST", f"{P}/corrections/{uuid.uuid4()}", json={"state": "open"})
        assert r.status_code == 404  # a person: only not found
        r = await env.clients["a"].post(
            f"{API}/{BRAND}/creative", json={"project_id": "reel-1", "kind": "edit"}, headers=head
        )  # named in the body
        assert r.json()["detail"]["code"] == "task_paused", r.text
        # The person goes on as before.
        assert (await env.send("a", "POST", f"{P}/corrections", json=wish)).status_code == 201
        assert (await env.send("a", "POST", f"{t}/resume")).json()["status"] == "working"

        # A new session starts from the checkpoint, and its tokens are added to the first one's.
        ctx = (await env.get("b", f"{P}/context?scene_id=s1")).json()
        assert ctx["tasks"][0]["checkpoint"] == {"next": "check the captions"}
        assert [c["text"] for c in ctx["clips"]] == ["Stop scrolling"]
        assert ctx["corrections"][1]["request"] == "Make the hook stronger"
        assert (ctx["corrections"][1]["how"], ctx["corrections"][1]["revision"]) == ("agent", 2)
        news = (await env.send("a", "POST", f"{t}/continue")).json()
        assert (news["task"]["sessions"], news["go_on"]) == (2, True)
        more = {"usage": {"input_tokens": 200, "cost_usd": 0.01}}
        news = (await env.send("a", "POST", f"{t}/report", json=more)).json()
        assert news["task"]["usage"] == {
            "input_tokens": 1200, "output_tokens": 50, "cache_read_tokens": None,
            "cache_write_tokens": None, "cost_usd": 0.01,
        }  # fmt: skip
        done = {"status": "done", "result": "Hook changed"}
        assert (await env.send("a", "POST", f"{t}/end", json=done)).json()["edits"] == 1
        r = await by_task(env, me, f"{P}/edits", edit(3, "c0", "x"))
        assert r.json()["detail"]["code"] == "task_ended"
        assert (await env.send("a", "POST", f"{t}/cancel")).status_code == 409


async def test_large_sums_and_odd_characters_break_nothing(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        await ready(env, settings)
        r = await env.send("a", "POST", f"{P}/tasks", json={"agent": "A", "goal": "g"})
        t = f"{P}/tasks/{r.json()['id']}"
        most = {"usage": {"input_tokens": 10**12, "cost_usd": 100_000}}
        assert (await env.send("a", "POST", f"{t}/report", json=most)).status_code == 200
        await env.send("a", "POST", f"{t}/continue")
        r = await env.send("a", "POST", f"{t}/report", json=most)
        assert r.json()["task"]["usage"]["input_tokens"] == 2 * 10**12, r.text
        half = '{"checkpoint": {"a": "\\ud800"}}'
        head = {"x-csrf-token": env.csrf["a"], "Content-Type": "application/json"}
        r = await env.clients["a"].post(f"{t}/report", content=half, headers=head)
        assert r.status_code == 422, r.text
        assert (await env.send("a", "POST", f"{t}/cancel")).status_code == 200
        r = await by_task(env, t.rsplit("/", 1)[1], f"{P}/edits", edit(1, "c0", "x"))
        assert "Ask them" in r.json()["detail"]["message"]


async def test_a_task_of_one_project_is_nothing_for_another(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        await ready(env, settings)
        r = await env.send("a", "POST", f"{API}/{BRAND}/projects", json={"title": "Two"})
        two = r.json()["project_id"]
        r = await env.send("a", "POST", f"{P}/tasks", json={"agent": "Codex", "goal": "g"})
        body = {"base_revision": 1, "edits": [{"op": "timeline.set", "changes": {"name": "T"}}]}
        r = await by_task(env, r.json()["id"], f"{API}/{BRAND}/projects/{two}/edits", body)
        assert r.json()["detail"]["code"] == "task_not_found", r.text


async def test_corrections_are_kept_and_can_be_taken_back(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        await ready(env, settings)
        url = f"{P}/corrections"
        body = {"request": "Captions lower", "how": "rule", "scene_id": "s1", "revision": 1}
        r = await env.send("a", "POST", url, json=body)
        assert r.status_code == 201, r.text
        r = await env.send("a", "POST", f"{url}/{r.json()['id']}", json={"state": "taken_back"})
        assert r.json()["state"] == "taken_back"
        assert (await env.send("a", "POST", url, json={**body, "revision": 9})).status_code == 404
        assert len((await env.get("b", f"{url}?scene_id=s1")).json()) == 1
        assert (await env.get("b", f"{url}?scene_id=s2")).json() == []


async def test_a_new_task_knows_nothing_it_was_not_told(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        await ready(env, settings)
        await env.send("a", "POST", f"{P}/tasks", json={"agent": "Codex", "goal": "g"})
        rows = await env.sql("SELECT usage, steps, scene_ids FROM studio.agent_tasks")
        assert json.dumps([list(r) for r in rows]) == "[[{}, [], null]]"
