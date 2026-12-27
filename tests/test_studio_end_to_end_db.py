"""The whole way of a video, asked for through the MCP bridge: brief, editable project, edit,
export, checks, a person's approval, queue, post, numbers, backup, archive.

Real: the API, PostgreSQL, the worker, the creative runner's process handling and the bridge.
Stand-ins: the `claude` program, FFmpeg, Studio's drawing and the platforms."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.core.config import Settings
from app.services.app_settings import Cipher
from app.studio import backup, compositor, creative, insights, renders
from app.studio.platforms.base import Http
from app.studio.settings import set_studio_settings
from app.workers import studio as ws
from tests.studio_helpers import API, BRAND, FakeTools, drain, facts_file, grant, studio_root
from tests.studio_platforms import FakePlatforms
from tests.test_finance_db import PASSWORD, Env, EnvFactory, make_env  # noqa: F401
from tests.test_studio_creative_db import PROJECT, work
from tests.test_studio_insights_db import CORE
from tests.test_studio_mcp import mcp
from tests.test_studio_publishing_db import KEY, STUDIO, _studio, account, step  # noqa: F401

pytestmark = pytest.mark.db
SOUND = {"picture.txt": "", "sound.txt": "lavfi.r128.I=-14.0\nlavfi.r128.true_peak=-1.5\n"}


class Claude:
    """An MCP client: calls tools, and expects them to work unless told otherwise."""

    def __init__(self, server: mcp.Server) -> None:
        self.server = server

    async def __call__(self, name: str, refused: str | None = None, **args: Any) -> Any:
        r = await self.server.handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": {"brand": BRAND, **args}},
        })  # fmt: skip
        assert r is not None and "result" in r, r
        text = r["result"]["content"][0]["text"]
        assert r["result"]["isError"] == (refused is not None), text
        if refused is not None:
            assert refused in text
            return text
        return json.loads(text)


async def bridge(env: Env, *allow: str, who: str = "a") -> Claude:
    t = httpx.ASGITransport(app=env.app)
    session = await mcp.login("https://test", f"{who}@spasta.online", PASSWORD, t)
    return Claude(mcp.Server(session, allow, transport=t))


async def test_from_the_brief_to_the_archive(
    make_env: EnvFactory, settings: Settings,  # noqa: F811
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    vault = tmp_path / "other-disk"
    vault.mkdir()
    (vault / backup.MARKER).touch()
    monkeypatch.setattr(backup, "same_disk", lambda a, b: False)
    monkeypatch.setattr(creative, "POLL_S", 0.05)
    drawn: list[int] = []

    def draw(st: Any, t: Any, index: int, out: Path, fps: Any, on_frame: Any) -> None:
        drawn.append(index)
        out.write_bytes(facts_file(frames=t["scenes"][index]["duration"], audio=None, says=SOUND))

    monkeypatch.setattr(compositor, "draw", draw)
    on = STUDIO.model_copy(update={
        "STUDIO_CREATIVE_ENABLED": True, "STUDIO_CREATIVE_BRAND_BUDGET_USD": Decimal(10),
        "STUDIO_CREATIVE_TOTAL_BUDGET_USD": Decimal(12), "STUDIO_COMPOSITOR_ENABLED": True,
        "STUDIO_RETENTION_ENABLED": True, "STUDIO_BACKUP_DIR": str(vault),
        "STUDIO_BACKUP_MIN_FREE_GB": 0, "STUDIO_BACKUP_MB_PER_S": 1000,
    })  # fmt: skip
    set_studio_settings(on)
    studio_root(settings)
    fake = FakePlatforms()
    async with make_env() as env:
        await grant(env, "a")
        acc = await account(env)
        slots = [{"platform": "instagram", "weekday": d, "time": "18:30"} for d in range(7)]
        r = await env.send("a", "PUT", f"{API}/{BRAND}/slots", json={"slots": slots})
        assert r.status_code == 200, r.text
        claude = await bridge(env, "edit", "spend", "schedule")
        w = ws.StudioWorker(
            settings, on, env.maker, tools=FakeTools(settings), transport=fake.transport
        )

        # 1. The brief becomes a project with separate scenes. This is the only paid step.
        ask = {"kind": "project", "instructions": "A reel about protein timing.",
               "reason": "New reel", "max_usd": 3, "idempotency_key": "creative-1"}  # fmt: skip
        started = await claude("start_creative_job", **ask)
        await work(env, settings, tmp_path / "bin", PROJECT)
        job = await claude("get_job", job_id=started["job"]["id"])
        assert job["status"] == "succeeded", job
        pid = job["result"]["project_id"]
        outline = await claude("get_outline", project_id=pid, number=1)
        assert [s["id"] for s in outline["scenes"]] == ["hook", "explanation"]

        # 2. An edit without AI, then an export that Studio draws itself.
        ops = [{"op": "clip.set", "id": f"{s}-title", "changes": {"text": f"{s} text"}}
               for s in ("hook", "explanation")]  # fmt: skip
        edit = await claude("apply_edits", project_id=pid, base_revision=1, edits=ops)
        assert edit["changed_parts"] == ["scene:hook", "scene:explanation"]
        await claude("apply_edits", "revision_conflict", project_id=pid, base_revision=1, edits=ops)
        export = {"project_id": pid, "revision": 2, "idempotency_key": "render-0001"}
        # Without the project's font nothing is drawn: another font would look different.
        await claude("export_video", "parts_missing", **export)
        plan = await claude("get_render_plan", project_id=pid, number=2)
        assert plan["parts"][0]["unsupported"] == ["font:Geist-700"]
        monkeypatch.setattr(renders, "text_problem", lambda fonts, clip: None)
        await claude("export_video", **export)
        await drain(w)
        plan = await claude("get_render_plan", project_id=pid, number=2)
        assert plan["export"]["media"]["frames"] == 900 and drawn == [0, 1]
        # A change to one scene draws only that scene again.
        ops = [{"op": "clip.set", "id": "hook-title", "changes": {"text": "Better hook"}}]
        await claude("apply_edits", project_id=pid, base_revision=2, edits=ops)
        await claude("export_video", project_id=pid, revision=3, idempotency_key="render-0002")
        await drain(w)
        assert drawn == [0, 1, 0]

        # 3. Checks, and a person who looks and approves: in Studio, not through the bridge.
        checks = await claude("get_checks", project_id=pid, number=3)
        assert checks["status"] in ("pass", "warn") and checks["for_a_person"]
        queue = {"project_id": pid, "account_ids": [str(acc)], "idempotency_key": "queue-0001"}
        nobody = "00000000-0000-4000-8000-000000000000"
        await claude("queue_approved_post", "approval", approval_id=nobody, **queue)
        ask = {"revision": 3, "destinations": [{"account_id": str(acc), "post_type": "reel"}]}
        approvals = f"{API}/{BRAND}/projects/{pid}/approvals"
        r = await env.send("a", "POST", approvals, json=ask)
        assert r.json()["detail"]["code"] == "render_required"  # the export has to be named
        ask["video_asset_id"] = checks["asset_id"]
        r = await env.send("a", "POST", approvals, json=ask)
        assert r.status_code == 201, r.text
        (seen,) = await claude("list_approvals", project_id=pid)
        assert seen["id"] == r.json()["id"]

        # 4. The queue, and the post exactly once.
        (post,) = await claude("queue_approved_post", approval_id=seen["id"], **queue)
        assert [p["id"] for p in await claude(
            "queue_approved_post", approval_id=seen["id"], **queue)] == [post["id"]]  # fmt: skip
        await env.sql("UPDATE studio.publications SET publish_at = now()")
        for _ in range(8):
            await step(env, w)
        (posted,) = await claude("list_posts")
        assert posted["status"] == "published", posted
        assert len(fake.posts) == 1

        # 5. Its numbers.
        fake.numbers = CORE
        await env.sql(
            "UPDATE studio.publications SET published_at = now() - interval '7 days', "
            "insights_next_at = now()"
        )
        await insights.pull(env.maker, on, Cipher(KEY), Http(fake.transport), 60)
        numbers = await claude("get_performance")
        assert (numbers["posts_total"], numbers["posts_known"]) == (1, 1)

        # 6. A tested copy and the archive: again a person's work, as it moves or deletes files.
        for n, action in enumerate(("copy", "test")):
            ask = {"action": action, "idempotency_key": f"backup-{n}"}
            r = await env.send("a", "POST", f"{API}/{BRAND}/backup", json=ask)
            assert r.status_code == 202, r.text
            await drain(w)
        copies = await claude("get_backup")
        assert copies["files"] == copies["copied_files"] > 0 and copies["last_restore_test_at"]
        r = await env.send("a", "POST", f"{API}/{BRAND}/projects/{pid}/media/archive",
                           json={"idempotency_key": "archive-1"})  # fmt: skip
        assert r.status_code == 202, r.text
        await drain(w)
        job = await claude("get_job", job_id=r.json()["id"])
        assert job["status"] == "succeeded" and job["result"]["moved"], job

        # The whole way cost what the one creative job cost.
        assert await env.sql("SELECT count(*), sum(cost_usd) FROM ai.usage") == [
            (1, Decimal("0.42"))
        ]


async def test_the_bridge_can_do_no_more_than_its_person(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        await grant(env, "a", caps=["view"])
        claude = await bridge(env, "edit", "spend", "schedule")
        await claude("import_folder", "403", folder="reel-1", idempotency_key="import-01")
        stranger = await bridge(env, who="b")
        await stranger("list_projects", "404")
        t = httpx.ASGITransport(app=env.app)
        with pytest.raises(mcp.SetupError):
            await mcp.login("https://test", "a@spasta.online", "wrong", t)
        # After signing out the session is worth nothing.
        await mcp._logout(claude.server.session, t)
        await claude("list_projects", "login ended")
