"""Studio's MCP bridge without a server: the protocol, the tools and the session file."""

from __future__ import annotations

import json
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import studio_mcp as mcp  # noqa: E402

SESSION = {"url": "https://studio.test", "cookie": "s=1", "csrf": "c"}
CONTRACT = json.loads(mcp.CONTRACT.read_text())
# Changes that the bridge leaves to a person in Studio. A new route has to be put here or in TOOLS.
LEFT_OUT = {
    "POST /brands/{brand}/accounts/connect", "POST /brands/{brand}/accounts/connect/complete",
    "POST /brands/{brand}/accounts/{account_id}/check",
    "POST /brands/{brand}/accounts/{account_id}/disconnect", "POST /brands/{brand}/backup",
    "POST /brands/{brand}/content-rules", "DELETE /brands/{brand}/content-rules/{rule_id}",
    "PUT /brands/{brand}/content-rules/{rule_id}", "DELETE /brands/{brand}/grants/{user_id}",
    "PUT /brands/{brand}/grants/{user_id}", "POST /brands/{brand}/library",
    "POST /brands/{brand}/library/lookup", "POST /brands/{brand}/library/templates",
    "PATCH /brands/{brand}/library/{item_id}", "POST /brands/{brand}/media/recheck",
    "POST /brands/{brand}/projects/{project_id}/approvals",
    "DELETE /brands/{brand}/projects/{project_id}/approvals/{approval_id}",
    "POST /brands/{brand}/projects/{project_id}/archive",
    "POST /brands/{brand}/projects/{project_id}/assets",
    "POST /brands/{brand}/projects/{project_id}/campaign-version",
    "PUT /brands/{brand}/projects/{project_id}/media",
    "POST /brands/{brand}/projects/{project_id}/media/archive",
    "POST /brands/{brand}/projects/{project_id}/media/restore",
    "PUT /brands/{brand}/projects/{project_id}/narration",
    "POST /brands/{brand}/projects/{project_id}/overviews",
    "POST /brands/{brand}/projects/{project_id}/parts",
    "POST /brands/{brand}/projects/{project_id}/proxies",
    "POST /brands/{brand}/projects/{project_id}/restore",
    "POST /brands/{brand}/projects/{project_id}/changes",
    "POST /brands/{brand}/projects/{project_id}/revisions",
    # A person decides whether an agent goes on.
    "POST /brands/{brand}/projects/{project_id}/tasks/{task_id}/pause",
    "POST /brands/{brand}/projects/{project_id}/tasks/{task_id}/resume",
    "POST /brands/{brand}/projects/{project_id}/tasks/{task_id}/cancel",
    "POST /brands/{brand}/projects/{project_id}/uploads",
    "DELETE /brands/{brand}/projects/{project_id}/uploads/{upload_id}",
    "PUT /brands/{brand}/projects/{project_id}/uploads/{upload_id}",
    "POST /brands/{brand}/projects/{project_id}/uploads/{upload_id}/complete",
    "POST /brands/{brand}/projects/{project_id}/versions",
    "POST /brands/{brand}/publications/{publication_id}/resolve",
    "POST /brands/{brand}/results/refresh",
    "PUT /brands/{brand}/retention", "PUT /brands/{brand}/slots", "PUT /brands/{brand}/voice",
}  # fmt: skip


