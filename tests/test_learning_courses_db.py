"""The course builder against the test database (docs/51-learning.md). Claude is a scripted
fake. Request → syllabus job → approval → lessons one call each → sandbox results → publish →
study (evidence, resume) → revision that keeps concept ids → paths, archive, isolation."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import pytest
from sqlalchemy import func, select, text, update

from app.models.learning import (
    LearningAiInvocation,
    LearningCourse,
    LearningCourseJob,
    LearningCourseLesson,
)
from tests.fake_claude import text_reply
from tests.learning_course_fixtures import PLAN, core, exercises, j
from tests.test_finance_db import Env, EnvFactory, make_env  # noqa: F401
from tests.test_learning_ai_db import _install

pytestmark = pytest.mark.db
L = "/api/v1/learning"


async def _wait(env: Env, jid: str, who: str = "a") -> dict[str, Any]:
    for _ in range(200):
        job = (await env.get(who, f"{L}/courses/jobs/{jid}")).json()
        if job["status"] != "running":
            return job
        await asyncio.sleep(0.02)
    raise AssertionError("job did not finish")


async def _consent(env: Env, who: str = "a") -> None:
    r = await env.send(who, "PUT", f"{L}/preferences", json={"ai_enabled": True})
    assert r.status_code == 200


async def test_gated_before_any_call(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        fake = _install(env, [], enabled=False)
        r = await env.send("a", "POST", f"{L}/courses/plan", json={"request": "Learn Rust"})
        assert r.status_code == 503 and r.json()["detail"]["code"] == "learning_ai_disabled"
        fake = _install(env, [])
        r = await env.send("a", "POST", f"{L}/courses/plan", json={"request": "Learn Rust"})
        assert r.status_code == 403 and r.json()["detail"]["code"] == "consent_required"
        assert fake.calls == []
        cat = (await env.get("a", f"{L}/catalog")).json()
        assert len(cat["categories"]) == 18 and len(cat["technologies"]) > 100
        assert cat["levels"] == ["beginner", "intermediate", "advanced", "expert"]


async def test_full_flow(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        fake = _install(
            env,
            [
                text_reply("not json at all"),  # rejected once, asked again
                text_reply(j(PLAN), input_tokens=900, output_tokens=400),
                text_reply(j(core("map"))),
                text_reply(j(exercises("map", wrong_output=True))),
                text_reply(j(core("filter"))),
                text_reply(j(exercises("filter"))),
            ],
        )
        await _consent(env)
        r = await env.send(
            "a",
            "POST",
            f"{L}/courses/plan",
            json={"request": "teach me array methods", "client_id": "c-1", "voice": True},
        )
        assert r.status_code == 202, r.text
        job = await _wait(env, r.json()["id"])
        assert job["status"] == "needs_approval", job
        keys = [s["key"] for s in job["steps"]]
        assert keys[:2] == ["understand", "check"] and "duplicates" in keys and "review" in keys
        und = job["steps"][0]
        assert und["ai"]["model"] == "claude-haiku-5-5" and und["ai"]["input_tokens"] == 900
        cid = job["course_id"]
        c = (await env.get("a", f"{L}/courses/{cid}")).json()
        assert c["status"] == "draft" and c["run"] == "javascript" and c["lessons"] == []
        assert c["review"]["prerequisites"][0]["course_id"] is None
        assert c["review"]["sources"][0]["url"].startswith("https://developer.mozilla.org")

        # replaying the same request does not make a second course
        r = await env.send(
            "a", "POST", f"{L}/courses/plan", json={"request": "again", "client_id": "c-1"}
        )
        assert r.status_code == 409

        # edit before approving: reorder modules, rename, add a practice module
        r = await env.send(
            "a",
            "PATCH",
            f"{L}/courses/{cid}/plan",
            json={
                "modules": [{"key": "combine"}, {"key": "transform"}],
                "rename": [{"concept_id": "javascript.transform.map", "title": "Array map"}],
            },
        )
        assert r.status_code == 200, r.text
        assert [m["key"] for m in r.json()["plan"]["modules"]] == ["combine", "transform"]
        r = await env.send(
            "a",
            "PATCH",
            f"{L}/courses/{cid}/plan",
            json={"modules": [{"key": "transform"}, {"key": "combine"}]},
        )
        r = await env.send(
            "a",
            "PATCH",
            f"{L}/courses/{cid}/plan",
            json={"add_module": {"title": "Practice", "kind": "practice", "lessons": ["Chains"]}},
        )
        assert r.json()["plan"]["modules"][-1]["lessons"][0]["concept_id"] == (
            "javascript.practice.chains"
        )
        bad = await env.send(
            "a", "PATCH", f"{L}/courses/{cid}/plan", json={"modules": [{"key": "combine"}]}
        )
        assert bad.status_code == 422

        # approve: lessons appear, the first module is generated (two calls, one per lesson)
        r = await env.send("a", "POST", f"{L}/courses/{cid}/approve")
        assert r.status_code == 202, r.text
        job = await _wait(env, r.json()["id"])
        assert job["status"] == "done", job
        c = (await env.get("a", f"{L}/courses/{cid}")).json()
        st = {x["concept_id"]: x["status"] for x in c["lessons"]}
        assert st == {
            "javascript.transform.map": "generated",
            "javascript.transform.filter": "generated",
            "javascript.combine.reduce": "planned",
            "javascript.practice.chains": "planned",
        }
        # two calls per lesson (explanation, then exercises)
        assert c["availability"]["state"] == "none" and len(fake.calls) == 6
        lid = c["lessons"][0]["id"]
        les = (await env.get("a", f"{L}/courses/{cid}/lessons/{lid}")).json()
        assert les["title"] == "Array map"
        ck = les["checks"]
        assert ck["predict"]["status"] == "needs_run" and ck["fix"]["status"] == "needs_run"
        assert ck["check"]["status"] == "passed" and ck["broken"]["status"] == "failed"

        # nothing validated yet: nothing to publish
        r = await env.send("a", "POST", f"{L}/courses/{cid}/publish", json={})
        assert r.status_code == 409

        # the app ran the JavaScript: wrong expected output is corrected; the fix is proven
        r = await env.send(
            "a",
            "POST",
            f"{L}/courses/{cid}/lessons/{lid}/checks",
            json={
                "results": {
                    "predict": {"output": "2,3\n"},
                    "fix": {"solution_passed": True, "buggy_failed": True},
                }
            },
        )
        assert r.status_code == 200, r.text
        les = r.json()
        assert les["status"] == "validated"
        assert les["checks"]["predict"]["corrected_from"] == "9,9"
        assert next(e for e in les["content"]["exercises"] if e["id"] == "predict")["answer"] == (
            "2,3"
        )
        # stored, not just returned
        les = (await env.get("a", f"{L}/courses/{cid}/lessons/{lid}")).json()
        assert next(e for e in les["content"]["exercises"] if e["id"] == "predict")["answer"] == (
            "2,3"
        )
        r = await env.send("a", "POST", f"{L}/courses/{cid}/publish", json={})
        c = r.json()
        assert c["status"] == "published" and c["availability"]["state"] == "partial"
        assert c["availability"]["published"] == 1

        # study: evidence on the lesson's concept shows on the course; position is kept
        ev = {
            "client_id": "ev-000001",
            "concept": "javascript.transform.map",
            "pack_version": "1",
            "item_id": "predict",
            "activity": "predict_output",
            "mode": "exam",
            "outcome": "pass",
            "score": 1,
            "verified_by": "exact",
        }
        assert (await env.send("a", "POST", f"{L}/evidence", json=ev)).status_code == 201
        await env.send(
            "a",
            "POST",
            f"{L}/courses/{cid}/position",
            json={"concept_id": "javascript.transform.map"},
        )
        c = (await env.get("a", f"{L}/courses/{cid}")).json()
        assert c["last_concept"] == "javascript.transform.map"
        assert c["lessons"][0]["progress"]["evidence"] == 1

        # every model call is accounted for, never its content
        async with env.maker() as s:
            rows = (await s.scalars(select(LearningAiInvocation))).all()
        assert sorted(r.purpose for r in rows) == ["course_lesson"] * 4 + ["course_plan"] * 2
        assert any("by voice" in r.reason for r in rows)

        # another account sees none of it
        assert (await env.get("b", f"{L}/courses/{cid}")).status_code == 404
        assert (await env.get("b", f"{L}/courses")).json() == []


async def test_revision_keeps_ids_and_progress(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        revised = {
            **PLAN,
            "modules": [
                PLAN["modules"][0],
                {
                    "key": "search",
                    "title": "Searching",
                    "kind": "core",
                    "lessons": [
                        {"concept_id": "javascript.search.find", "title": "find", "summary": ""}
                    ],
                },
            ],
        }
        _install(
            env,
            [
                text_reply(j(PLAN)),
                text_reply(j(core("map"))),
                text_reply(j(exercises("map"))),
                text_reply(j(core("filter"))),
                text_reply(j(exercises("filter"))),
                text_reply(j({**revised, "technology": "python"})),
                text_reply(j(revised)),
                text_reply(
                    j(
                        {
                            "extras": [
                                {
                                    "kind": "example",
                                    "title": "Two arrays",
                                    "text": "Zip two arrays with map and the index.",
                                    "code": "a.map((x, i) => [x, b[i]])",
                                    "language": "javascript",
                                }
                            ]
                        }
                    )
                ),
            ],
        )
        await _consent(env)
        job = await _wait(
            env,
            (await env.send("a", "POST", f"{L}/courses/plan", json={"request": "arrays"})).json()[
                "id"
            ],
        )
        cid = job["course_id"]
        await _wait(env, (await env.send("a", "POST", f"{L}/courses/{cid}/approve")).json()["id"])

        r = await env.send(
            "a", "POST", f"{L}/courses/{cid}/revise", json={"request": "swap reduce for find"}
        )
        job = await _wait(env, r.json()["id"])
        assert job["status"] == "failed" and "python" in job["error"]
        r = await env.send(
            "a", "POST", f"{L}/courses/{cid}/revise", json={"request": "swap reduce for find"}
        )
        job = await _wait(env, r.json()["id"])
        assert job["status"] == "needs_approval"
        c = (await env.get("a", f"{L}/courses/{cid}")).json()
        assert c["pending_plan"]["_diff"] == {
            "added": ["javascript.search.find"],
            "dropped": ["javascript.combine.reduce"],
            "kept": 2,
        }
        before = {x["concept_id"]: x["id"] for x in c["lessons"]}
        c = (
            await env.send("a", "POST", f"{L}/courses/{cid}/revision", json={"accept": True})
        ).json()
        assert c["version"] == 2 and c["pending_plan"] is None
        after = {x["concept_id"]: (x["id"], x["status"]) for x in c["lessons"]}
        assert after["javascript.transform.map"][0] == before["javascript.transform.map"]
        assert after["javascript.transform.map"][1] == "generated"
        assert after["javascript.search.find"][1] == "planned"
        assert "javascript.combine.reduce" not in after

        lid = before["javascript.transform.map"]
        r = await env.send(
            "a", "POST", f"{L}/courses/{cid}/lessons/{lid}/more", json={"ask": "another example"}
        )
        job = await _wait(env, r.json()["id"])
        assert job["status"] == "done", job
        les = (await env.get("a", f"{L}/courses/{cid}/lessons/{lid}")).json()
        assert les["extras"][0]["title"] == "Two arrays" and les["extras"][0]["checked"] is False

        # paths and archive
        r = await env.send(
            "a", "POST", f"{L}/paths", json={"title": "Frontend", "course_ids": [cid]}
        )
        assert r.status_code == 201
        assert (
            await env.send("b", "POST", f"{L}/paths", json={"title": "x", "course_ids": [cid]})
        ).status_code == 422
        await env.send("a", "POST", f"{L}/courses/{cid}/archive", json={"archived": True})
        assert (await env.get("a", f"{L}/courses")).json() == []
        archived = (await env.get("a", f"{L}/courses?archived=true")).json()
        assert len(archived) == 1 and archived[0]["progress"]["lessons"] == 0


async def test_budget_fails_the_job(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        _install(env, [text_reply(j(PLAN))], budget="0")
        await _consent(env)
        r = await env.send("a", "POST", f"{L}/courses/plan", json={"request": "arrays"})
        job = await _wait(env, r.json()["id"])
        assert job["status"] == "failed" and job["error"] == "budget_exceeded"
        assert (await env.get("a", f"{L}/courses")).json() == []


async def test_export_and_delete_all_cover_courses(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        _install(env, [text_reply(j(PLAN))])
        await _consent(env)
        r = await env.send("a", "POST", f"{L}/courses/plan", json={"request": "arrays"})
        await _wait(env, r.json()["id"])
        ex = (await env.get("a", f"{L}/export")).json()
        assert ex["courses"][0]["title"] == PLAN["title"]
        r = await env.send("a", "DELETE", f"{L}/data", json={"confirm": "delete my learning data"})
        d = r.json()["deleted"]
        assert d["courses"] == 1 and d["course_jobs"] == 1
        assert (await env.get("a", f"{L}/courses")).json() == []


async def _approved(env: Env, fake_replies: list[Any]) -> str:
    """A course with its syllabus approved; `fake_replies` answer the lesson calls."""
    _install(env, [text_reply(j(PLAN)), *fake_replies])
    await _consent(env)
    r = await env.send("a", "POST", f"{L}/courses/plan", json={"request": "arrays"})
    cid = (await _wait(env, r.json()["id"]))["course_id"]
    return str(cid)


async def test_cut_off_answer_is_repaired_and_parts_are_kept(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        cut = text_reply('{"explanation": "map calls', stop_reason="max_tokens", output_tokens=4000)
        cid = await _approved(
            env,
            [
                cut,  # map core: cut off at the output limit → asked again, shorter
                text_reply(j(core("map"))),
                text_reply("not json"),  # map exercises: rejected twice → lesson failed
                text_reply("still not json"),
                text_reply(j(core("filter"))),
                text_reply(j(exercises("filter"))),
                text_reply(j(exercises("map"))),  # the retry: exercises only
            ],
        )
        job = await _wait(
            env, (await env.send("a", "POST", f"{L}/courses/{cid}/approve")).json()["id"]
        )
        assert job["status"] == "done"
        step = next(s for s in job["steps"] if s["key"] == "lesson:javascript.transform.map")
        assert step["status"] == "failed" and "explanation is saved" in step["detail"]
        assert step["ai"]["calls"] == 4 and step["ai"]["output_tokens"] >= 4000
        c = (await env.get("a", f"{L}/courses/{cid}")).json()
        st = {x["concept_id"]: x for x in c["lessons"]}
        assert st["javascript.transform.map"]["status"] == "failed"
        assert st["javascript.transform.filter"]["status"] == "generated"
        async with env.maker() as s:
            rows = (
                await s.scalars(
                    select(LearningAiInvocation).order_by(LearningAiInvocation.created_at)
                )
            ).all()
        assert next(r.outcome for r in rows if r.purpose == "course_lesson") == "invalid_output"
        # retry writes only the missing part (one call), the saved explanation is reused
        r = await env.send(
            "a",
            "POST",
            f"{L}/courses/{cid}/generate",
            json={"concepts": ["javascript.transform.map"]},
        )
        job = await _wait(env, r.json()["id"])
        assert job["status"] == "done", job
        assert any("reused" in s["detail"] for s in job["steps"])
        c = (await env.get("a", f"{L}/courses/{cid}")).json()
        assert {x["concept_id"]: x["status"] for x in c["lessons"]}[
            "javascript.transform.map"
        ] == "generated"


async def test_one_job_per_course_cancel_and_recovery(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        cid = await _approved(env, [])
        async with env.maker() as s, s.begin():
            c = await s.get(LearningCourse, uuid.UUID(cid))
            assert c is not None
            c.status = "building"
            for i, concept in enumerate(
                ["javascript.transform.map", "javascript.transform.filter"]
            ):
                s.add(
                    LearningCourseLesson(
                        user_id=c.user_id,
                        course_id=c.id,
                        concept_id=concept,
                        module_key="transform",
                        position=i + 1,
                        title=concept,
                        status="generating",
                    )
                )
            job = LearningCourseJob(
                user_id=c.user_id, course_id=c.id, kind="lessons", status="running", steps=[]
            )
            s.add(job)
        # a job is running: another is refused and the app is told which one to follow
        r = await env.send("a", "POST", f"{L}/courses/{cid}/generate", json={"module": "transform"})
        assert r.status_code == 409 and r.json()["detail"]["code"] == "job_running"
        jid = r.json()["detail"]["job_id"]
        assert jid == str(job.id)
        r = await env.send("a", "POST", f"{L}/courses/jobs/{jid}/cancel")
        assert r.status_code == 200 and r.json()["cancel_requested"] is True
        # its process is gone (no heartbeat): it reads as interrupted and its lessons can be retried
        async with env.maker() as s, s.begin():
            await s.execute(
                update(LearningCourseJob)
                .where(LearningCourseJob.id == job.id)
                .values(updated_at=func.now() - text("interval '10 minutes'"))
            )
        j2 = (await env.get("a", f"{L}/courses/jobs/{jid}")).json()
        assert j2["status"] == "failed" and j2["error"].startswith("interrupted")
        c2 = (await env.get("a", f"{L}/courses/{cid}")).json()
        assert {x["status"] for x in c2["lessons"]} == {"failed"}
        assert (await env.get("b", f"{L}/courses/jobs/{jid}")).status_code == 404


async def test_packs_enroll_without_ai(
    make_env: EnvFactory,  # noqa: F811
    tmp_path: Any,
    monkeypatch: Any,
) -> None:
    from app.learning import packs as pk
    from tests.learning_course_fixtures import arrays_pack

    pack = arrays_pack()
    (tmp_path / "arrays-pack.json").write_text(json.dumps(pack))
    monkeypatch.setattr(pk, "PACK_DIR", tmp_path)
    pk.all_packs.cache_clear()
    try:
        async with make_env() as env:
            fake = _install(env, [], enabled=False)  # AI off: packs need none
            packs = (await env.get("a", f"{L}/packs")).json()
            assert [p["id"] for p in packs] == ["arrays-pack"] and packs[0]["course_id"] is None
            assert packs[0]["lessons"] == 1 and packs[0]["runs_here"] is True
            r = await env.send("a", "POST", f"{L}/packs/arrays-pack/enroll")
            assert r.status_code == 200, r.text
            c = r.json()
            assert (
                c["source"] == "pack"
                and c["status"] == "published"
                and c["availability"]["state"] == "full"
            )
            assert all(v["status"] == "passed" for v in c["lessons"][0]["checks"].values())
            again = (await env.send("a", "POST", f"{L}/packs/arrays-pack/enroll")).json()
            assert again["id"] == c["id"]
            assert (
                await env.send(
                    "a",
                    "PATCH",
                    f"{L}/courses/{c['id']}/plan",
                    json={"remove": ["javascript.transform.map"]},
                )
            ).status_code == 409
            lid = c["lessons"][0]["id"]
            # a new pack version: lesson ids (and so progress) stay
            pack["version"] = "1.1.0"
            pack["modules"][0]["lessons"][0]["title"] = "map, again"
            (tmp_path / "arrays-pack.json").write_text(json.dumps(pack))
            pk.all_packs.cache_clear()
            assert (await env.get("a", f"{L}/courses/{c['id']}")).json()["pack_update"] == "1.1.0"
            u = (await env.send("a", "POST", f"{L}/courses/{c['id']}/pack-update")).json()
            assert (
                u["pack_version"] == "1.1.0"
                and u["lessons"][0]["id"] == lid
                and u["lessons"][0]["title"] == "map, again"
            )
            assert fake.calls == []
            assert (await env.get("b", f"{L}/packs")).json()[0]["course_id"] is None
    finally:
        pk.all_packs.cache_clear()
