"""Pictures and narration on PostgreSQL. OpenAI and Claude are stand-ins (docs/54-studio.md)."""

from __future__ import annotations

import asyncio
import base64
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.core.config import Settings
from app.models.ai import Usage
from app.studio import creative
from app.studio.settings import set_studio_settings
from app.studio.spool import Spool
from app.workers.studio import LANES, StudioWorker
from app.workers.studio_creative import Runner
from tests.creative_stub import stub
from tests.studio_helpers import (
    API,
    BRAND,
    STUDIO,
    FakeTools,
    facts_file,
    grant,
    import_project,
    make_folder,
    studio_root,
)
from tests.test_finance_db import Env, EnvFactory, make_env  # noqa: F401

pytestmark = pytest.mark.db
MODEL = "gpt-image-2.6-flare"
ON = STUDIO.model_copy(
    update={
        "STUDIO_CREATIVE_ENABLED": True,
        "STUDIO_CREATIVE_BRAND_BUDGET_USD": Decimal(5),
        "STUDIO_CREATIVE_TOTAL_BUDGET_USD": Decimal(5),
        "STUDIO_IMAGE_BUDGET_USD": Decimal(1),
        "STUDIO_IMAGE_MAX_USD_EACH": Decimal("0.40"),
        "STUDIO_NARRATION_MCP": "aiawaaz",
    }
)
LANE = {x.name: x for x in LANES}
P = f"{API}/{BRAND}/projects/reel-1"
VOICE = {"provider": "aiawaaz", "voice_id": "v1", "name": "Devika", "language": "te-IN"}


@pytest.fixture
def settings(settings: Settings) -> Settings:
    price = {"input": Decimal(8), "output": Decimal(30)}
    settings.OPENAI_API_KEY = SecretStr("sk-test")
    settings.AI_MODEL_PRICES = {f"openai:{MODEL}": price}
    settings.AI_MONTHLY_BUDGET_USD = Decimal(100)
    return settings


@pytest.fixture(autouse=True)
def _studio(monkeypatch: pytest.MonkeyPatch) -> Any:
    set_studio_settings(ON)
    monkeypatch.setattr(creative, "POLL_S", 0.05)
    yield
    set_studio_settings(None)


class OpenAI:
    def __init__(self, status: int = 200, usage: bool = True, broken: bool = False) -> None:
        self.status, self.usage, self.broken = status, usage, broken
        self.calls: list[httpx.Request] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        await request.aread()
        self.calls.append(request)
        if self.broken:
            raise httpx.ReadTimeout("no answer")
        png = facts_file(kind="image", codec="png", n=len(self.calls))
        doc: dict[str, Any] = {"data": [{"b64_json": base64.b64encode(png).decode()}]}
        if self.usage:
            doc["usage"] = {"input_tokens": 0, "output_tokens": 5000}
        return httpx.Response(self.status, json=doc if self.status == 200 else {})


async def make(env: Env, settings: Settings, ai: OpenAI) -> None:
    w = StudioWorker(
        settings, ON, env.maker, tools=FakeTools(settings), transport=httpx.MockTransport(ai)
    )
    assert await w.run_once(LANE["image"])


def picture(key: str = "picture-1", **kw: Any) -> dict[str, Any]:
    return {"prompt": "A dumbbell on a dark floor", "reason": "Cover", "idempotency_key": key, **kw}


async def ask(env: Env, status: int = 202, **kw: Any) -> Any:
    r = await env.send("a", "POST", f"{P}/images", json=picture(**kw))
    assert r.status_code == status, r.text
    return r.json()


async def job_of(env: Env, s: Any) -> Any:
    return (await env.get("a", f"{API}/{BRAND}/jobs/{s['job']['id']}")).json()


async def last_run(env: Env) -> Any:
    return (await env.get("a", f"{API}/{BRAND}/creative/runs")).json()[0]


async def ready(env: Env, settings: Settings) -> None:
    await grant(env, "a")
    make_folder(settings)
    await import_project(env, settings)


async def ledger(env: Env) -> list[Usage]:
    async with env.maker() as db:
        q = select(Usage).where(Usage.agent == "studio:image").order_by(Usage.id)
        return list(await db.scalars(q))


