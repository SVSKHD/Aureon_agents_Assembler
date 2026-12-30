"""Creative jobs on PostgreSQL: money, isolation, recovery and imports. The runner is the real one
with a stand-in for the `claude` program (docs/54-studio.md)."""

from __future__ import annotations

import asyncio
import json
import uuid
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.ai.gateway import BudgetRefused
from app.core.config import Settings
from app.studio import creative
from app.studio.creative import project_id_of
from app.studio.settings import set_studio_settings
from app.studio.spool import Spool
from app.workers.studio import LANES
from app.workers.studio_creative import Runner
from tests.creative_stub import ENVELOPE, seen, stub
from tests.studio_helpers import (
    API,
    BRAND,
    STUDIO,
    drain,
    facts_file,
    grant,
    import_project,
    make_folder,
    studio_root,
    timeline_v4,
    worker,
)
from tests.test_finance_db import Env, EnvFactory, make_env  # noqa: F401

pytestmark = pytest.mark.db
ON = STUDIO.model_copy(
    update={
        "STUDIO_CREATIVE_ENABLED": True,
        "STUDIO_CREATIVE_BRAND_BUDGET_USD": Decimal(10),
        "STUDIO_CREATIVE_TOTAL_BUDGET_USD": Decimal(12),
        "STUDIO_TEXT_BUDGET_USD": Decimal(1),
    }
)
LANE = next(x for x in LANES if x.name == "creative")
C = f"{API}/{BRAND}/creative"
# What Claude writes for a new project; the ids come from context.json.
PROJECT = f"""
ctx = json.loads(pathlib.Path('context.json').read_text())
(out / 'reel.mp4').write_bytes({facts_file()!r})
(out / 'cover.jpg').write_bytes({facts_file(kind="image", codec="mjpeg")!r})
(out / 'hook.mp4').write_bytes({facts_file(frames=450, seconds=15, audio=None, n=1)!r})
(out / 'explanation.mp4').write_bytes({facts_file(frames=450, seconds=15, audio=None, n=2)!r})
(out / 'project.json').write_text(pathlib.Path('project.example.json').read_text())
(out / 'manifest.json').write_text(json.dumps(dict(version=1, brand_id=ctx['brand'],
    project_id=ctx['project_id'], title='New reel', caption='From the brief',
    native_project='project.json', assets=[
        dict(id='video', path='reel.mp4', role='original_video'),
        dict(id='cover', path='cover.jpg', role='cover'),
        dict(id='hook-asset', path='hook.mp4', role='scene'),
        dict(id='explanation-asset', path='explanation.mp4', role='scene')])))
"""


@pytest.fixture(autouse=True)
def _studio(monkeypatch: pytest.MonkeyPatch) -> Any:
    set_studio_settings(ON)
    monkeypatch.setattr(creative, "POLL_S", 0.05)
    yield
    set_studio_settings(None)


def ask(key: str = "creative-1", **kw: Any) -> dict[str, Any]:
    return {"kind": "project", "instructions": "A reel about protein timing.",
            "reason": "New reel for next week", "max_usd": "3", "idempotency_key": key,
            **kw}  # fmt: skip


async def start(env: Env, status: int = 202, brand: str = BRAND, **kw: Any) -> Any:
    r = await env.send("a", "POST", f"{API}/{brand}/creative", json=ask(**kw))
    assert r.status_code == status, r.text
    return r.json()


def spool_of(settings: Settings) -> Spool:
    return Spool(studio_root(settings) / "creative")


async def submitted(spool: Spool) -> None:
    for _ in range(200):
        if spool.waiting():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("nothing reached the spool")


async def work(
    env: Env, settings: Settings, bin_dir: Path, body: str = "", envelope: Any = None
) -> None:
    """The Studio worker and the runner, side by side, for one job."""
    runner = Runner(spool_of(settings), {"PATH": "/usr/bin:/bin"}, stub(bin_dir, body, envelope))
    job = asyncio.create_task(worker(settings, env.maker, studio=ON).run_once(LANE))
    while not job.done():
        await asyncio.to_thread(runner.once)
        await asyncio.sleep(0.05)
    assert await job


async def job_of(env: Env, started: Any, brand: str = BRAND) -> Any:
    return (await env.get("a", f"{API}/{brand}/jobs/{started['job']['id']}")).json()


