"""The Trip Assistant against the test database (docs/50-places.md). Claude is a scripted fake
(no network, no key); place providers are mocked with respx. Checks the gates (nothing is
called while gated), the budget, Python-only actions (no model call, ever), the full candidate
pipeline (picks limited to candidate keys, extra names verified or `unverified`, slots inside
the trip), accounting with unknown tokens as null, cancellation, accept, grounding, and the
Observatory run the person can see (and nobody else)."""

from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
import respx
from pydantic import SecretStr

from app.ai.attribution import forbid_model_calls
from app.ai.budget import PgUsageStore
from app.ai.gateway import ClaudeGateway
from app.places.providers import NOMINATIM, OVERPASS, Providers
from tests.fake_claude import FakeClaude, text_reply
from tests.test_finance_db import Env, EnvFactory, make_env  # noqa: F401

pytestmark = pytest.mark.db
P = "/api/v1/places"
T = "/api/v1/trips"
KEY = "sk-ant-api03-" + "p" * 40
D0 = date(2031, 5, 5)  # a Monday, never today
ALL_ON = {
    a: True
    for a in (
        "missed_places",
        "nearby",
        "hidden_gems",
        "temples",
        "food",
        "family",
        "review_itinerary",
        "optimize_order",
        "closed_alternatives",
        "conflicts",
        "fill_days",
        "custom",
    )
}
OVERPASS_JSON = {
    "elements": [
        {
            "type": "node",
            "id": 7,
            "lat": 9.9149,
            "lon": 78.1238,
            "tags": {"name": "Thirumalai Nayakkar Palace", "historic": "palace"},
        },
        {
            "type": "node",
            "id": 8,
            "lat": 9.91951,
            "lon": 78.11931,
            "tags": {"name": "Meenakshi Amman Temple", "tourism": "attraction"},
        },  # saved already
        {
            "type": "node",
            "id": 9,
            "lat": 11.5,
            "lon": 78.1,
            "tags": {"name": "Far Fort", "historic": "fort"},
        },  # outside the radius
        {
            "type": "way",
            "id": 10,
            "center": {"lat": 9.9300, "lon": 78.1390},
            "tags": {"name": "Gandhi Museum", "tourism": "museum"},
        },
    ]
}
RANK = {
    "picks": [{"key": "c1", "reason": "A short walk from the temple", "relevance": 0.9}],
    "extra": [
        {"name": "Vandiyur Mariamman Teppakulam", "reason": "A huge temple tank"},
        {"name": "Imaginary Castle", "reason": "Lovely"},
    ],
}


def _install(env: Env, replies: list[Any], budget: str = "5", **over: Any) -> FakeClaude:
    fake = FakeClaude(replies)
    s = env.app.state.settings.model_copy(
        update={
            "ANTHROPIC_API_KEY": SecretStr(KEY),
            "PLACES_AI_ENABLED": True,
            "AI_AGENT_BUDGETS_USD": {
                **env.app.state.settings.AI_AGENT_BUDGETS_USD,
                "places": Decimal(budget),
            },
            **over,
        }
    )
    env.app.state.settings = s
    env.app.state.ai = ClaudeGateway(s, PgUsageStore(env.maker), client=fake)
    return fake


async def _consent(env: Env, who: str = "a", actions: dict[str, bool] | None = None) -> None:
    r = await env.send(
        who, "PUT", f"{T}/ai/preferences", json={"consent": True, "actions": actions or ALL_ON}
    )
    assert r.status_code == 200, r.text


async def _ok(r: Any, code: int = 200) -> Any:
    assert r.status_code == code, r.text
    return r.json() if r.content else None


async def _trip_with_stops(env: Env, who: str = "a") -> dict[str, Any]:
    temple = await _ok(
        await env.send(
            who,
            "POST",
            P,
            json={
                "client_id": "temple",
                "notes": "SECRET NOTE never sent",
                "manual": {
                    "name": "Meenakshi Amman Temple",
                    "category": "temple",
                    "lat": 9.9195,
                    "lng": 78.1193,
                },
            },
        ),
        201,
    )
    trip = await _ok(
        await env.send(
            who,
            "POST",
            T,
            json={
                "client_id": "trip",
                "name": "Madurai",
                "start_date": D0.isoformat(),
                "end_date": (D0 + timedelta(days=1)).isoformat(),
                "destinations": ["Madurai"],
            },
        ),
        201,
    )
    await _ok(
        await env.send(
            who,
            "POST",
            f"{T}/{trip['id']}/destinations",
            json={
                "client_id": "s1",
                "place_id": temple["id"],
                "day": D0.isoformat(),
                "time": "09:00",
                "duration_min": 120,
            },
        ),
        201,
    )
    return dict(trip)