async def test_a_picture_is_bought_once(make_env: EnvFactory, settings: Settings) -> None:  # noqa: F811
    async with make_env() as env:
        await ready(env, settings)
        ai = OpenAI()
        s = await ask(env, asset_ids=["cover"])
        assert (s["run"]["kind"], s["run"]["max_cost_usd"]) == ("image", "0.4000")
        # Asked again while it is being made: the same job.
        assert (await ask(env, key="picture-2", asset_ids=["cover"]))["job"] == s["job"]
        await make(env, settings, ai)
        job = await job_of(env, s)
        assert job["status"] == "succeeded", job
        (aid,) = job["result"]["assets"]
        a = {x["id"]: x for x in (await env.get("a", P)).json()["assets"]}[aid]
        assert (a["origin"], a["media_type"], a["role"]) == ("generated", "image/png", "image")
        assert "OpenAI" in a["license"]
        assert ai.calls[0].url.path == "/v1/images/edits"
        run = await last_run(env)
        assert (run["cost_usd"], run["output_tokens"]) == ("0.150000", 5000)
        (row,) = await ledger(env)
        assert (row.budget, row.provider, row.cost_usd) == ("studio", "openai", Decimal("0.150000"))
        # An unchanged request costs nothing; a variation is bought when wanted.
        assert (await ask(env, key="picture-3", asset_ids=["cover"]))["job"]["id"] == job["id"]
        again = await ask(env, key="picture-4", asset_ids=["cover"], again=True)
        assert again["job"]["id"] != job["id"]
        assert len(ai.calls) == 1