async def last_run(env: Env) -> Any:
    return (await env.get("a", f"{C}/runs")).json()[0]


async def test_a_new_project_and_its_cost(
    make_env: EnvFactory, settings: Settings, tmp_path: Path  # noqa: F811
) -> None:  # fmt: skip
    studio_root(settings)
    async with make_env() as env:
        await grant(env, "a")
        s = await start(env)
        assert s["run"]["state"] == "reserved"
        status = (await env.get("a", C)).json()
        assert (status["brand_used_usd"], status["available_usd"]) == ("3.0000", "5")
        await work(env, settings, tmp_path / "bin", PROJECT)
        job = await job_of(env, s)
        assert job["status"] == "succeeded", job
        pid = job["result"]["project_id"]
        p = (await env.get("a", f"{API}/{BRAND}/projects/{pid}")).json()
        assert p["title"] == "New reel"
        revision = (await env.get("a", f"{API}/{BRAND}/projects/{pid}/revisions/1")).json()
        assert revision["timeline"]["schema"] == 5
        assert len(revision["timeline"]["scenes"]) == 2
        assert revision["timeline"]["clips"][0]["assetId"] == "hook-asset"
        run = await last_run(env)
        assert (run["outcome"], run["cost_usd"], run["output_tokens"]) == ("ok", "0.420000", 20)
        assert run["reason"] == "New reel for next week"
        # The unused rest of the reservation is free again, and Aureon's ledger has the run too.
        assert (await env.get("a", C)).json()["brand_used_usd"] == "0.420000"
        assert await env.sql("SELECT agent, provider, cost_usd, cost_known FROM ai.usage") == [
            ("studio:project", "claude_cli", Decimal("0.42"), True)
        ]
        # The same request again is the same job, not a second bill.
        assert (await start(env))["job"]["id"] == s["job"]["id"]
        assert await env.sql("SELECT count(*) FROM studio.creative_runs") == [(1,)]


async def test_flattened_creative_output_is_refused_and_preserved(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    tmp_path: Path,
) -> None:
    studio_root(settings)
    async with make_env() as env:
        await grant(env, "a")
        s = await start(env)
        flattened = (
            PROJECT
            + """
p = out / 'manifest.json'
m = json.loads(p.read_text())
m['native_project'] = None
p.write_text(json.dumps(m))
"""
        )
        await work(env, settings, tmp_path / "bin", flattened)
        job = await job_of(env, s)
        assert (job["status"], job["error_code"]) == ("failed", "creative_delivery_invalid")
        pid = project_id_of(uuid.UUID(s["run"]["id"]))
        assert (studio_root(settings) / "projects" / BRAND / pid / "reel.mp4").is_file()
        assert await env.sql("SELECT count(*) FROM studio.projects") == [(0,)]
        assert (await last_run(env))["cost_usd"] == "0.420000"
        assert not await worker(settings, env.maker, studio=ON).run_once(LANE)


