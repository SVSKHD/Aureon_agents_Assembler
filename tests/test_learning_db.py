"""Learning Studio against the test database (docs/51-learning.md): evidence with replays and
before/after state, mastery and the dashboard computed from evidence only, Memory Lab cards
with spaced-repetition reviews, preferences, export, delete-all and isolation between accounts."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import update

from app.models.learning import LearningEvidence
from tests.test_finance_db import Env, EnvFactory, make_env  # noqa: F401

pytestmark = pytest.mark.db
L = "/api/v1/learning"


async def _ok(r: Any, code: int = 200) -> Any:
    assert r.status_code == code, r.text
    return r.json() if r.content else None


def _ev(cid: str, activity: str = "build", item: str = "i1", **kw: Any) -> dict[str, Any]:
    return {
        "client_id": cid,
        "concept": "javascript.arrays.map",
        "pack_version": "1.0",
        "item_id": item,
        "activity": activity,
        "outcome": "pass",
        "score": 1.0,
        "verified_by": "tests",
        **kw,
    }


def _today() -> str:
    return datetime.now(UTC).date().isoformat()


async def test_empty_dashboard_shows_no_numbers(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        p = await _ok(await env.get("a", f"{L}/progress"))
        assert p["cards_due"] == 0 and p["packs"] == {} and p["recent"] == []
        assert {i["key"] for i in p["indicators"]} >= {
            "understanding",
            "coding_accuracy",
            "weekly_improvement",
        }
        assert all(i["value"] is None and i["n"] == 0 for i in p["indicators"])


async def test_evidence_replay_and_state_change(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        r = await _ok(await env.send("a", "POST", f"{L}/evidence", json=_ev("ev-00001")), 201)
        assert r["replayed"] is False
        assert r["before"]["level"] == "new" and r["after"]["level"] == "learning"
        assert r["after"]["skills"]["application"] == {"value": 1.0, "n": 1}
        assert r["evidence"]["skill"] == "application" and r["evidence"]["credit"] == 1.0
        again = await _ok(await env.send("a", "POST", f"{L}/evidence", json=_ev("ev-00001")), 201)
        assert again["replayed"] is True and again["evidence"]["id"] == r["evidence"]["id"]
        hinted = await _ok(
            await env.send(
                "a", "POST", f"{L}/evidence", json=_ev("ev-00002", hints_used=2, item="i2")
            ),
            201,
        )
        assert hinted["evidence"]["credit"] == 0.6 and "2 hints used" in hinted["evidence"]["why"]
        page = await _ok(await env.get("a", f"{L}/evidence?concept=javascript.arrays.map"))
        assert page["total"] == 2
        d = await _ok(await env.get("a", f"{L}/concepts/javascript.arrays.map"))
        assert d["evidence"] == 2 and len(d["history"]) == 2 and d["level"] == "learning"
        assert any("two different problems" not in m for m in d["missing"])
        # the other account sees nothing
        assert (await _ok(await env.get("b", f"{L}/evidence")))["total"] == 0
        assert (await _ok(await env.get("b", f"{L}/concepts/javascript.arrays.map")))[
            "level"
        ] == "new"


async def test_evidence_validation(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        bad = [
            _ev("ev-bad-001", verified_by="self"),  # only flashcards may be self-graded
            _ev("ev-bad-002", activity="watch_video"),
            _ev("ev-bad-003", score=1.5),
            _ev("ev-bad-004", concept="JavaScript"),
            _ev("ev-bad-005", detail={"x": "y" * 3000}),
            {**_ev("ev-bad-006"), "skill": "application"},  # the server decides the skill
        ]
        for body in bad:
            assert (await env.send("a", "POST", f"{L}/evidence", json=body)).status_code == 422, (
                body
            )


async def test_mastery_and_dashboard_from_evidence(make_env: EnvFactory, db_clean: str) -> None:  # noqa: F811
    async with make_env() as env:
        rows = [
            _ev("m-000001", "concept_check"),
            _ev("m-000002", "flashcard", verified_by="exact"),
            _ev("m-000003", "build", item="a"),
            _ev("m-000004", "fix_bug", item="b"),
            _ev("m-000005", "write_from_memory", item="c", verified_by="exact"),
        ]
        for b in rows:
            await _ok(await env.send("a", "POST", f"{L}/evidence", json=b), 201)
        st = await _ok(await env.get("a", f"{L}/concepts/javascript.arrays.map"))
        assert st["level"] == "proficient"  # all on one day: no retention yet
        assert any("days after first learning" in m for m in st["missing"])
        # age the first three rows by ten days: the last two are now later, independent recall
        from sqlalchemy.ext.asyncio import create_async_engine

        eng = create_async_engine(db_clean)
        async with eng.begin() as c:
            await c.execute(
                update(LearningEvidence)
                .where(LearningEvidence.client_id.in_(["m-000001", "m-000002", "m-000003"]))
                .values(created_at=datetime.now(UTC) - timedelta(days=10))
            )
        await eng.dispose()
        st = await _ok(await env.get("a", f"{L}/concepts/javascript.arrays.map"))
        assert st["level"] == "mastered", st["missing"]
        p = await _ok(await env.get("a", f"{L}/progress"))
        ind = {i["key"]: i for i in p["indicators"]}
        assert ind["mastery"]["value"] == 1.0 and ind["mastery"]["n"] == 1
        assert ind["coding_accuracy"]["value"] == 1.0 and ind["coding_accuracy"]["n"] == 2
        assert p["packs"] == {
            "javascript": {"learning": 0, "practising": 0, "proficient": 0, "mastered": 1}
        }
        cs = await _ok(await env.get("a", f"{L}/concepts?pack=javascript"))
        assert [c["concept"] for c in cs] == ["javascript.arrays.map"]


async def test_cards_and_reviews(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        body = {
            "client_id": "card-0001",
            "concept": "javascript.arrays.map",
            "kind": "syntax",
            "front": "Signature of Array.prototype.map",
            "back": "arr.map((el, i, arr) => …, thisArg?)",
            "on": _today(),
        }
        c = await _ok(await env.send("a", "POST", f"{L}/cards", json=body), 201)
        assert c["stage"] == 0 and c["due_on"] == _today()
        assert (await _ok(await env.send("a", "POST", f"{L}/cards", json=body), 201))["id"] == c[
            "id"
        ]
        assert (
            await env.send(
                "a",
                "POST",
                f"{L}/cards",
                json={**body, "client_id": "card-0002", "on": "2000-01-01"},
            )
        ).status_code == 422
        due = await _ok(await env.get("a", f"{L}/cards?due_on={_today()}"))
        assert due["total"] == 1
        rv = {"client_id": "rev-00001", "grade": "good", "on": _today(), "pack_version": "1.0"}
        r = await _ok(await env.send("a", "POST", f"{L}/cards/{c['id']}/review", json=rv))
        assert (
            r["card"]["stage"] == 1 and r["card"]["interval_days"] == 1 and r["card"]["reps"] == 1
        )
        assert r["evidence"]["activity"] == "flashcard" and r["evidence"]["verified_by"] == "self"
        replay = await _ok(await env.send("a", "POST", f"{L}/cards/{c['id']}/review", json=rv))
        assert replay["replayed"] is True and replay["card"]["reps"] == 1
        assert (await _ok(await env.get("a", f"{L}/cards?due_on={_today()}")))["total"] == 0
        p = await _ok(await env.get("a", f"{L}/progress"))
        assert {i["key"]: i for i in p["indicators"]}["revision_performance"]["value"] == 1.0
        assert p["cards_total"] == 1 and p["cards_due"] == 0
        # another account can't touch it
        assert (
            await env.send(
                "b", "POST", f"{L}/cards/{c['id']}/review", json={**rv, "client_id": "rev-00002"}
            )
        ).status_code == 404
        assert (await env.send("b", "DELETE", f"{L}/cards/{c['id']}")).status_code == 404
        e = await _ok(
            await env.send("a", "PATCH", f"{L}/cards/{c['id']}", json={"back": "arr.map(fn)"})
        )
        assert e["back"] == "arr.map(fn)"
        assert (await env.send("a", "DELETE", f"{L}/cards/{c['id']}")).status_code == 204
        assert (await _ok(await env.get("a", f"{L}/cards")))["total"] == 0


async def test_preferences_export_and_delete_all(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        p = await _ok(await env.get("a", f"{L}/preferences"))
        assert p["intervals"] == [1, 3, 7, 14, 30, 60] and p["ai_enabled"] is False
        p = await _ok(
            await env.send(
                "a",
                "PUT",
                f"{L}/preferences",
                json={"intervals": [1, 2, 5], "ai_enabled": True, "mentor_language": "te"},
            )
        )
        assert (
            p["intervals"] == [1, 2, 5]
            and p["ai_enabled"]
            and p["ai_enabled_at"]
            and p["mentor_language"] == "te"
        )
        assert (
            await env.send("a", "PUT", f"{L}/preferences", json={"intervals": [3, 2]})
        ).status_code == 422
        card = {
            "concept": "python.loops.for",
            "kind": "syntax",
            "front": "for",
            "back": "for x in xs:",
            "on": _today(),
        }
        c = await _ok(await env.send("a", "POST", f"{L}/cards", json=card), 201)
        r = await _ok(
            await env.send(
                "a",
                "POST",
                f"{L}/cards/{c['id']}/review",
                json={
                    "client_id": "rev-x0001",
                    "grade": "good",
                    "on": _today(),
                    "pack_version": "1.0",
                },
            )
        )
        assert r["card"]["interval_days"] == 1  # stage 1 of the custom [1, 2, 5]
        await _ok(await env.send("a", "POST", f"{L}/evidence", json=_ev("ex-00001")), 201)
        x = await _ok(await env.get("a", f"{L}/export"))
        assert (
            len(x["evidence"]) == 2
            and len(x["cards"]) == 1
            and x["preferences"]["mentor_language"] == "te"
        )
        assert (
            await env.send("a", "DELETE", f"{L}/data", json={"confirm": "yes"})
        ).status_code == 422
        d = await _ok(
            await env.send("a", "DELETE", f"{L}/data", json={"confirm": "delete my learning data"})
        )
        assert (
            d["deleted"]["evidence"] == 2
            and d["deleted"]["cards"] == 1
            and d["deleted"]["preferences"] == 1
        )
        assert (await _ok(await env.get("a", f"{L}/evidence")))["total"] == 0