async def test_picture_money_is_reserved_and_limited(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        await ready(env, settings)
        r = await ask(env, 409, count=3)  # 1.20 of 1.00
        assert r["detail"]["code"] == "budget_exceeded"
        await ask(env, count=2)
        assert (await ask(env, 409, key="picture-2", count=1))["detail"][
            "code"
        ] == "budget_exceeded"
        st = (await env.get("a", f"{API}/{BRAND}/creative")).json()
        assert st["images"]["enabled"] and st["images"]["models"] == [MODEL]
        assert st["images"]["used_usd"] == st["brand_used_usd"] == "0.8000"
        assert (await ask(env, 404, key="picture-3", asset_ids=["no"]))["detail"]["code"] == (
            "asset_not_found"
        )
        assert (await ask(env, 422, key="picture-3", asset_ids=["video"]))["detail"]["code"] == (
            "unsupported_file"
        )
        # Aureon's own monthly limit also holds, at the moment of the call.
        settings.AI_MONTHLY_BUDGET_USD = Decimal("0.5")
        ai = OpenAI()
        await make(env, settings, ai)
        assert not ai.calls and not await ledger(env)
        assert (await env.get("a", f"{API}/{BRAND}/creative")).json()["brand_used_usd"] == "0"
        settings.AI_MODEL_PRICES = {}
        assert (await ask(env, 409, key="picture-5"))["detail"]["code"] == "ai_not_configured"
        set_studio_settings(STUDIO)
        assert (await ask(env, 409, key="picture-5"))["detail"]["code"] == "images_disabled"


@pytest.mark.parametrize(
    ("ai", "status", "code", "cost", "held"),
    [
        (OpenAI(401), "failed", "login_refused", "0.000000", "0"),
        (OpenAI(500), "failed", "upstream_error", None, "0.4000"),
        (OpenAI(broken=True), "needs_review", "outcome_unknown", None, "0.4000"),
    ],
)
async def test_a_failed_picture_is_never_repeated(
    make_env: EnvFactory, settings: Settings,  # noqa: F811
    ai: OpenAI, status: str, code: str, cost: str | None, held: str,
) -> None:  # fmt: skip
    async with make_env() as env:
        await ready(env, settings)
        s = await ask(env)
        await make(env, settings, ai)
        job = await job_of(env, s)
        assert (job["status"], job["error_code"]) == (status, code)
        assert (await last_run(env))["cost_usd"] == cost
        used = (await env.get("a", f"{API}/{BRAND}/creative")).json()["images"]["used_usd"]
        assert Decimal(used) == Decimal(held)
        (row,) = await ledger(env)
        assert row.cost_usd == Decimal(held) and row.cost_known == (cost is not None)
        assert len(ai.calls) == 1


async def test_a_person_without_the_right_makes_nothing(
    make_env: EnvFactory, settings: Settings  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        await ready(env, settings)
        await grant(env, "b", caps=["view"])
        for method, path, body in (
            ("POST", f"{P}/images", picture()),
            ("PUT", f"{API}/{BRAND}/voice", {"voice": VOICE}),
        ):
            assert (await env.send("b", method, path, json=body)).status_code == 403


async def test_narration_by_segments(
    make_env: EnvFactory, settings: Settings, tmp_path: Path  # noqa: F811
) -> None:  # fmt: skip
    async with make_env() as env:
        await ready(env, settings)
        script = {"segments": [{"id": "s1", "text": "Hello"}, {"id": "s2", "text": "Lift"}]}
        r = await env.send("a", "POST", f"{P}/narration", json=script)
        assert r.json()["detail"]["code"] == "no_voice"
        r = await env.send("a", "PUT", f"{API}/{BRAND}/voice", json={"voice": VOICE})
        assert (
            r.json()["voice"]
            == VOICE
            == (await env.get("a", f"{API}/{BRAND}/voice")).json()["voice"]
        )

        async def speaks() -> list[str | None]:
            r = await env.send("a", "POST", f"{P}/narration", json=script)
            assert r.status_code == 200, r.text
            return [s["asset_id"] for s in r.json()["segments"]]

        assert await speaks() == [None, None]
        job = {"kind": "narration", "project_id": "reel-1", "instructions": "Speak this script.",
               "reason": "New reel", "max_usd": "1", "idempotency_key": "narration-1",
               **script}  # fmt: skip
        start = f"{API}/{BRAND}/creative"
        r = await env.send("a", "POST", start, json=job)
        assert r.json()["detail"]["code"] == "narration_unavailable"  # no voice service there
        spool = Spool(studio_root(settings) / "creative")
        spool.root.mkdir(exist_ok=True)
        spool.alive("2.1.355", False, ["aiawaaz"])
        assert (await env.get("a", start)).json()["narration_enabled"]
        r = await env.send("a", "POST", start, json=job)
        assert r.status_code == 202, r.text
        body = f"""
ctx = json.loads(pathlib.Path('context.json').read_text())
assert [s['id'] for s in ctx['segments']] == ['s1', 's2'] and ctx['segments'][0]['voice']
(out / 'a.mp3').write_bytes({facts_file(kind="audio", seconds=2.0)!r})
(out / 'b.mp3').write_bytes({facts_file(kind="audio", seconds=3.0)!r})
f = lambda p, s: dict(path=p, role='narration', segment=s)
(out / 'files.json').write_text(json.dumps([f('a.mp3', 's1'), f('b.mp3', 's9')]))
"""
        runner = Runner(spool, {"PATH": "/usr/bin:/bin"}, stub(tmp_path / "bin", body))
        w = StudioWorker(settings, ON, env.maker, tools=FakeTools(settings))
        work = asyncio.create_task(w.run_once(LANE["creative"]))
        while not work.done():
            await asyncio.to_thread(runner.once)
            await asyncio.sleep(0.05)
        done = await job_of(env, {"job": r.json()["job"]})
        assert done["status"] == "succeeded", done
        assert done["result"]["segments_missing"] == ["s2"]
        assert [x["code"] for x in done["result"]["refused"]] == ["segment_not_asked"]
        made = done["result"]["assets"][0]
        assert await speaks() == [made, None]
        # A changed sentence is missing again; an uploaded file can speak it.
        script["segments"][0]["text"] = "Hello all"
        assert await speaks() == [None, None]
        r = await env.send(
            "a", "PUT", f"{P}/narration",
            json={"asset_id": made, "segment": script["segments"][0]},
        )  # fmt: skip
        assert r.status_code == 200 and r.json()["seconds"] == 2.0, r.text
        assert await speaks() == [made, None]
        r = await env.send(
            "a", "PUT", f"{P}/narration",
            json={"asset_id": "cover", "segment": script["segments"][0]},
        )  # fmt: skip
        assert r.status_code == 404