async def test_money_is_reserved_before_anything_starts(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    studio_root(settings)
    async with make_env() as env:
        await grant(env, "a")
        await grant(env, "a", brand="svskhd")
        rs = await asyncio.gather(
            *(env.send("a", "POST", C, json=ask(f"creative-{i}", max_usd="4")) for i in range(4))
        )
        assert sorted(r.status_code for r in rs) == [202, 202, 409, 409]  # 4 + 4 of 10
        assert {r.json()["detail"]["code"] for r in rs if r.status_code == 409} == {
            "budget_exceeded"
        }
        # Another brand has its own budget, within the common one: 8 of 12 are taken.
        r = await start(env, 409, brand="svskhd", key="creative-s", max_usd="5")
        assert r["detail"]["code"] == "budget_exceeded"
        await start(env, 202, brand="svskhd", key="creative-t", max_usd="4")
        # Cancelling a job that has not begun gives its money back.
        first = next(r.json() for r in rs if r.status_code == 202)
        await env.send("a", "POST", f"{API}/{BRAND}/jobs/{first['job']['id']}/cancel")
        assert (await env.get("a", C)).json()["brand_used_usd"] == "4.0000"

        for wrong, code in (
            ({"max_usd": "6"}, "limit_too_high"),
            ({"max_turns": 81}, "limit_too_high"),
            ({"model": "other"}, "model_not_allowed"),
            ({"project_id": "x"}, "invalid_request"),
        ):
            r = await start(env, 422, key="creative-w", **wrong)
            assert r["detail"]["code"] == code
        set_studio_settings(STUDIO)
        r = await start(env, 409, key="creative-off")
        assert r["detail"]["code"] == "creative_disabled"


async def test_only_missing_scenes_are_made(
    make_env: EnvFactory, settings: Settings, tmp_path: Path  # noqa: F811
) -> None:  # fmt: skip
    t = timeline_v4()
    t["scenes"] = [{"id": "s1", "duration": 60}, {"id": "s2", "duration": 90}]
    t["clips"][1]["sceneId"] = "s2"
    d = make_folder(settings, timeline=t)
    (d / "reel.mp4").write_bytes(facts_file())
    async with make_env() as env:
        await grant(env, "a")
        await import_project(env, settings)
        project = f"{API}/{BRAND}/projects/reel-1"
        r = await env.send("a", "POST", f"{project}/edits", json={
            "base_revision": 1,
            "edits": [{"op": "clip.set", "id": "c0", "changes": {"text": "New line"}}],
        })  # fmt: skip
        assert r.status_code == 200, r.text
        make = """
ctx = json.loads(pathlib.Path('context.json').read_text())
rows = []
for i, p in enumerate(ctx['parts']):
    f = dict(kind='video', width=1080, height=1920, codec='h264', fps='30', frames=p['frames'],
             constantRate=True, squarePixels=True, seconds=p['frames'] / 30, audio=None, n=i)
    (out / f'{i}.mp4').write_text('{"facts": ' + json.dumps(f)[0:] + '}')
    rows.append(dict(path=f'{i}.mp4', role='scene', part=p['id']))
(out / 'files.json').write_text(json.dumps(rows))
"""
        s = await start(env, kind="parts", project_id="reel-1", parts=["scene:s2"])
        await work(env, settings, tmp_path / "bin", make)
        job = await job_of(env, s)
        assert job["status"] == "succeeded", job
        assert job["result"]["parts"] == ["scene:s2"] and not job["result"]["parts_missing"]
        await drain(worker(settings, env.maker, studio=ON))  # the part is checked and cached
        # Asked for "all missing": the finished scene is not made or paid for again.
        s = await start(env, key="creative-2", kind="parts", project_id="reel-1")
        await work(env, settings, tmp_path / "bin", make)
        assert (await job_of(env, s))["result"]["parts"] == ["scene:s1"]
        await drain(worker(settings, env.maker, studio=ON))
        plan = (await env.get("a", f"{project}/revisions/2/render-plan")).json()
        assert all(p["ready"] for p in plan["parts"])
        r = await start(env, 409, key="creative-3", kind="parts", project_id="reel-1")
        assert r["detail"]["code"] == "nothing_to_make"


async def test_bad_files_are_refused_one_by_one(
    make_env: EnvFactory, settings: Settings, tmp_path: Path  # noqa: F811
) -> None:  # fmt: skip
    make_folder(settings)
    outside = tmp_path / "secret.txt"
    outside.write_text("secret")
    async with make_env() as env:
        await grant(env, "a")
        await import_project(env, settings)
        s = await start(
            env, kind="files", project_id="reel-1", asset_ids=["cover"], idempotency_key="files-01"
        )
        await work(env, settings, tmp_path / "bin", f"""
(out / 'ok.txt').write_text('A caption')
(out / 'link.txt').symlink_to({str(outside)!r})
(out / 'same.jpg').write_bytes(pathlib.Path('in/cover.jpg').read_bytes())
(out / 'x.sh').write_text('#!/bin/sh')
(out / 'files.json').write_text(json.dumps([
    dict(path='ok.txt', role='caption', license='own work'),
    dict(path='link.txt', role='caption'), dict(path='../context.json', role='other'),
    dict(path='x.sh', role='other'), dict(path='same.jpg', role='cover'),
    dict(path='ok.txt', role='caption', part='scene:s1')]))
""")  # fmt: skip
        r = (await job_of(env, s))["result"]
        assert [x["code"] for x in r["refused"]] == [
            "file_not_found", "invalid_path", "unsupported_file", "part_not_asked"
        ]  # fmt: skip
        new = r["assets"][0]
        assert r["assets"] == [new, "cover"]  # a file handed back is not stored twice
        assert await env.sql(
            f"SELECT origin, role, license FROM studio.assets WHERE id = '{new}'"
        ) == [("generated", "caption", "own work")]


@pytest.mark.parametrize(
    ("body", "envelope", "outcome", "used"),
    [
        ("sys.exit(3)", None, "error", "3.0000"),  # no cost reported: the maximum counts
        ("", {**ENVELOPE, "is_error": True, "subtype": "error_max_turns"}, "error", "0.420000"),
        ("", None, "ok", "0.420000"),  # finished, but made nothing
    ],
)
async def test_a_failed_run_is_paid_for_and_not_repeated(
    make_env: EnvFactory, settings: Settings, tmp_path: Path,  # noqa: F811
    body: str, envelope: Any, outcome: str, used: str,
) -> None:  # fmt: skip
    studio_root(settings)
    async with make_env() as env:
        await grant(env, "a")
        s = await start(env)
        await work(env, settings, tmp_path / "bin", body, envelope)
        job = await job_of(env, s)
        assert (job["status"], job["attempts"]) == ("failed", 1), job
        assert (await last_run(env))["outcome"] == outcome
        assert (await env.get("a", C)).json()["brand_used_usd"] == used
        assert not await worker(settings, env.maker, studio=ON).run_once(LANE)


async def test_without_a_runner_nothing_is_started_or_spent(
    make_env: EnvFactory, settings: Settings, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:  # fmt: skip
    monkeypatch.setattr(creative, "PICKUP_S", 0)
    studio_root(settings)
    async with make_env() as env:
        await grant(env, "a")
        s = await start(env)
        assert await worker(settings, env.maker, studio=ON).run_once(LANE)
        assert (await job_of(env, s))["error_code"] == "runner_unavailable"
        assert (await last_run(env))["outcome"] == "not_run"
        assert Decimal((await env.get("a", C)).json()["brand_used_usd"]) == 0
        assert spool_of(settings).waiting() == []


async def test_a_new_worker_goes_on_with_the_same_run(
    make_env: EnvFactory, settings: Settings, tmp_path: Path  # noqa: F811
) -> None:  # fmt: skip
    studio_root(settings)
    async with make_env() as env:
        await grant(env, "a")
        s = await start(env)
        dead = asyncio.create_task(worker(settings, env.maker, studio=ON).run_once(LANE))
        spool = spool_of(settings)
        await submitted(spool)
        dead.cancel()
        await asyncio.gather(dead, return_exceptions=True)
        await env.sql("UPDATE studio.jobs SET locked_until = now() - interval '1 second'")
        await work(env, settings, tmp_path / "bin", PROJECT)
        job = await job_of(env, s)
        assert (job["status"], job["attempts"]) == ("succeeded", 2), job
        assert await env.sql("SELECT count(*) FROM ai.usage") == [(1,)]  # ran and was billed once


async def test_an_unknown_end_goes_to_a_person_and_keeps_its_maximum(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    studio_root(settings)
    async with make_env() as env:
        await grant(env, "a")
        s = await start(env)
        spool = spool_of(settings)
        job = asyncio.create_task(worker(settings, env.maker, studio=ON).run_once(LANE))
        await submitted(spool)
        rid = spool.waiting()[0]
        assert spool.start(rid)
        spool.remove(rid)  # the runner's side is gone, with whatever it had spent
        assert await job
        j = await job_of(env, s)
        assert (j["status"], j["error_code"]) == ("needs_review", "outcome_unknown")
        assert (await last_run(env))["outcome"] == "unknown"
        assert (await env.get("a", C)).json()["brand_used_usd"] == "3.0000"


async def test_brands_never_share_the_runner(
    make_env: EnvFactory, settings: Settings, tmp_path: Path  # noqa: F811
) -> None:  # fmt: skip
    studio_root(settings)
    async with make_env() as env:
        await grant(env, "a")
        await grant(env, "a", brand="svskhd")
        await start(env)
        await work(env, settings, tmp_path / "one", PROJECT)
        s = await start(env, brand="svskhd", key="creative-2")
        look = "(out.parent / 'context.json').read_text(); " \
               "pathlib.Path('ls').write_text(str(sorted(p.name for p in " \
               "pathlib.Path('../..').iterdir())))"  # fmt: skip
        await work(env, settings, tmp_path / "two", look + PROJECT)
        rid = s["run"]["id"].replace("-", "")
        listing = (spool_of(settings).job(rid) / "work" / "ls").read_text()
        assert listing == str([rid])  # the first brand's folder was gone before this one came
        assert (
            project_id_of(__import__("uuid").UUID(rid))
            == (await job_of(env, s, "svskhd"))["result"]["project_id"]
        )
        assert BRAND not in json.dumps(seen(tmp_path / "two"))


async def test_suggested_texts_save_nothing(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    make_folder(settings)
    calls: list[dict[str, Any]] = []

    class Gateway:
        configured = True
        settings = SimpleNamespace(AI_MAX_OUTPUT_TOKENS=4000)
        answer = '```json\n[{"title": "T", "caption": "C"}, {"title": "U", "caption": "%s"}]```'

        async def call(self, **kw: Any) -> Any:
            calls.append(kw)
            if len(calls) == 2:
                raise BudgetRefused("used up")
            return SimpleNamespace(
                text=self.answer % ("x" * 501), message=SimpleNamespace(model="m")
            )

    async with make_env() as env:
        await grant(env, "a")
        await grant(env, "b", caps=["view"])
        await import_project(env, settings)
        env.app.state.ai = Gateway()
        path = f"{API}/{BRAND}/projects/reel-1/texts"
        body = {"revision": 1, "instructions": "Shorter", "platform": "threads"}
        assert (await env.send("b", "POST", path, json=body)).status_code == 403
        r = await env.send("a", "POST", path, json=body)
        assert r.json() == {"items": [{"title": "T", "caption": "C"}], "model": "m"}  # 501 > 500
        assert calls[0]["budget"] == "studio"
        r = await env.send("a", "POST", path, json=body)
        assert r.json()["detail"]["code"] == "budget_exceeded"
        assert await env.sql("SELECT count(*) FROM studio.revisions") == [(1,)]
        set_studio_settings(STUDIO)
        r = await env.send("a", "POST", path, json=body)
        assert r.json()["detail"]["code"] == "texts_disabled"


async def test_a_refused_login_costs_nothing_and_says_so(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    tmp_path: Path,
) -> None:
    studio_root(settings)
    async with make_env() as env:
        await grant(env, "a")
        s = await start(env)
        retry = json.dumps({"type": "system", "error": "authentication_failed"})
        body = f"for _ in range(2): print({retry!r}, flush=True)\ntime.sleep(60)"
        await work(env, settings, tmp_path / "bin", body)
        job, run = await job_of(env, s), await last_run(env)
        assert (job["status"], job["error_code"]) == ("failed", "creative_failed")
        assert "login" in job["error"]
        assert (run["error"], run["cost_usd"]) == ("login_refused", "0.000000")


async def test_progress_runner_state_and_a_spent_limit_are_shown(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(creative, "NOTE_S", 0.0)
    studio_root(settings)
    async with make_env() as env:
        await grant(env, "a")
        assert (await env.get("a", C)).json()["runner"]["state"] == "offline"
        s = await start(env)
        out_of_turns = {
            "type": "result", "subtype": "error_max_turns", "is_error": True,
            "total_cost_usd": 0.2, "usage": {"input_tokens": 5, "output_tokens": 6},
        }  # fmt: skip
        # The real program ends with exit code 1 after its last event.
        body = (
            "turn(1, 'Bash'); time.sleep(5)\n"
            f"print({json.dumps(json.dumps(out_of_turns))}); sys.exit(1)"
        )
        task = asyncio.create_task(work(env, settings, tmp_path / "bin", body))
        for _ in range(150):
            run = await last_run(env)
            if run["activity"]:
                break
            await asyncio.sleep(0.05)
        assert run["state"] == "started"
        assert (run["activity"]["turns"], run["activity"]["last_tool"]) == (1, "Bash")
        assert (await env.get("a", C)).json()["runner"]["state"] == "busy"
        await task
        job, run = await job_of(env, s), await last_run(env)
        assert (job["status"], job["error_code"]) == ("failed", "creative_failed")
        assert "turns" in job["error"]
        assert (run["error"], run["cost_usd"]) == ("cli_error_max_turns", "0.200000")
