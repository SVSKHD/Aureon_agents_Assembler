"""The Fitness Agent against the test database (docs/49-fitness.md). Claude is a scripted fake:
no network, no key. Checks the gates (and that the fake saw no request while gated), the
budget, accounting in ai.usage and fitness.ai_invocations, grounding, pause, rate limit."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from pydantic import SecretStr

from app.ai.budget import PgUsageStore
from app.ai.gateway import ClaudeGateway
from tests.fake_claude import FakeClaude, text_reply
from tests.test_finance_db import Env, EnvFactory, make_env  # noqa: F401

pytestmark = pytest.mark.db
F = "/api/v1/fitness"
KEY = "sk-ant-api03-" + "f" * 40
SQUAT, BENCH = "cat:Barbell_Squat", "cat:Barbell_Bench_Press_-_Medium_Grip"
ALL_ON = {
    w: True
    for w in ("program_builder", "session_review", "weekly_review", "substitution",
              "progression", "voice_interpret")
}  # fmt: skip


def _install(env: Env, replies: list[Any], budget: str = "5", **over: Any) -> FakeClaude:
    fake = FakeClaude(replies)
    s = env.app.state.settings.model_copy(
        update={
            "ANTHROPIC_API_KEY": SecretStr(KEY),
            "FITNESS_AI_ENABLED": True,
            "AI_AGENT_BUDGETS_USD": {**env.app.state.settings.AI_AGENT_BUDGETS_USD,
                                     "fitness": Decimal(budget)},
            **over,
        }
    )  # fmt: skip
    env.app.state.settings = s
    env.app.state.ai = ClaudeGateway(s, PgUsageStore(env.maker), client=fake)
    return fake


async def _consent(env: Env, who: str = "a", workflows: dict[str, bool] | None = None) -> None:
    r = await env.send(
        who,
        "PUT",
        f"{F}/ai/preferences",
        json={"consent_external_ai": True, "workflows": workflows or ALL_ON},
    )
    assert r.status_code == 200, r.text


async def _completed(env: Env, who: str = "a", days_ago: int = 1, kg: float = 100) -> str:
    started = datetime.now(UTC) - timedelta(days=days_ago)
    se = (
        await env.send(
            who,
            "POST",
            f"{F}/sessions",
            json={"client_id": f"s{days_ago}", "started_at": started.isoformat()},
        )
    ).json()
    sets = [
        {
            "client_id": f"c{i}",
            "exercise_ref": SQUAT,
            "reps": 5,
            "weight_kg": kg,
            "set_index": i,
            "completed": True,
        }
        for i in range(3)
    ]
    r = await env.send(who, "POST", f"{F}/sessions/{se['id']}/sets", json={"sets": sets})
    assert r.status_code == 201, r.text
    r = await env.send(
        who, "PATCH", f"{F}/sessions/{se['id']}", json={"version": 1, "action": "complete"}
    )
    assert r.status_code == 200, r.text
    return str(se["id"])


REVIEW = {"summary": "Three sets of 5 at 100 kg.", "highlights": ["Squat 100 kg"], "next_time": []}


async def test_gates_come_before_any_model_call(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        fake = FakeClaude([])
        env.app.state.ai = ClaudeGateway(
            env.app.state.settings.model_copy(update={"ANTHROPIC_API_KEY": SecretStr(KEY)}),
            PgUsageStore(env.maker),
            client=fake,
        )
        body = {"exercise_ref": SQUAT}
        prefs = (await env.get("a", f"{F}/ai/preferences")).json()
        assert prefs["enabled_globally"] is False and prefs["consent_external_ai"] is False
        assert not any(prefs["workflows"].values()) and prefs["budget"]["limit_usd"] == 0
        r = await env.send("a", "POST", f"{F}/ai/progression", json=body)
        assert r.status_code == 503 and r.json()["detail"]["code"] == "fitness_ai_disabled"
        fake = _install(env, [])
        r = await env.send("a", "POST", f"{F}/ai/progression", json=body)
        assert r.status_code == 403 and r.json()["detail"]["code"] == "consent_required"
        await _consent(env, workflows={"session_review": True})
        r = await env.send("a", "POST", f"{F}/ai/progression", json=body)
        assert r.status_code == 403 and r.json()["detail"]["code"] == "workflow_disabled"
        await _consent(env)
        env.app.state.agent_paused["fitness"] = True
        r = await env.send("a", "POST", f"{F}/ai/progression", json=body)
        assert r.status_code == 503 and r.json()["detail"]["code"] == "ai_paused"
        env.app.state.agent_paused["fitness"] = False
        # Inputs that cannot be answered are refused before the call, too.
        r = await env.send("a", "POST", f"{F}/ai/progression", json=body)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "no_history"
        b_session = await _completed(env, "b")
        r = await env.send("a", "POST", f"{F}/ai/session_review", json={"session_id": b_session})
        assert r.status_code == 404  # another user's workout
        # Withdrawing consent stops everything; the switches are kept.
        r = await env.send("a", "PUT", f"{F}/ai/preferences", json={"consent_external_ai": False})
        assert r.json()["consent_external_ai"] is False and r.json()["workflows"]["progression"]
        r = await env.send("a", "POST", f"{F}/ai/progression", json=body)
        assert r.json()["detail"]["code"] == "consent_required"
        assert fake.calls == []
        assert await env.sql("SELECT count(*) FROM ai.usage") == [(0,)]
        assert await env.sql("SELECT count(*) FROM fitness.ai_invocations") == [(0,)]


async def test_budget_zero_is_refused_with_402(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        fake = _install(env, [text_reply(json.dumps(REVIEW))], budget="0")
        await _consent(env)
        sid = await _completed(env)
        r = await env.send("a", "POST", f"{F}/ai/session_review", json={"session_id": sid})
        assert r.status_code == 402 and r.json()["detail"]["code"] == "budget_exceeded"
        assert fake.calls == []
        rows = await env.sql("SELECT outcome, usage_id, cost_usd FROM fitness.ai_invocations")
        assert rows == [("budget", None, Decimal(0))]


async def _wait_agent(env: Env) -> None:
    for _ in range(100):
        if await env.sql("SELECT 1 FROM agents.agents WHERE id = 'fitness'"):
            return
        await asyncio.sleep(0.05)
    raise AssertionError("the fitness agent never registered")


async def test_session_review_accounts_usage_and_invocation(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        fake = _install(env, [text_reply(json.dumps(REVIEW), input_tokens=321, output_tokens=45)])
        await _consent(env)
        await _wait_agent(env)
        sid = await _completed(env)
        r = await env.send("a", "POST", f"{F}/ai/session_review", json={"session_id": sid})
        assert r.status_code == 200, r.text
        out = r.json()
        assert out["result"] == REVIEW
        inv = out["invocation"]
        assert (inv["workflow"], inv["input_tokens"], inv["output_tokens"]) == (
            "session_review",
            321,
            45,
        )
        assert inv["model"] == "claude-haiku-5-5" and inv["cost_usd"] > 0
        assert "previous" in inv["purpose"]
        usage = await env.sql("SELECT id, agent, budget, outcome FROM ai.usage")
        assert [u[1:] for u in usage] == [("fitness:session_review", "fitness", "ok")]
        rows = await env.sql(
            "SELECT usage_id, user_id, outcome, data_categories FROM fitness.ai_invocations"
        )
        assert rows == [
            (usage[0][0], env.ids["a"], "ok", ["session_sets", "previous_session_sets"])
        ]
        # What was sent: the server-built workout (numbers kept), framed as data.
        sent = fake.calls[0]["messages"][0]["content"]
        assert "<data>" in sent and '"weight_kg":100' in sent and "Barbell Squat" in sent
        listed = (await env.get("a", f"{F}/ai/invocations")).json()
        assert listed["total"] == 1 and listed["items"][0]["outcome"] == "ok"
        assert (await env.get("b", f"{F}/ai/invocations")).json()["total"] == 0
        assert (await env.get("admin", f"{F}/ai/invocations")).json()["total"] == 0
        prefs = (await env.get("a", f"{F}/ai/preferences")).json()
        assert prefs["budget"]["spent_usd"] > 0 and prefs["budget"]["limit_usd"] == 5
        # The Agents Assembler sees the run, never who ran it or what it said.
        runs = await env.sql(
            "SELECT task, status, details::text FROM agents.agent_runs WHERE agent_id = 'fitness'"
        )
        assert [(t, s) for t, s, _ in runs] == [("session_review", "succeeded")]
        assert str(env.ids["a"]) not in runs[0][2] and "Squat" not in runs[0][2]


async def test_invalid_or_ungrounded_output_is_502_and_recorded(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        invented = {**REVIEW, "summary": "You are 12% stronger than last month."}
        _install(env, [text_reply("not json"), text_reply(json.dumps(invented))])
        await _consent(env)
        sid = await _completed(env)
        for _ in range(2):
            r = await env.send("a", "POST", f"{F}/ai/session_review", json={"session_id": sid})
            assert r.status_code == 502 and r.json()["detail"]["code"] == "invalid_model_output"
        rows = await env.sql(
            "SELECT outcome, usage_id IS NOT NULL, input_tokens "
            "FROM fitness.ai_invocations ORDER BY id"
        )
        assert rows == [("invalid_output", True, 100)] * 2


async def test_program_builder_substitution_progression_voice(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        program = {
            "name": "Full body",
            "notes": "",
            "routines": [
                {
                    "name": "Day A",
                    "kind": "full_body",
                    "items": [{"exercise_ref": SQUAT, "sets": 3, "reps_min": 5, "reps_max": 8}],
                }
            ],
        }
        made_up = {
            **program,
            "routines": [
                {
                    "name": "X",
                    "kind": "custom",
                    "items": [{"exercise_ref": "cat:Unicorn_Press", "sets": 3}],
                }
            ],
        }
        fake = _install(
            env,
            [
                text_reply(json.dumps(program)),
                text_reply(json.dumps(made_up)),
                text_reply(
                    json.dumps(
                        {
                            "ranked": [
                                {
                                    "exercise_ref": "cat:Dumbbell_Bench_Press",
                                    "reason": "same muscles",
                                }
                            ]
                        }
                    )
                ),
                text_reply(
                    json.dumps({"ranked": [{"exercise_ref": "cat:Barbell_Squat", "reason": "?"}]})
                ),
                text_reply(json.dumps({"weight_kg": 105, "reps": 5, "rationale": "From 100 kg."})),
                text_reply(json.dumps({"weight_kg": 110, "reps": 5, "rationale": "Big jump."})),
                text_reply(json.dumps({"intent": "log_set", "args": {"reps": 10, "kg": 60}})),
            ],
        )
        await _consent(env)
        pb = {
            "goal": "Get stronger, mail me at ravi@example.com",
            "days_per_week": 3,
            "equipment": ["barbell", "dumbbell"],
            "experience": "intermediate",
        }
        r = await env.send("a", "POST", f"{F}/ai/program_builder", json=pb)
        assert r.status_code == 200, r.text
        assert r.json()["result"]["routines"][0]["items"][0]["exercise_ref"] == SQUAT
        assert "ravi@example.com" not in json.dumps(fake.calls[0])  # redacted before sending
        r = await env.send("a", "POST", f"{F}/ai/program_builder", json=pb)
        assert r.status_code == 502  # an exercise that is not in the catalogue
        bad = await env.send(
            "a", "POST", f"{F}/ai/program_builder", json={**pb, "days_per_week": 7}
        )
        assert bad.status_code == 422

        sub = {"exercise_ref": BENCH, "equipment": ["dumbbell"]}
        r = await env.send("a", "POST", f"{F}/ai/substitution", json=sub)
        assert r.status_code == 200, r.text
        assert r.json()["result"]["ranked"][0]["exercise_ref"] == "cat:Dumbbell_Bench_Press"
        r = await env.send("a", "POST", f"{F}/ai/substitution", json=sub)
        assert r.status_code == 502  # ranked something the server did not offer

        await _completed(env)
        r = await env.send("a", "POST", f"{F}/ai/progression", json={"exercise_ref": SQUAT})
        assert r.status_code == 200, r.text
        assert r.json()["result"] == {"weight_kg": 105, "reps": 5, "rationale": "From 100 kg."}
        r = await env.send("a", "POST", f"{F}/ai/progression", json={"exercise_ref": SQUAT})
        assert r.status_code == 502  # +10 %: above the bound

        r = await env.send(
            "a", "POST", f"{F}/ai/voice_interpret", json={"transcript": "padi reps aravai kilos"}
        )
        assert r.status_code == 200 and r.json()["result"] == {
            "intent": "log_set",
            "args": {"reps": 10, "kg": 60},
        }
        outcomes = await env.sql("SELECT workflow, outcome FROM fitness.ai_invocations ORDER BY id")
        assert outcomes == [
            ("program_builder", "ok"),
            ("program_builder", "invalid_output"),
            ("substitution", "ok"),
            ("substitution", "invalid_output"),
            ("progression", "ok"),
            ("progression", "invalid_output"),
            ("voice_interpret", "ok"),
        ]
        agents = await env.sql("SELECT DISTINCT agent FROM ai.usage ORDER BY agent")
        assert [a for (a,) in agents] == [
            "fitness:program_builder",
            "fitness:progression",
            "fitness:substitution",
            "fitness:voice_interpret",
        ]


async def test_weekly_review_and_rate_limit(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        weekly = {"summary": "1 workout.", "consistency": "1 of 0 planned.", "recovery_notes": []}
        _install(env, [text_reply(json.dumps(weekly))] * 3, FITNESS_AI_REQUESTS_PER_MINUTE=2)
        await _consent(env)
        await _completed(env, days_ago=1)
        start = (datetime.now(UTC) - timedelta(days=1)).date().isoformat()
        codes = []
        for _ in range(3):
            r = await env.send("a", "POST", f"{F}/ai/weekly_review", json={"week_start": start})
            codes.append(r.status_code)
        assert codes == [200, 200, 429], codes
        # Another user has their own bucket; an empty week is refused before any call.
        await _consent(env, "b")
        r = await env.send("b", "POST", f"{F}/ai/weekly_review", json={"week_start": start})
        assert r.status_code == 409 and r.json()["detail"]["code"] == "no_data"