def server(*allow: str, answer: Any = None) -> tuple[mcp.Server, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handle(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        if isinstance(answer, Exception):
            raise answer
        return answer or httpx.Response(200, json={"ok": True})

    return mcp.Server(SESSION, allow, transport=httpx.MockTransport(handle)), seen


async def ask(s: mcp.Server, method: str, **params: Any) -> Any:
    out = await s.handle({"jsonrpc": "2.0", "id": 7, "method": method, "params": params})
    assert out is not None and out["id"] == 7
    return out.get("result", out.get("error"))


async def call(s: mcp.Server, name: str, **args: Any) -> tuple[bool, str]:
    r = await ask(s, "tools/call", name=name, arguments=args)
    return not r["isError"], r["content"][0]["text"]


def test_every_changing_route_is_offered_or_left_out_on_purpose() -> None:
    changing = {
        f"{method.upper()} {path.removeprefix(mcp.API)}"
        for path, methods in CONTRACT["paths"].items()
        for method in methods
        if method != "get"
    }
    offered = {f"{t.method.upper()} {t.path}" for t in mcp.TOOLS.values() if t.method != "get"}
    assert offered | LEFT_OUT == changing and not offered & LEFT_OUT
    for name, t in mcp.TOOLS.items():
        need = CONTRACT["paths"][mcp.API + t.path][t.method]["x-permission"]
        # Never approving, connecting or administering, whatever is allowed.
        assert need in {"view": ("view", "signed-in"), "edit": ("edit",), "spend": ("edit",),
                        "schedule": ("publish",)}[t.level], name  # fmt: skip
        assert ("COSTS MONEY" in t.about) == (t.level == "spend"), name


def test_only_reading_unless_more_is_allowed() -> None:
    s, _ = server()
    assert {t.level for t in s.tools.values()} == {"view"}
    s, _ = server("edit")
    assert {t.level for t in s.tools.values()} == {"view", "edit"}
    with pytest.raises(mcp.SetupError):
        server("approve")


async def test_a_tool_that_is_not_allowed_cannot_be_called() -> None:
    s, seen = server()
    r = await ask(s, "tools/call", name="start_creative_job", arguments={"brand": "svskhd"})
    assert r["code"] == -32602 and "--allow spend" in r["message"]
    assert (await ask(s, "tools/call", name="approve"))["code"] == -32602 and seen == []


async def test_both_kinds_of_clients_are_served() -> None:
    s, _ = server()
    old = await ask(s, "initialize", protocolVersion="2025-06-18", capabilities={})
    assert (old["protocolVersion"], old["serverInfo"]["name"]) == ("2025-06-18", "spasta-studio")
    assert (await ask(s, "initialize", protocolVersion="1999"))["protocolVersion"] == "2025-11-25"
    assert await s.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientCapabilities": {}}  # fmt: skip
    new = await ask(s, "server/discover", _meta=meta)
    assert new["supportedVersions"] == ["2026-07-28"] and new["resultType"] == "complete"
    listed = await ask(s, "tools/list", _meta=meta)
    assert listed["cacheScope"] == "private" and listed["ttlMs"] > 0
    bad = await ask(
        s, "tools/list", _meta={"io.modelcontextprotocol/protocolVersion": "2030-01-01"}
    )
    assert bad["code"] == -32022 and bad["data"]["supported"] == ["2026-07-28"]
    assert (await ask(s, "resources/list"))["code"] == -32601
    assert (await s.handle(["x"]))["error"]["code"] == -32600  # type: ignore[index]


async def test_inputs_come_from_the_contract() -> None:
    s, _ = server("edit", "spend", "schedule")
    tools = {t["name"]: t for t in (await ask(s, "tools/list"))["tools"]}
    assert len(tools) == len(mcp.TOOLS) + 2  # add_narration and add_file are several requests
    edits = tools["apply_edits"]["inputSchema"]
    assert {"brand", "project_id", "base_revision", "edits"} == set(edits["required"])
    assert "SetClip" in edits["$defs"]
    text = json.dumps(list(tools.values()))
    assert "#/components" not in text
    for t in tools.values():
        defs = t["inputSchema"].get("$defs", {})
        for ref in mcp.re.findall(r'#/\$defs/([^"]+)"', json.dumps(t)):
            assert ref in defs, (t["name"], ref)
    assert tools["get_project"]["annotations"]["readOnlyHint"] is True
    assert tools["queue_approved_post"]["annotations"]["openWorldHint"] is True


async def test_a_call_is_the_api_request_of_this_person() -> None:
    s, seen = server("edit")
    ok, text = await call(s, "get_clips", brand="svskhd", project_id="a/../b", number=2,
                          without_scene=True, limit=5)  # fmt: skip
    r = seen[-1]
    assert ok and json.loads(text) == {"ok": True}
    assert r.url.raw_path.startswith(
        b"/api/v1/studio/brands/svskhd/projects/a%2F..%2Fb/revisions/2"
    )
    assert dict(r.url.params) == {"without_scene": "true", "limit": "5"}
    assert (r.headers["cookie"], r.headers["x-csrf-token"]) == ("s=1", "c")
    await call(s, "apply_edits", brand="svskhd", project_id="p", base_revision=1, edits=[])
    assert json.loads(seen[-1].content) == {"base_revision": 1, "edits": []}
    n = len(seen)
    assert await call(s, "get_project", brand="svskhd", project_id="..") == (
        False, "Invalid project_id.",
    )  # fmt: skip
    assert (await call(s, "get_project", brand="svskhd"))[1] == "Missing argument: project_id"
    assert (await call(s, "list_brands", admin=True))[1] == "Unknown argument: admin"
    assert len(seen) == n


async def test_edits_belong_to_the_task_that_was_begun() -> None:
    task = "0b8f4c1e-6f8a-4a55-9a44-5f0f2f7f1a11"
    s, seen = server("edit", answer=httpx.Response(200, json={"id": task}))
    at = {"brand": "svskhd", "project_id": "p"}
    edit = {**at, "base_revision": 1, "edits": []}
    await call(s, "apply_edits", **edit)
    assert "x-studio-task" not in seen[-1].headers
    assert seen[-1].headers["x-studio-agent"] == "1"  # no person did it
    assert (await call(s, "begin_task", **at, agent="Codex", goal="g"))[0]
    await call(s, "apply_edits", **edit)
    assert seen[-1].headers["x-studio-task"] == task
    await call(s, "apply_edits", **{**edit, "project_id": "other"})
    assert "x-studio-task" not in seen[-1].headers
    await call(s, "end_task", **at, task_id=task, status="done")
    await call(s, "apply_edits", **edit)
    assert "x-studio-task" not in seen[-1].headers
    await call(s, "continue_task", **at, task_id=task)
    await call(s, "apply_edits", **edit)
    assert seen[-1].headers["x-studio-task"] == task
    pay, sent = server("spend", answer=httpx.Response(200, json={"id": task}))
    pay.tasks[("svskhd", "p")] = task  # the project stands in the body of this one
    names = {k: "x" for k in pay.specs["start_creative_job"].schema["required"]}
    await call(pay, "start_creative_job", **{**names, "brand": "svskhd", "project_id": "p"})
    assert sent[-1].headers["x-studio-task"] == task


async def test_a_connection_for_one_project_reaches_no_other() -> None:
    seen: list[httpx.Request] = []

    def handle(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        return httpx.Response(200, json=[])

    with pytest.raises(mcp.SetupError):
        mcp.Server(SESSION, project="p")
    s = mcp.Server(
        SESSION, ["edit"], transport=httpx.MockTransport(handle), brand="svskhd", project="p",
    )  # fmt: skip
    edit = {"brand": "svskhd", "project_id": "p", "base_revision": 1, "edits": []}
    assert (await call(s, "apply_edits", **edit))[0]
    n = len(seen)
    for name, args in (
        ("apply_edits", {**edit, "project_id": "q"}), ("apply_edits", {**edit, "brand": "b2"}),
        ("get_project", {"brand": "svskhd", "project_id": "q"}),
        ("create_project", {"brand": "svskhd", "title": "T"}),
        ("update_brand_context", {"brand": "svskhd", "section": "music", "base_version": 0,
                                  "changes": {}}),
    ):  # fmt: skip
        ok, text = await call(s, name, **args)
        assert not ok and "This connection" in text, (name, text)
    assert len(seen) == n
    assert (await call(s, "search_library", brand="svskhd"))[0]


async def test_the_editors_names_keep_to_the_project_and_the_task_too() -> None:
    task = "0b8f4c1e-6f8a-4a55-9a44-5f0f2f7f1a11"
    seen: list[httpx.Request] = []
    clips = {"timeline": {"clips": [{"id": "c", "start": 0}], "scenes": []}}
    new = {"revision": {"number": 2}, "changed_parts": [], "id": task, **clips}

    def handle(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        return httpx.Response(200, json=new)

    s = mcp.Server(
        SESSION, ["edit"], transport=httpx.MockTransport(handle), brand="svskhd", project="p",
        with_editor=True,
    )  # fmt: skip
    cut = {"brandId": "svskhd", "projectId": "p", "baseRevision": 1, "clipId": "c"}
    for args in ({**cut, "brandId": "other"}, {**cut, "projectId": "q"}):
        ok, text = await call(s, "studio_remove_clip", **args)
        assert not ok and "This connection" in text, text
    ok, text = await call(s, "studio_list_projects", brandId="other")
    assert not ok and "This connection" in text
    assert not seen
    assert (await call(s, "begin_task", brand="svskhd", project_id="p", agent="A", goal="g"))[0]
    assert (await call(s, "studio_remove_clip", **cut))[0]
    sent = seen[-1]
    assert sent.url.path.endswith("/brands/svskhd/projects/p/patches")
    assert (sent.headers["x-studio-task"], sent.headers["x-studio-agent"]) == (task, "1")


async def test_problems_are_told_without_secrets() -> None:
    refused = httpx.Response(409, json={"detail": {"code": "budget_exceeded", "message": "No."}})
    s, _ = server(answer=refused)
    ok, text = await call(s, "list_brands")
    assert not ok and "budget_exceeded" in text
    s, _ = server(answer=httpx.Response(401))
    assert "login ended" in (await call(s, "list_brands"))[1]
    s, _ = server("edit", answer=httpx.ReadTimeout("x"))
    lost = await call(s, "cancel_job", brand="svskhd", job_id="1")
    assert "may have been carried out" in lost[1]
    s, _ = server(answer=httpx.Response(200, text="x" * (mcp.MAX_ANSWER + 1)))
    assert "too long" in (await call(s, "list_brands"))[1]


def test_the_session_is_private_and_never_sent_in_the_clear(tmp_path: Path) -> None:
    path = tmp_path / "d" / "session.json"
    mcp.store(SESSION, path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and mcp.load(path) == SESSION
    path.chmod(0o644)
    with pytest.raises(mcp.SetupError, match="Others can read"):
        mcp.load(path)
    for url in ("http://studio.example.com", "ftp://x", "https://a:b@x", "nothing"):
        with pytest.raises(mcp.SetupError):
            mcp.safe_url(url)
    assert mcp.safe_url("http://127.0.0.1:8000/") == "http://127.0.0.1:8000"


async def test_a_refused_logout_is_not_called_a_logout() -> None:
    for status, fine in ((204, True), (401, True), (403, False)):
        t = httpx.MockTransport(lambda r, s=status: httpx.Response(s))
        if fine:
            await mcp._logout(SESSION, t)
        else:
            with pytest.raises(mcp.SetupError, match="not ended"):
                await mcp._logout(SESSION, t)


def test_the_real_program_speaks_one_message_per_line(tmp_path: Path) -> None:
    path = tmp_path / "session.json"
    mcp.store({**SESSION, "url": "http://127.0.0.1:9"}, path)  # nothing listens there
    lines = [
        '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}',
        '{"jsonrpc":"2.0","method":"notifications/initialized"}', "not json",
        '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"list_brands"}}',
    ]  # fmt: skip
    r = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "studio_mcp.py"), "serve"],
        input="\n".join(lines) + "\n", capture_output=True, text=True, timeout=30,
        env={"STUDIO_MCP_SESSION": str(path)}, check=False,
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    first, broken, last = (json.loads(x) for x in r.stdout.splitlines())
    assert first["result"]["protocolVersion"] == "2025-11-25"
    assert broken["error"]["code"] == -32700
    assert "cannot be reached" in last["result"]["content"][0]["text"]


async def test_the_editors_names_are_offered_only_when_asked_for() -> None:
    every = mcp.editor.contracts()
    assert len(every) == 36
    offered, refused = set(mcp.editor.TOOLS), set(mcp.editor.NOT_OFFERED)
    assert offered | refused == set(every) and not offered & refused
    assert not offered & set(mcp.TOOLS)
    plain, _ = server("edit")
    names = {t["name"] for t in (await ask(plain, "tools/list"))["tools"]}
    own = {n for n, t in mcp.TOOLS.items() if t.level in ("view", "edit")}
    assert names == own | {mcp.ADD_NARRATION, mcp.ADD_FILE}

    def with_editor(*allow: str) -> mcp.Server:
        return mcp.Server(
            SESSION, allow, with_editor=True,
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[])),
        )  # fmt: skip

    s = with_editor("edit")
    listed = {t["name"]: t for t in (await ask(s, "tools/list"))["tools"]}
    assert set(listed) == names | offered
    for n in offered:  # the editor's own inputs, unchanged; reading is what it calls reading
        assert listed[n]["inputSchema"] == every[n]["input"]
        assert listed[n]["annotations"]["readOnlyHint"] == (every[n]["access"] == "read"), n
    only_view = {t["name"] for t in (await ask(with_editor(), "tools/list"))["tools"]}
    assert only_view & offered == {n for n in offered if every[n]["access"] == "read"}
    for n in refused:
        r = await ask(s, "tools/call", name=n, arguments={})
        assert r["code"] == -32602 and mcp.editor.NOT_OFFERED[n] in r["message"]
    r = await ask(with_editor(), "tools/call", name="studio_remove_clip", arguments={})
    assert "--allow edit" in r["message"]
    for args, why in (
        ({}, "brandId is missing"), ({"brandId": "a b"}, "does not match"),
        ({"brandId": "x", "kind": "film"}, "one of"), ({"brandId": "x", "y": 1}, "y is unknown"),
    ):  # fmt: skip
        assert why in (await call(s, "studio_list_projects", **args))[1]


@pytest.mark.parametrize(
    ("schema", "good", "bad"),
    [
        ({"type": "integer", "minimum": 1}, 1, (0, True, 1.5, "1")),
        ({"type": "array", "prefixItems": [{"type": "integer"}], "minItems": 1}, [1], ([], ["x"])),
        ({"anyOf": [{"type": "number"}, {"type": "null"}]}, None, ("x",)),
        ({"type": "object", "properties": {"a": {"const": 1}}}, {"a": 1}, ({"a": 2},)),
    ],
)
def test_the_contracts_rules_are_checked(schema: Any, good: Any, bad: tuple[Any, ...]) -> None:
    assert mcp.editor.problem(schema, good) is None
    assert all(mcp.editor.problem(schema, b) for b in bad)


async def test_narration_is_sent_in_pieces_and_only_as_a_sound_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp, "JOB_POLL_S", 0)
    seen: list[httpx.Request] = []

    def handle(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        path = r.url.path
        if path.endswith("/uploads"):
            return httpx.Response(201, json={"id": "u1", "offset": 0, "max_piece_bytes": 1048576})
        if path.endswith("/complete"):
            return httpx.Response(202, json={"id": "j1", "status": "queued"})
        if "/jobs/" in path:
            return httpx.Response(
                200, json={"id": "j1", "status": "succeeded", "result": {"asset_id": "up-u1"}}
            )
        return httpx.Response(200, json={"asset_id": "up-u1"})

    s = mcp.Server(SESSION, ["edit"], transport=httpx.MockTransport(handle))
    sound = tmp_path / "line one.mp3"
    sound.write_bytes(b"ID3" + b"x" * 1048576)
    args = {
        "brand": "svskhd", "project_id": "p", "license": "AI Awaaz",
        "segment": {"id": "s1", "text": "Hello"},
    }  # fmt: skip
    ok, text = await call(s, "add_narration", file=str(sound), **args)
    assert ok, text
    assert [r.method for r in seen] == ["POST", "PUT", "PUT", "POST", "GET", "PUT"]
    begin = json.loads(seen[0].content)
    assert (begin["filename"], begin["role"], begin["bytes"]) == (
        "line_one.mp3", "narration", 1048579,
    )  # fmt: skip
    assert [r.url.params["offset"] for r in seen[1:3]] == ["0", "1048576"]
    assert json.loads(seen[-1].content) == {"asset_id": "up-u1", "segment": args["segment"]}

    n = len(seen)
    other, link = tmp_path / "id_rsa.mp3", tmp_path / "link.mp3"
    other.write_bytes(b"-----BEGIN PRIVATE KEY-----")
    link.symlink_to(sound)
    for path in (other, link, tmp_path / "x.txt", tmp_path, Path("line one.mp3")):
        assert not (await call(s, "add_narration", file=str(path), **args))[0]
    assert "missing" in (await call(s, "add_narration", file=str(sound), brand="svskhd"))[1]
    assert len(seen) == n

    # A rendered shot goes the same way, without a segment.
    shot, note = tmp_path / "shot.mp4", tmp_path / "note.mp4"
    shot.write_bytes(b"\0\0\0\x20ftypisom" + b"x" * 100)
    note.write_bytes(b"a private note")
    where = {"brand": "svskhd", "project_id": "p", "license": "own", "role": "scene"}
    ok, text = await call(s, "add_file", file=str(shot), **where)
    assert ok and json.loads(text) == {"asset_id": "up-u1"}
    assert [r.method for r in seen[n:]] == ["POST", "PUT", "POST", "GET"]
    assert json.loads(seen[n].content)["role"] == "scene"
    n = len(seen)
    assert "no picture" in (await call(s, "add_file", file=str(note), **where))[1]
    assert not (await call(s, "add_file", file=str(shot), **{**where, "role": "narration"}))[0]
    assert len(seen) == n
    s = mcp.Server(SESSION, [], transport=httpx.MockTransport(handle))
    r = await ask(s, "tools/call", name="add_narration", arguments={})
    assert "--allow edit" in r["message"]


def test_the_list_of_tools_is_the_frozen_one() -> None:
    frozen = json.loads((ROOT / "docs" / "mcp-studio.json").read_text())
    assert frozen == json.loads(json.dumps(mcp.listing())), "run scripts/export_studio_openapi.py"
