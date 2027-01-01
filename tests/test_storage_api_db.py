"""/api/v1/storage against the test database, with the real host agent on temporary folders."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from app.storage_settings import StorageSettings, storage_settings
from tests.test_finance_db import PASSWORD, Env, EnvFactory, make_env  # noqa: F401
from tests.test_storage_agent_unit import put, sa

pytestmark = pytest.mark.db
S = "/api/v1/storage"


@pytest.fixture
def agent(tmp_path: Path) -> Any:
    ssd, hdd = tmp_path / "ssd", tmp_path / "hdd"
    put(ssd / "reel/out/a.mp4", os.urandom(4000))
    put(hdd / "gen/clip.mp4", bytes(range(200)) * 10)
    put(hdd / "gen/note.md", b"<script>alert(1)</script>")
    put(hdd / "gen/pic.svg", b"<svg onload='alert(1)'/>")
    put(hdd / "db/base.mp4")
    root = {"service": "Gen", "policy": "manage", "min_bytes": 1}
    a = sa.Agent({
        "state_dir": str(hdd / "sm"), "disks": {"ssd": str(ssd), "hdd": str(hdd)},
        "require_two_disks": False, "inventory_dir": str(hdd / "inventory"),
        "request_uids": [os.getuid()],
        "hdd_keep_gb": 0, "copy_mb_per_s": 1000,
        "trash_dirs": {"ssd": str(ssd / "trash"), "hdd": str(hdd / "sm/trash")},
        "roots": [
            {**root, "id": "reel", "path": str(ssd / "reel"), "disk": "ssd"},
            {**root, "id": "gen", "path": str(hdd / "gen"), "disk": "hdd"},
            {**root, "id": "db", "path": str(hdd / "db"), "disk": "hdd", "policy": "protected"},
        ],
    })  # fmt: skip
    a.setup()
    a.refresh()
    return a


def use(env: Env, a: Any) -> None:
    cfg = StorageSettings(STORAGE_MANAGER_DIR=a.base, STORAGE_PREVIEW_ROOT=a.disks["hdd"])
    env.app.dependency_overrides[storage_settings] = lambda: cfg


async def ids(env: Env) -> dict[str, dict[str, Any]]:
    r = await env.get("admin", f"{S}/items")
    assert r.status_code == 200, r.text
    return {i["name"]: i for i in r.json()["items"]}


async def test_admin_only_and_csrf(make_env: EnvFactory, agent: Any) -> None:  # noqa: F811
    async with make_env() as env:
        use(env, agent)
        for path in ("overview", "items", "duplicates", "trash", "operations"):
            assert (await env.get("a", f"{S}/{path}")).status_code == 403
        body = {"action": "trash", "ids": ["0" * 24]}
        assert (await env.send("a", "POST", f"{S}/plans", json=body)).status_code == 403
        r = await env.clients["admin"].post(f"{S}/plans", json=body)  # no CSRF header
        assert r.status_code == 403
        env.clients["b"].cookies.clear()
        assert (await env.get("b", f"{S}/overview")).status_code == 401


async def test_overview_and_filters(make_env: EnvFactory, agent: Any) -> None:  # noqa: F811
    async with make_env() as env:
        use(env, agent)
        o = (await env.get("admin", f"{S}/overview")).json()
        assert o["agent"]["state"] == "ok" and {d["id"] for d in o["disks"]} == {"ssd", "hdd"}
        s = os.statvfs(agent.disks["ssd"])
        assert o["disks"][0]["total_bytes"] == s.f_blocks * s.f_frsize
        r = (await env.get("admin", f"{S}/items?disk=ssd&state=eligible&category=videos")).json()
        assert [i["name"] for i in r["items"]] == ["a.mp4"] and r["total_bytes"] == 4000
        r = (await env.get("admin", f"{S}/items?sort=name&order=asc&limit=2&offset=1")).json()
        assert [i["name"] for i in r["items"]] == ["base.mp4", "clip.mp4"] and r["total"] == 5
        assert "mtime_ns" not in r["items"][0]


async def test_preview(make_env: EnvFactory, agent: Any, tmp_path: Path) -> None:  # noqa: F811
    async with make_env() as env:
        use(env, agent)
        n = await ids(env)

        def url(name: str) -> str:
            return f"{S}/items/{n[name]['id']}/preview"

        r = await env.get("admin", url("clip.mp4"), headers={"range": "bytes=10-19"})
        assert r.status_code == 206 and r.content == bytes(range(10, 20))
        assert r.headers["content-range"] == "bytes 10-19/2000"
        assert (await env.get("admin", url("clip.mp4"))).content == bytes(range(200)) * 10
        r = await env.get("admin", url("clip.mp4"), headers={"range": "bytes=9999-"})
        assert r.status_code == 416
        r = await env.get("admin", url("note.md"))  # never rendered as HTML
        assert r.headers["content-type"].startswith("text/plain")
        assert "sandbox" in r.headers["content-security-policy"]
        assert (await env.get("admin", url("pic.svg"))).status_code == 409
        assert (await env.get("admin", url("a.mp4"))).status_code == 409  # on the SSD
        assert (await env.get("a", url("clip.mp4"))).status_code == 403
        assert (await env.get("admin", f"{S}/items/{'0' * 24}/preview")).status_code == 404
        gen = Path(agent.disks["hdd"]) / "gen"
        put(tmp_path / "private/clip.mp4", b"secret")
        gen.rename(tmp_path / "old")
        gen.symlink_to(tmp_path / "private")  # swapped for a link after the scan
        assert (await env.get("admin", url("clip.mp4"))).status_code == 409


async def test_plan_confirm_execute_audit(make_env: EnvFactory, agent: Any) -> None:  # noqa: F811
    async with make_env() as env:
        use(env, agent)
        n = await ids(env)
        body = {"action": "trash", "ids": [n["clip.mp4"]["id"], n["base.mp4"]["id"]]}
        p = (await env.send("admin", "POST", f"{S}/plans", json=body)).json()
        assert (p["ok_count"], p["blocked_count"], p["reversible"]) == (1, 1, True)
        assert p["affected_services"] == ["Gen"] and p["estimated_bytes"] == 0
        run = f"{S}/plans/{p['plan_id']}/execute"
        assert (
            await env.send("admin", "POST", run, json={"password": PASSWORD})
        ).status_code == 422
        r = await env.send("admin", "POST", run, json={"password": "wrong", "confirm": True})
        assert r.status_code == 403 and r.json()["detail"]["code"] == "reauth_failed"
        assert not list(agent.inbox.glob("*"))
        ok = {"password": PASSWORD, "confirm": True}
        r = await env.send("admin", "POST", run, json=ok)
        assert r.status_code == 202 and r.json()["state"] == "queued"
        op = f"{S}/operations/{r.json()['id']}"
        assert (await env.get("admin", op)).json()["state"] == "queued"
        assert (await env.send("admin", "POST", run, json=ok)).status_code == 404  # runs once
        agent.poll()
        done = (await env.get("admin", op)).json()
        assert done["state"] == "done" and [i["name"] for i in done["items"]] == ["clip.mp4"]
        t = (await env.get("admin", f"{S}/trash")).json()["items"]
        assert [i["name"] for i in t] == ["clip.mp4"] and t[0][
            "deleted_by"
        ] == "admin@spasta.online"
        body = {"action": "restore", "ids": [t[0]["id"]]}
        p = (await env.send("admin", "POST", f"{S}/plans", json=body)).json()
        await env.send("admin", "POST", f"{S}/plans/{p['plan_id']}/execute", json=ok)
        agent.poll()
        assert (Path(agent.disks["hdd"]) / "gen/clip.mp4").exists()
        ops = (await env.get("admin", f"{S}/operations")).json()["items"]
        assert [o["action"] for o in ops] == ["restore", "trash"]
        rows = await env.sql(
            "SELECT event_type FROM audit.audit_events"
            " WHERE event_type LIKE 'storage_%' ORDER BY id"
        )
        assert [r[0] for r in rows] == [
            "storage_execute_refused", "storage_trash", "storage_restore",
        ]  # fmt: skip


async def test_blocked_plan_config_and_missing_agent(
    make_env: EnvFactory, agent: Any,  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        use(env, agent)
        n = await ids(env)
        ok = {"password": PASSWORD, "confirm": True}
        body = {"action": "trash", "ids": [n["base.mp4"]["id"]]}
        p = (await env.send("admin", "POST", f"{S}/plans", json=body)).json()
        r = await env.send("admin", "POST", f"{S}/plans/{p['plan_id']}/execute", json=ok)
        assert r.status_code == 409
        c = {"warn_percent": 70, "critical_percent": 85, "retention_days": 14}
        assert (await env.send("admin", "PUT", f"{S}/config", json=c)).json() == c
        agent.poll()
        assert (await env.get("admin", f"{S}/overview")).json()["config"] == c
        bad = {**c, "critical_percent": 70}
        assert (await env.send("admin", "PUT", f"{S}/config", json=bad)).status_code == 422
        (agent.state / "overview.json").unlink()
        assert (await env.get("admin", f"{S}/overview")).json()["agent"]["state"] == "missing"
        assert (await env.send("admin", "PUT", f"{S}/config", json=c)).status_code == 503


async def test_folders_and_ssd_preview(make_env: EnvFactory, agent: Any) -> None:  # noqa: F811
    agent.listen()
    agent.serve_previews()
    async with make_env() as env:
        use(env, agent)
        assert (await env.get("a", f"{S}/folders")).status_code == 403
        top = (await env.get("admin", f"{S}/folders")).json()
        assert {f["root"] for f in top["folders"]} == {"reel", "gen", "db"} and not top["items"]
        d = (await env.get("admin", f"{S}/folders?root=reel")).json()
        assert [f["folder"] for f in d["folders"]] == ["out"] and d["total"] == 0
        d = (await env.get("admin", f"{S}/folders?root=reel&path=out")).json()
        assert [i["name"] for i in d["items"]] == ["a.mp4"] and d["current"]["files"] == 1
        assert d["label"] == "reel"
        for bad in ("root=reel&path=../gen", "root=nope", "root=reel&path=/etc"):
            assert (await env.get("admin", f"{S}/folders?{bad}")).status_code == 404
        r = await env.get("admin", f"{S}/items/{d['items'][0]['id']}/preview")
        want = (Path(agent.disks["ssd"]) / "reel/out/a.mp4").read_bytes()
        assert r.status_code == 200 and r.content == want
        agent.cfg["request_uids"] = [os.getuid() + 1]  # any other account gets nothing
        r = await env.get("admin", f"{S}/items/{d['items'][0]['id']}/preview")
        assert r.status_code == 409