def _nominatim(request: httpx.Request) -> httpx.Response:
    q = request.url.params.get("q", "")
    if "Teppakulam" in q:
        return httpx.Response(
            200,
            json=[
                {
                    "osm_type": "way",
                    "osm_id": 99,
                    "lat": "9.9172",
                    "lon": "78.1386",
                    "category": "leisure",
                    "type": "park",
                    "name": "Vandiyur Mariamman Teppakulam",
                }
            ],
        )
    return httpx.Response(200, json=[])


async def test_gates_come_before_any_call(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        trip = await _trip_with_stops(env)
        url = f"{T}/{trip['id']}/suggest"
        body = {"client_id": "r1", "action": "nearby"}
        prefs = await _ok(await env.get("a", f"{T}/ai/preferences"))
        assert prefs["enabled_globally"] is False and prefs["consent"] is False
        assert not any(prefs["actions"].values()) and prefs["budget"]["limit_usd"] == 0
        assert prefs["model"] == "fast" and prefs["models"]["fast"] == "claude-haiku-5-5"
        with respx.mock(assert_all_called=False) as mock:
            provider = mock.route(host__regex=r".*(openstreetmap|overpass|googleapis).*").respond(
                500
            )
            r = await env.send("a", "POST", url, json=body)
            assert r.status_code == 503 and r.json()["detail"]["code"] == "places_ai_disabled"
            fake = _install(env, [])
            env.app.state.agent_paused["places"] = True
            r = await env.send("a", "POST", url, json=body)
            assert r.status_code == 503 and r.json()["detail"]["code"] == "ai_unavailable"
            env.app.state.agent_paused["places"] = False
            r = await env.send("a", "POST", url, json=body)
            assert r.status_code == 403 and r.json()["detail"]["code"] == "consent_required"
            await _consent(env, actions={"food": True})
            r = await env.send("a", "POST", url, json=body)
            assert r.status_code == 403 and r.json()["detail"]["code"] == "action_disabled"
            await _consent(env)
            env.app.state.settings = env.app.state.settings.model_copy(
                update={
                    "PLACES_AI_REQUESTS_PER_MINUTE": 1,
                    "AI_AGENT_BUDGETS_USD": {
                        **env.app.state.settings.AI_AGENT_BUDGETS_USD,
                        "places": Decimal(0),
                    },
                }
            )
            r = await env.send("a", "POST", url, json=body)
            assert r.status_code == 402 and r.json()["detail"]["code"] == "budget_exceeded"
            r = await env.send("a", "POST", url, json={**body, "client_id": "r2"})
            assert r.status_code == 429 and r.json()["detail"]["code"] == "rate_limited"
            assert r.headers["retry-after"]
            r = await env.send("a", "POST", url, json={"client_id": "r3", "action": "custom"})
            assert r.status_code == 422  # custom needs instructions
            # Withdrawing consent stops everything; the switches are kept.
            prefs = await _ok(
                await env.send("a", "PUT", f"{T}/ai/preferences", json={"consent": False})
            )
            assert prefs["consent"] is False and prefs["actions"]["nearby"] is True
            assert not provider.called
        assert fake.calls == []
        assert await env.sql("SELECT count(*) FROM ai.usage") == [(0,)]
        assert await env.sql("SELECT count(*) FROM places.suggestion_runs") == [(0,)]


async def test_python_only_actions_never_call_a_model(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        trip = await _trip_with_stops(env)
        palace = await _ok(
            await env.send(
                "a",
                "POST",
                P,
                json={
                    "client_id": "pal",
                    "manual": {"name": "Palace", "lat": 9.9149, "lng": 78.1238},
                },
            ),
            201,
        )
        museum = await _ok(
            await env.send(
                "a",
                "POST",
                P,
                json={
                    "client_id": "mus",
                    "manual": {"name": "Museum", "lat": 9.9300, "lng": 78.1390},
                },
            ),
            201,
        )
        for cid, pid, t in (("s2", museum["id"], "10:00"), ("s3", palace["id"], None)):
            await _ok(
                await env.send(
                    "a",
                    "POST",
                    f"{T}/{trip['id']}/destinations",
                    json={"client_id": cid, "place_id": pid, "day": D0.isoformat(), "time": t},
                ),
                201,
            )
        with forbid_model_calls() as guard:  # and AI is off on this server
            for action in ("optimize_order", "conflicts"):
                run = await _ok(
                    await env.send(
                        "a",
                        "POST",
                        f"{T}/{trip['id']}/suggest",
                        json={"client_id": action, "action": action},
                    ),
                    201,
                )
                assert run["status"] == "succeeded" and run["ai_used"] is False
                assert run["ai_required"] is False and run["model"] is None
                assert run["input_tokens"] is None and run["cost_usd"] is None
                assert {s["kind"] for s in run["steps"]} == {"python"}
        guard.assert_none()
        order = run_order = await _ok(await env.get("a", f"{T}/{trip['id']}/suggestions"))
        by_action = {r["action"]: r for r in order["items"]}
        stops = by_action["optimize_order"]["order"][0]["stop_ids"]
        assert by_action["optimize_order"]["order"][0]["day"] == D0.isoformat() and len(stops) == 3
        kinds = {c["kind"] for c in by_action["conflicts"]["conflicts"]}
        assert kinds == {"overlap"}  # 09:00-11:00 at the temple, the museum at 10:00
        assert run_order["items"][0]["action"] == "conflicts"  # newest first
        # The trip was not changed by either run.
        detail = await _ok(await env.get("a", f"{T}/{trip['id']}"))
        assert detail["version"] == 4 and detail["stop_count"] == 3
        # The Observatory shows the run and its Python steps to its owner only.
        rid = by_action["conflicts"]["run_id"]
        obs = await _ok(await env.get("a", f"/api/v1/observatory/runs/{rid}"))
        assert obs["run"]["status"] == "succeeded" and obs["run"]["owner_user_id"] == str(
            env.ids["a"]
        )
        assert [s["name"] for s in obs["steps"]] == ["load_trip", "conflicts"]
        assert obs["steps"][1]["plugin_id"] == "places.trip.conflicts" and obs["ai_calls"] == []
        assert (await env.get("b", f"/api/v1/observatory/runs/{rid}")).status_code == 404
        # The worker never picks these runs up: they are finished, never queued.
        assert await env.sql("SELECT count(*) FROM orch.tasks WHERE status = 'queued'") == [(0,)]


async def test_candidate_run_verifies_names_and_accepts_only_picks(
    make_env: EnvFactory,  # noqa: F811
) -> None:
    async with make_env() as env:
        trip = await _trip_with_stops(env)
        fake = _install(env, [text_reply(json.dumps(RANK), input_tokens=640, output_tokens=80)])
        await _consent(env)
        with respx.mock(assert_all_called=False) as mock:
            op = mock.post(OVERPASS).respond(200, json=OVERPASS_JSON)
            mock.get(f"{NOMINATIM}/search").mock(side_effect=_nominatim)
            r = await env.send(
                "a",
                "POST",
                f"{T}/{trip['id']}/suggest",
                json={
                    "client_id": "run1",
                    "action": "nearby",
                    "radius_km": 10,
                    "instructions": "quiet places please",
                },
            )
            assert op.called
        run = await _ok(r, 201)
        assert run["status"] == "succeeded" and run["ai_used"] and run["ai_required"]
        assert run["model"] == "claude-haiku-5-5"
        assert (run["input_tokens"], run["output_tokens"]) == (640, 80) and run["cost_usd"] > 0
        assert [(s["key"], s["kind"], s["status"]) for s in run["steps"]] == [
            ("load_trip", "python", "succeeded"),
            ("candidates", "provider", "succeeded"),
            ("filter", "python", "succeeded"),
            ("rank", "ai", "succeeded"),
            ("verify", "provider", "succeeded"),
            ("schedule", "python", "succeeded"),
        ]
        keys = [s["key"] for s in run["suggestions"]]
        assert keys == ["c1", "v1"]
        assert run["suggestions"][0]["preview"]["name"] == "Thirumalai Nayakkar Palace"
        assert run["suggestions"][1]["preview"]["name"] == "Vandiyur Mariamman Teppakulam"
        assert all(s["verified"] and s["estimate"] for s in run["suggestions"])
        assert run["unverified"] == [
            {"name": "Imaginary Castle", "reason": "not found near the trip"}
        ]
        for s in run["suggestions"]:
            if s["suggested_day"] is not None:
                assert D0.isoformat() <= s["suggested_day"] <= (D0 + timedelta(days=1)).isoformat()
                assert s["suggested_window"]["start"] >= "09:00"
        # What was sent: candidate keys and coarse data; never notes, never other rows.
        sent = fake.calls[0]["messages"][0]["content"]
        assert "SECRET NOTE" not in sent and '"key":"c1"' in sent and "Far Fort" not in sent
        assert "Meenakshi Amman Temple" in sent  # the trip's own stop, by name
        assert '"lat":9.91' in sent and "9.9149" not in sent  # coarse coordinates only
        assert "quiet places please" in sent
        # Nothing changed in the trip during the run.
        detail = await _ok(await env.get("a", f"{T}/{trip['id']}"))
        assert detail["stop_count"] == 1
        # Accounting: ai.usage carries the Observatory run, the step and the correlation id.
        usage = await env.sql(
            "SELECT agent, budget, outcome, purpose, necessity, category, run_id, correlation_id "
            "FROM ai.usage"
        )
        assert len(usage) == 1
        agent, budget, outcome, purpose, necessity, category, urun, corr = usage[0]
        assert (agent, budget, outcome) == ("places:nearby", "places", "ok")
        assert (purpose, necessity, category) == ("human_reasoning", "user_requested", "workflow")
        assert str(urun) == run["run_id"] and str(corr) == run["correlation_id"]
        obs = await _ok(await env.get("a", f"/api/v1/observatory/runs/{run['run_id']}"))
        assert [s["name"] for s in obs["steps"]] == [
            "load_trip",
            "candidates",
            "filter",
            "rank",
            "verify",
            "schedule",
        ]
        assert len(obs["ai_calls"]) == 1 and obs["ai_calls"][0]["input_tokens"] == 640
        assert float(obs["ai_totals"]["cost_known_usd"]) > 0
        mine = await _ok(await env.get("a", "/api/v1/observatory/ai-calls"))
        assert mine["total"] == 1
        assert (await _ok(await env.get("b", "/api/v1/observatory/ai-calls")))["total"] == 0
        assert (await env.get("b", f"/api/v1/observatory/runs/{run['run_id']}")).status_code == 404
        # Replaying the client_id answers the stored run without another call.
        again = await _ok(
            await env.send(
                "a",
                "POST",
                f"{T}/{trip['id']}/suggest",
                json={"client_id": "run1", "action": "nearby"},
            ),
            201,
        )
        assert again["id"] == run["id"] and len(fake.calls) == 1
        # Accept: only the item sent, with the day and time sent.
        day1 = (D0 + timedelta(days=1)).isoformat()
        out = await _ok(
            await env.send(
                "a",
                "POST",
                f"{T}/{trip['id']}/suggestions/{run['id']}/accept",
                json={"items": [{"key": "c1", "day": day1, "time": "16:00"}]},
            )
        )
        assert out["stop_count"] == 2
        new = [x for x in out["stops"] if x["day"] == day1]
        assert len(new) == 1 and new[0]["time"] == "16:00"
        names = {p["name"] for p in out["places"]}
        assert (
            "Thirumalai Nayakkar Palace" in names and "Vandiyur Mariamman Teppakulam" not in names
        )
        twice = await _ok(
            await env.send(
                "a",
                "POST",
                f"{T}/{trip['id']}/suggestions/{run['id']}/accept",
                json={"items": [{"key": "c1"}]},
            )
        )
        assert twice["stop_count"] == 2
        listed = await _ok(await env.get("a", f"{T}/{trip['id']}/suggestions"))
        c1 = listed["items"][0]["suggestions"][0]
        assert c1["accepted_stop_id"] == new[0]["id"]
        bad = await env.send(
            "a",
            "POST",
            f"{T}/{trip['id']}/suggestions/{run['id']}/accept",
            json={"items": [{"key": "c99"}]},
        )
        assert bad.status_code == 422
        # Stored runs keep no temporary photo URLs.
        stored = await env.sql("SELECT suggestions::text FROM places.suggestion_runs")
        assert '"url"' not in stored[0][0]


async def test_invalid_output_and_unknown_tokens_are_recorded(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        trip = await _trip_with_stops(env)
        invented = {"picks": [{"key": "c42", "reason": "x"}]}
        _install(
            env,
            [
                text_reply("not json", input_tokens=50),
                text_reply(json.dumps(invented)),
                TimeoutError("slow"),
            ],
        )
        await _consent(env)
        with respx.mock(assert_all_called=False) as mock:
            mock.post(OVERPASS).respond(200, json=OVERPASS_JSON)
            for cid in ("bad1", "bad2"):
                r = await env.send(
                    "a",
                    "POST",
                    f"{T}/{trip['id']}/suggest",
                    json={"client_id": cid, "action": "nearby"},
                )
                assert r.status_code == 502, r.text
                d = r.json()["detail"]
                assert d["code"] == "invalid_model_output" and d["run_id"]
            r = await env.send(
                "a",
                "POST",
                f"{T}/{trip['id']}/suggest",
                json={"client_id": "slow", "action": "nearby"},
            )
            assert r.status_code == 504 and r.json()["detail"]["code"] == "ai_unavailable"
        runs = {
            x["client_id"]: x
            for x in (await _ok(await env.get("a", f"{T}/{trip['id']}/suggestions")))["items"]
        }
        assert (
            runs["bad1"]["status"] == "failed" and runs["bad1"]["error"] == "invalid_model_output"
        )
        assert runs["bad1"]["input_tokens"] == 50 and runs["bad1"]["ai_used"] is True
        last = runs["bad1"]["steps"][-1]
        assert (last["key"], last["kind"], last["status"]) == ("rank", "ai", "failed")
        assert runs["bad2"]["suggestions"] == []
        slow = runs["slow"]
        assert slow["ai_used"] is True and slow["model"] == "claude-haiku-5-5"
        assert slow["input_tokens"] is None and slow["output_tokens"] is None
        assert slow["cost_usd"] is None  # unknown, never 0
        tasks = await env.sql("SELECT status FROM orch.tasks ORDER BY created_at")
        assert [t for (t,) in tasks] == ["failed", "failed", "failed"]
        usage = await env.sql("SELECT tokens_known FROM ai.usage ORDER BY id")
        assert [k for (k,) in usage][-1] is False


async def test_cancel_between_steps(make_env: EnvFactory, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    async with make_env() as env:
        trip = await _trip_with_stops(env)
        fake = _install(env, [text_reply(json.dumps(RANK))])
        await _consent(env)
        original = Providers.candidates

        async def cancel_then_answer(self: Providers, *a: Any, **kw: Any) -> Any:
            r = await env.send("a", "POST", f"{T}/{trip['id']}/suggest/run-c/cancel")
            assert r.status_code == 202 and r.json()["cancel_requested"] is True
            assert r.json()["run"]["status"] == "running"
            return await original(self, *a, **kw)

        monkeypatch.setattr(Providers, "candidates", cancel_then_answer)
        with respx.mock(assert_all_called=False) as mock:
            mock.post(OVERPASS).respond(200, json=OVERPASS_JSON)
            run = await _ok(
                await env.send(
                    "a",
                    "POST",
                    f"{T}/{trip['id']}/suggest",
                    json={"client_id": "run-c", "action": "nearby"},
                ),
                201,
            )
        assert run["status"] == "cancelled" and run["error"] == "cancelled"
        assert [s["key"] for s in run["steps"]] == ["load_trip", "candidates"]  # stopped after
        assert fake.calls == [] and run["ai_used"] is False and run["input_tokens"] is None
        assert await env.sql("SELECT status FROM orch.tasks") == [("cancelled",)]
        acc = await env.send(
            "a",
            "POST",
            f"{T}/{trip['id']}/suggestions/{run['id']}/accept",
            json={"items": [{"key": "c1"}]},
        )
        assert acc.status_code == 409 and acc.json()["detail"]["code"] == "cancelled"
        done = await _ok(
            await env.send("a", "POST", f"{T}/{trip['id']}/suggest/{run['id']}/cancel"), 202
        )
        assert done["cancel_requested"] is False and done["run"]["status"] == "cancelled"


async def test_review_is_grounded_on_the_computed_data(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        trip = await _trip_with_stops(env)
        good = {"review": "One stop on 2031-05-05 at the temple; no conflicts."}
        invented = {"review": "You will walk 37 km on day one."}
        fake = _install(env, [text_reply(json.dumps(invented)), text_reply(json.dumps(good))])
        await _consent(env)
        r = await env.send(
            "a",
            "POST",
            f"{T}/{trip['id']}/suggest",
            json={"client_id": "rv1", "action": "review_itinerary"},
        )
        assert r.status_code == 502 and r.json()["detail"]["code"] == "invalid_model_output"
        run = await _ok(
            await env.send(
                "a",
                "POST",
                f"{T}/{trip['id']}/suggest",
                json={"client_id": "rv2", "action": "review_itinerary"},
            ),
            201,
        )
        assert run["review"] == good["review"] and run["ai_used"]
        assert [s["key"] for s in run["steps"]] == ["load_trip", "analyse", "review"]
        sent = fake.calls[1]["messages"][0]["content"]
        assert "SECRET NOTE" not in sent and "Meenakshi Amman Temple" in sent
