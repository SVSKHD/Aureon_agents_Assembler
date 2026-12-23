"""Fitness API against the test database (docs/49-fitness.md): CRUD, versions, the session
state machine, the active workout across logins, records, stats, sync, export, delete-all,
idempotent replays, and isolation between two users (admins get no extra visibility)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import DBAPIError

from tests.test_finance_db import PASSWORD, Env, EnvFactory, make_env  # noqa: F401

pytestmark = pytest.mark.db
F = "/api/v1/fitness"
SQUAT, BENCH, CURL = (
    "cat:Barbell_Squat",
    "cat:Barbell_Bench_Press_-_Medium_Grip",
    "cat:Barbell_Curl",
)


def _day(days_ago: int) -> datetime:
    return datetime.now(UTC).replace(microsecond=0) - timedelta(days=days_ago)


async def _ok(r: Any, code: int = 200) -> Any:
    assert r.status_code == code, r.text
    return r.json() if r.content else None


async def _workout(
    env: Env,
    who: str,
    cid: str,
    sets: list[tuple[str, int, float | None]],
    *,
    days_ago: int = 1,
    routine_id: str | None = None,
    finish: str | None = "complete",
) -> dict[str, Any]:
    """A workout started `days_ago` days back with completed sets (ref, reps, kg)."""
    body: dict[str, Any] = {"client_id": cid, "started_at": _day(days_ago).isoformat()}
    if routine_id:
        body["routine_id"] = routine_id
    sess = await _ok(await env.send(who, "POST", f"{F}/sessions", json=body), 201)
    batch = [
        {
            "client_id": f"{cid}-{i}",
            "exercise_ref": ref,
            "reps": reps,
            "weight_kg": kg,
            "set_index": i,
            "completed": True,
            "completed_at": (_day(days_ago) + timedelta(minutes=i + 1)).isoformat(),
        }
        for i, (ref, reps, kg) in enumerate(sets)
    ]
    if batch:
        await _ok(
            await env.send(who, "POST", f"{F}/sessions/{sess['id']}/sets", json={"sets": batch}),
            201,
        )
    if finish:
        sess = await _ok(
            await env.send(
                who,
                "PATCH",
                f"{F}/sessions/{sess['id']}",
                json={"version": sess["version"], "action": finish},
            )
        )
        # A realistic end time: 50 minutes after it started.
        sess = await _ok(
            await env.send(
                who,
                "PATCH",
                f"{F}/sessions/{sess['id']}",
                json={
                    "version": sess["version"],
                    "ended_at": (_day(days_ago) + timedelta(minutes=50)).isoformat(),
                },
            )
        )
    return dict(sess)


# --- CRUD ---------------------------------------------------------------------------------------


async def test_exercises_routines_programs_crud_versions_and_validation(
    make_env: EnvFactory,  # noqa: F811
) -> None:
    async with make_env() as env:
        assert (
            await env.clients["a"].post(f"{F}/exercises", json={"name": "x"})
        ).status_code == 403
        ex = await _ok(
            await env.send(
                "a",
                "POST",
                f"{F}/exercises",
                json={
                    "client_id": "ex-1",
                    "name": " Landmine press ",
                    "category": "strength",
                    "equipment": ["barbell"],
                    "primary_muscles": ["shoulders", "shoulders"],
                    "based_on": "cat:Standing_Military_Press",
                },
            ),
            201,
        )
        assert ex["name"] == "Landmine press" and ex["primary_muscles"] == ["shoulders"]
        assert ex["ref"] == f"custom:{ex['id']}"
        again = await _ok(
            await env.send(
                "a", "POST", f"{F}/exercises", json={"client_id": "ex-1", "name": "Other"}
            ),
            201,
        )
        assert again["id"] == ex["id"] and again["name"] == "Landmine press"  # replay
        bad = await env.send(
            "a", "POST", f"{F}/exercises", json={"name": "y", "based_on": "cat:Nope"}
        )
        assert bad.status_code == 422 and bad.json()["detail"]["code"] == "unknown_exercise"
        r = await _ok(
            await env.send(
                "a", "PATCH", f"{F}/exercises/{ex['id']}", json={"description": "Half-kneeling"}
            )
        )
        assert r["description"] == "Half-kneeling"

        items = [
            {"exercise_ref": BENCH, "position": 0, "sets": 3, "reps_min": 6, "reps_max": 8},
            {
                "exercise_ref": ex["ref"],
                "position": 1,
                "group_key": "A",
                "drop_sets": [{"weight_pct": 80, "reps": 8}],
            },
        ]
        rt = await _ok(
            await env.send(
                "a", "POST", f"{F}/routines", json={"name": "Push", "kind": "push", "items": items}
            ),
            201,
        )
        assert rt["version"] == 1 and [i["exercise_ref"] for i in rt["items"]] == [BENCH, ex["ref"]]
        r = await env.send(
            "a",
            "POST",
            f"{F}/routines",
            json={"name": "Bad", "items": [{"exercise_ref": "cat:Nope"}]},
        )
        assert r.status_code == 422 and r.json()["detail"]["code"] == "unknown_exercise"
        b_ex = await _ok(await env.send("b", "POST", f"{F}/exercises", json={"name": "B's"}), 201)
        r = await env.send(
            "a",
            "POST",
            f"{F}/routines",
            json={"name": "Steal", "items": [{"exercise_ref": b_ex["ref"]}]},
        )
        assert r.status_code == 422  # another user's custom exercise is not usable
        rt2 = await _ok(
            await env.send(
                "a", "PATCH", f"{F}/routines/{rt['id']}", json={"version": 1, "name": "Push A"}
            )
        )
        assert rt2["version"] == 2
        stale = await env.send(
            "a", "PATCH", f"{F}/routines/{rt['id']}", json={"version": 1, "name": "Late"}
        )
        assert stale.status_code == 409 and stale.json()["detail"] == {
            "code": "stale_version",
            "message": stale.json()["detail"]["message"],
            "version": 2,
        }

        pr = await _ok(
            await env.send(
                "a",
                "POST",
                f"{F}/programs",
                json={
                    "name": "Two a week",
                    "kind": "custom",
                    "starts_on": "2025-03-03",
                    "weeks": 4,
                    "schedule": [{"weekday": 0, "routine_id": rt["id"]}, {"weekday": 3}],
                    "rest_policy": {"min_rest_days_same_muscle": 1},
                },
            ),
            201,
        )
        assert pr["schedule"] == [
            {"weekday": 0, "routine_id": rt["id"]},
            {"weekday": 3, "routine_id": None},
        ]
        viol = await env.send(
            "a",
            "PATCH",
            f"{F}/programs/{pr['id']}",
            json={
                "version": 1,
                "schedule": [
                    {"weekday": 0, "routine_id": rt["id"]},
                    {"weekday": 1, "routine_id": rt["id"]},
                ],
            },
        )
        assert viol.status_code == 422 and viol.json()["detail"]["code"] == "rest_policy_violation"

        made = await _ok(
            await env.send(
                "a",
                "POST",
                f"{F}/programs/{pr['id']}/schedule",
                json={"from": "2025-03-03", "weeks": 1, "start_time": "07:30"},
            ),
            201,
        )
        days = [(x["scheduled_on"], x["kind"]) for x in made["items"]]
        assert len(days) == 7 and days[0] == ("2025-03-03", "workout")  # Monday = 0
        assert sum(k == "workout" for _, k in days) == 1  # Thursday has no routine: rest
        assert (
            made["items"][0]["start_time"] == "07:30" and made["items"][0]["routine_id"] == rt["id"]
        )
        again = await _ok(
            await env.send(
                "a",
                "POST",
                f"{F}/programs/{pr['id']}/schedule",
                json={"from": "2025-03-03", "weeks": 1},
            ),
            201,
        )
        assert again["items"] == []  # deterministic: nothing new
        listed = await _ok(await env.get("a", f"{F}/schedule?from=2025-03-01&to=2025-03-31"))
        assert len(listed["items"]) == 7
        sid = listed["items"][0]["id"]
        doc = str(uuid.uuid4())
        x = await _ok(
            await env.send(
                "a",
                "PATCH",
                f"{F}/schedule/{sid}",
                json={"calendar_doc_id": doc, "status": "skipped"},
            )
        )
        assert (x["calendar_doc_id"], x["status"]) == (doc, "skipped")

        tpl = await _ok(
            await env.send("a", "POST", f"{F}/routines/templates/ppl", json={"client_id": "tpl"}),
            201,
        )
        assert [r["kind"] for r in tpl["items"]] == ["push", "pull", "legs"]
        tpl2 = await _ok(
            await env.send("a", "POST", f"{F}/routines/templates/ppl", json={"client_id": "tpl"}),
            201,
        )
        assert [r["id"] for r in tpl2["items"]] == [r["id"] for r in tpl["items"]]
        ul = await _ok(await env.send("a", "POST", f"{F}/routines/templates/upper_lower"), 201)
        assert len(ul["items"]) == 2
        assert (await env.send("a", "POST", f"{F}/routines/templates/bro_split")).status_code == 422

        assert (await env.send("a", "DELETE", f"{F}/routines/{rt['id']}")).status_code == 204
        assert (await env.get("a", f"{F}/routines/{rt['id']}")).status_code == 404
        assert (await env.send("a", "DELETE", f"{F}/exercises/{ex['id']}")).status_code == 204
        assert (await env.get("a", f"{F}/exercises")).json()["total"] == 0

        fav = await _ok(await env.send("a", "PUT", f"{F}/favorites/{SQUAT}"))
        assert fav["ref"] == SQUAT
        await _ok(await env.send("a", "PUT", f"{F}/favorites/{SQUAT}"))  # idempotent
        assert len((await env.get("a", f"{F}/favorites")).json()["items"]) == 1
        assert (await env.send("a", "PUT", f"{F}/favorites/cat:Nope")).status_code == 422
        assert (await env.send("a", "DELETE", f"{F}/favorites/{SQUAT}")).status_code == 204
        assert (await env.send("a", "DELETE", f"{F}/favorites/{SQUAT}")).status_code == 204

        meta = await _ok(await env.get("a", f"{F}/catalogue/meta"))
        assert meta["count"] == 897 and meta["version"].startswith("a304abf")


async def test_body_metrics(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        b = await _ok(
            await env.send(
                "a",
                "POST",
                f"{F}/body",
                json={
                    "client_id": "w1",
                    "measured_at": _day(2).isoformat(),
                    "kind": "bodyweight",
                    "value": 72.456,
                    "unit": "kg",
                },
            ),
            201,
        )
        assert b["value"] == 72.46 and b["source"] == "manual"
        bad = await env.send(
            "a",
            "POST",
            f"{F}/body",
            json={"measured_at": _day(1).isoformat(), "kind": "waist", "value": 80, "unit": "kg"},
        )
        assert bad.status_code == 422 and bad.json()["detail"]["code"] == "invalid_unit"
        await _ok(
            await env.send(
                "a",
                "POST",
                f"{F}/body",
                json={
                    "measured_at": _day(1).isoformat(),
                    "kind": "waist",
                    "value": 80,
                    "unit": "cm",
                    "source": "healthkit",
                },
            ),
            201,
        )
        page = await _ok(await env.get("a", f"{F}/body?kind=bodyweight"))
        assert page["total"] == 1
        r = await _ok(await env.send("a", "PATCH", f"{F}/body/{b['id']}", json={"value": 72}))
        assert r["value"] == 72
        assert (await env.send("a", "DELETE", f"{F}/body/{b['id']}")).status_code == 204
        assert (await env.get("a", f"{F}/body")).json()["total"] == 1


# --- isolation ----------------------------------------------------------------------------------


async def test_every_endpoint_is_404_for_another_user_and_admin(
    make_env: EnvFactory,  # noqa: F811
) -> None:
    async with make_env() as env:
        ex = await _ok(await env.send("a", "POST", f"{F}/exercises", json={"name": "Mine"}), 201)
        rt = await _ok(
            await env.send(
                "a", "POST", f"{F}/routines", json={"name": "R", "items": [{"exercise_ref": SQUAT}]}
            ),
            201,
        )
        pr = await _ok(
            await env.send(
                "a",
                "POST",
                f"{F}/programs",
                json={
                    "name": "P",
                    "starts_on": "2025-03-03",
                    "schedule": [{"weekday": 0, "routine_id": rt["id"]}],
                },
            ),
            201,
        )
        sc = await _ok(
            await env.send("a", "POST", f"{F}/schedule", json={"scheduled_on": "2025-03-04"}), 201
        )
        se = await _ok(await env.send("a", "POST", f"{F}/sessions", json={"client_id": "s1"}), 201)
        st = await _ok(
            await env.send(
                "a",
                "POST",
                f"{F}/sessions/{se['id']}/sets",
                json={"client_id": "x1", "exercise_ref": SQUAT},
            ),
            201,
        )
        bm = await _ok(
            await env.send(
                "a",
                "POST",
                f"{F}/body",
                json={
                    "measured_at": _day(1).isoformat(),
                    "kind": "bodyweight",
                    "value": 70,
                    "unit": "kg",
                },
            ),
            201,
        )
        sid = se["id"]
        checks: list[tuple[str, str, dict[str, Any] | None]] = [
            ("GET", f"/exercises/{ex['id']}", None),
            ("PATCH", f"/exercises/{ex['id']}", {"name": "Theirs"}),
            ("DELETE", f"/exercises/{ex['id']}", None),
            ("GET", f"/routines/{rt['id']}", None),
            ("PATCH", f"/routines/{rt['id']}", {"version": 1, "name": "x"}),
            ("DELETE", f"/routines/{rt['id']}", None),
            ("GET", f"/programs/{pr['id']}", None),
            ("PATCH", f"/programs/{pr['id']}", {"version": 1, "name": "x"}),
            ("DELETE", f"/programs/{pr['id']}", None),
            ("POST", f"/programs/{pr['id']}/schedule", {"from": "2025-03-03", "weeks": 1}),
            ("PATCH", f"/schedule/{sc['id']}", {"status": "done"}),
            ("DELETE", f"/schedule/{sc['id']}", None),
            ("GET", f"/sessions/{sid}", None),
            ("PATCH", f"/sessions/{sid}", {"version": 1, "action": "pause"}),
            ("DELETE", f"/sessions/{sid}", None),
            ("POST", f"/sessions/{sid}/sets", {"client_id": "evil", "exercise_ref": SQUAT}),
            ("PATCH", f"/sessions/{sid}/sets/{st['id']}", {"reps": 99}),
            ("DELETE", f"/sessions/{sid}/sets/{st['id']}", None),
            ("PUT", "/sessions/active/state", {"session_id": sid, "version": 0, "state": {}}),
            ("PATCH", f"/body/{bm['id']}", {"value": 1}),
            ("DELETE", f"/body/{bm['id']}", None),
            ("POST", "/sessions", {"client_id": "b1", "routine_id": rt["id"]}),
            ("POST", "/sessions", {"client_id": "b2", "scheduled_id": sc["id"]}),
            ("POST", "/schedule", {"scheduled_on": "2025-03-05", "routine_id": rt["id"]}),
        ]
        for who in ("b", "admin"):
            for method, path, body in checks:
                r = await (
                    env.get(who, F + path)
                    if method == "GET"
                    else env.send(who, method, F + path, json=body)
                )
                assert r.status_code == 404, (who, method, path, r.status_code, r.text)
                assert r.json()["detail"]["code"] in ("not_found", "routine_not_found")
            for path in ("/exercises", "/routines", "/programs", "/sessions", "/body"):
                assert (await env.get(who, F + path)).json()["total"] == 0, (who, path)
            assert (await env.get(who, f"{F}/schedule?from=2025-03-01&to=2025-03-31")).json() == {
                "items": []
            }
            assert (await env.get(who, f"{F}/sessions/active")).status_code == 204
            assert (await env.get(who, f"{F}/records")).json() == {"items": []}
            hist = await env.get(who, f"{F}/exercises/history?ref={SQUAT}")
            assert hist.json() == {"items": []}
            ch = (await env.get(who, f"{F}/changes?since=2000-01-01T00:00:00Z")).json()
            assert all(
                ch[k] == []
                for k in (
                    "exercises",
                    "routines",
                    "programs",
                    "schedule",
                    "sessions",
                    "sets",
                    "body",
                    "deleted",
                )
            )
        # Nothing of A's changed.
        assert (await env.get("a", f"{F}/sessions/{sid}")).json()["sets"][0]["reps"] is None
        assert (await env.get("a", f"{F}/exercises/{ex['id']}")).json()["name"] == "Mine"


async def test_composite_fk_blocks_a_set_on_another_users_session(
    make_env: EnvFactory,  # noqa: F811
) -> None:
    async with make_env() as env:
        se = await _ok(await env.send("a", "POST", f"{F}/sessions", json={"client_id": "s"}), 201)
        with pytest.raises(DBAPIError, match="fk_session_sets_session_id_user_id_sessions"):
            await env.sql(
                "INSERT INTO fitness.session_sets (session_id, user_id, client_id, exercise_ref,"
                " exercise_name) VALUES (:s, :u, 'x', 'cat:Plank', 'Plank')",
                s=se["id"],
                u=env.ids["b"],
            )
        with pytest.raises(DBAPIError, match="fk_active_state_session_id_user_id_sessions"):
            await env.sql(
                "INSERT INTO fitness.active_state (user_id, session_id) VALUES (:u, :s)",
                s=se["id"],
                u=env.ids["b"],
            )
        # One unfinished session per user, also in SQL.
        with pytest.raises(DBAPIError, match="uq_fitness_sessions_one_unfinished"):
            await env.sql(
                "INSERT INTO fitness.sessions (user_id, name) VALUES (:u, 'second')",
                u=env.ids["a"],
            )


# --- sessions -----------------------------------------------------------------------------------


async def test_session_state_machine_and_pause_accounting(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        se = await _ok(await env.send("a", "POST", f"{F}/sessions", json={"client_id": "s1"}), 201)
        assert (se["status"], se["name"], se["version"]) == ("active", "Workout", 1)
        clash = await env.send("a", "POST", f"{F}/sessions", json={"client_id": "s2"})
        assert clash.status_code == 409
        assert clash.json()["detail"]["code"] == "active_session_exists"
        assert clash.json()["detail"]["session_id"] == se["id"]
        replay = await _ok(
            await env.send("a", "POST", f"{F}/sessions", json={"client_id": "s1"}), 201
        )
        assert replay["id"] == se["id"]
        # B can have its own workout at the same time.
        await _ok(await env.send("b", "POST", f"{F}/sessions", json={"client_id": "s1"}), 201)

        url = f"{F}/sessions/{se['id']}"
        bad = await env.send("a", "PATCH", url, json={"version": 1, "action": "resume"})
        assert bad.status_code == 409 and bad.json()["detail"]["code"] == "invalid_transition"
        p = await _ok(await env.send("a", "PATCH", url, json={"version": 1, "action": "pause"}))
        assert p["status"] == "paused" and p["paused_at"] is not None
        # Ten minutes paused (moved back in the DB instead of sleeping).
        await env.sql(
            "UPDATE fitness.sessions SET paused_at = paused_at - interval '600 seconds',"
            " started_at = started_at - interval '1 hour' WHERE id = :i",
            i=se["id"],
        )
        r = await _ok(await env.send("a", "PATCH", url, json={"version": 2, "action": "resume"}))
        assert r["status"] == "active" and 600 <= r["paused_seconds"] <= 605
        stale = await env.send("a", "PATCH", url, json={"version": 2, "action": "complete"})
        assert stale.status_code == 409 and stale.json()["detail"]["code"] == "stale_version"
        early = await env.send(
            "a", "PATCH", url, json={"version": 3, "ended_at": _day(0).isoformat()}
        )
        assert early.status_code == 422 and early.json()["detail"]["code"] == "not_finished"
        done = await _ok(
            await env.send(
                "a", "PATCH", url, json={"version": 3, "action": "complete", "notes": "good"}
            )
        )
        assert done["status"] == "completed" and done["ended_at"] and done["notes"] == "good"
        nope = await env.send("a", "PATCH", url, json={"version": 4, "action": "abandon"})
        assert nope.status_code == 409
        # History edit: the end time; it cannot be before the start.
        wrong = await env.send(
            "a",
            "PATCH",
            url,
            json={
                "version": 4,
                "ended_at": (
                    datetime.fromisoformat(done["started_at"]) - timedelta(minutes=1)
                ).isoformat(),
            },
        )
        assert wrong.status_code == 422 and wrong.json()["detail"]["code"] == "invalid_times"
        # A new workout can start once the first is finished.
        await _ok(await env.send("a", "POST", f"{F}/sessions", json={"client_id": "s3"}), 201)
        page = await _ok(await env.get("a", f"{F}/sessions?status=completed"))
        assert [x["id"] for x in page["items"]] == [se["id"]]


async def test_active_session_state_survives_a_new_login(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        assert (await env.get("a", f"{F}/sessions/active")).status_code == 204
        se = await _ok(await env.send("a", "POST", f"{F}/sessions", json={"client_id": "s"}), 201)
        await _ok(
            await env.send(
                "a",
                "POST",
                f"{F}/sessions/{se['id']}/sets",
                json={
                    "client_id": "c1",
                    "exercise_ref": SQUAT,
                    "reps": 5,
                    "weight_kg": 100,
                    "completed": True,
                },
            ),
            201,
        )
        put = f"{F}/sessions/active/state"
        state = {
            "rest_ends_at": "2025-03-03T10:05:00Z",
            "cursor": {"exercise": 0, "set": 1},
            "unsent": {"reps": "8"},
        }
        s1 = await _ok(
            await env.send(
                "a",
                "PUT",
                put,
                json={"session_id": se["id"], "version": 0, "state": state, "device_id": "phone"},
            )
        )
        assert s1["version"] == 1
        stale = await env.send(
            "a",
            "PUT",
            put,
            json={"session_id": se["id"], "version": 0, "state": {}, "device_id": "laptop"},
        )
        assert stale.status_code == 409
        server = stale.json()["detail"]["server"]
        assert (
            server["state"] == state and server["version"] == 1 and server["device_id"] == "phone"
        )
        too_big = await env.send(
            "a",
            "PUT",
            put,
            json={"session_id": se["id"], "version": 1, "state": {"x": "y" * 300_000}},
        )
        assert too_big.status_code == 413 and too_big.json()["detail"]["code"] == "state_too_large"

        # A fresh login (another device) finds the same workout, sets and state.
        async with AsyncClient(transport=ASGITransport(app=env.app), base_url="https://test") as c:
            r = await c.post(
                "/api/auth/login", json={"email": "a@spasta.online", "password": PASSWORD}
            )
            assert r.status_code == 200
            active = (await c.get(f"{F}/sessions/active")).json()
            assert active["session"]["id"] == se["id"] and active["state"] == state
            assert active["state_version"] == 1 and active["sets"][0]["weight_kg"] == 100
            h = {"x-csrf-token": r.json()["csrf_token"]}
            s2 = await c.put(
                put,
                headers=h,
                json={
                    "session_id": se["id"],
                    "version": 1,
                    "state": {"cursor": 2},
                    "device_id": "laptop",
                },
            )
            assert s2.status_code == 200 and s2.json()["version"] == 2
        # Finishing the workout clears it.
        await _ok(
            await env.send(
                "a", "PATCH", f"{F}/sessions/{se['id']}", json={"version": 1, "action": "abandon"}
            )
        )
        assert (await env.get("a", f"{F}/sessions/active")).status_code == 204
        done = await env.send(
            "a", "PUT", put, json={"session_id": se["id"], "version": 2, "state": {}}
        )
        assert done.status_code == 409 and done.json()["detail"]["code"] == "session_not_active"


async def test_sets_idempotent_replay_and_substitution(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        se = await _ok(await env.send("a", "POST", f"{F}/sessions", json={"client_id": "s"}), 201)
        url = f"{F}/sessions/{se['id']}/sets"
        batch = {
            "sets": [
                {
                    "client_id": "c1",
                    "exercise_ref": SQUAT,
                    "reps": 5,
                    "weight_kg": 100,
                    "completed": True,
                },
                {
                    "client_id": "c2",
                    "exercise_ref": SQUAT,
                    "set_index": 1,
                    "set_type": "warmup",
                    "reps": 5,
                    "weight_kg": 60,
                },
            ]
        }
        first = await _ok(await env.send("a", "POST", url, json=batch), 201)
        assert [x["exercise_name"] for x in first["items"]] == ["Barbell Squat"] * 2
        assert first["items"][0]["completed_at"] is not None
        # The app retries after a dropped connection, with one more set: no duplicates.
        batch["sets"].append({"client_id": "c3", "exercise_ref": SQUAT, "reps": 3})
        again = await _ok(await env.send("a", "POST", url, json=batch), 201)
        assert [x["id"] for x in again["items"][:2]] == [x["id"] for x in first["items"]]
        assert len((await env.get("a", f"{F}/sessions/{se['id']}")).json()["sets"]) == 3
        one = await _ok(
            await env.send("a", "POST", url, json={"client_id": "c1", "exercise_ref": BENCH}), 201
        )
        assert one["id"] == first["items"][0]["id"] and one["exercise_ref"] == SQUAT
        # Substitution: the set becomes a front squat, remembering what was planned.
        sub = await _ok(
            await env.send(
                "a",
                "PATCH",
                f"{url}/{one['id']}",
                json={"exercise_ref": "cat:Front_Barbell_Squat", "substituted_from": SQUAT},
            )
        )
        assert sub["exercise_name"] == "Front Barbell Squat" and sub["substituted_from"] == SQUAT
        cleared = await _ok(
            await env.send(
                "a", "PATCH", f"{url}/{one['id']}", json={"weight_kg": None, "completed": False}
            )
        )
        assert cleared["weight_kg"] is None and cleared["completed_at"] is None
        drop = await env.send(
            "a",
            "POST",
            url,
            json={"client_id": "d", "exercise_ref": SQUAT, "parent_set_id": 999999},
        )
        assert drop.status_code == 422 and drop.json()["detail"]["code"] == "unknown_parent_set"
        assert (await env.send("a", "DELETE", f"{url}/{one['id']}")).status_code == 204
        assert (await env.send("a", "DELETE", f"{url}/{one['id']}")).status_code == 404


async def test_records_follow_history_edits_and_previous_comparison(
    make_env: EnvFactory,  # noqa: F811
) -> None:
    async with make_env() as env:
        rt = await _ok(
            await env.send(
                "a",
                "POST",
                f"{F}/routines",
                json={"name": "Legs", "items": [{"exercise_ref": SQUAT}]},
            ),
            201,
        )
        w1 = await _workout(
            env, "a", "w1", [(SQUAT, 5, 100), (SQUAT, 5, 105)], days_ago=8, routine_id=rt["id"]
        )
        w2 = await _workout(
            env, "a", "w2", [(SQUAT, 3, 120), (CURL, 10, 30)], days_ago=1, routine_id=rt["id"]
        )
        recs = {
            (r["exercise_ref"], r["kind"]): r
            for r in (await _ok(await env.get("a", f"{F}/records")))["items"]
        }
        assert recs[(SQUAT, "max_weight")]["value"] == 120
        assert recs[(SQUAT, "max_weight")]["session_id"] == w2["id"]
        assert recs[(SQUAT, "max_volume")]["value"] == 1025  # 500 + 525 > 360
        assert {k for _, k in recs} == {"max_weight", "max_reps", "max_volume"}
        only = await _ok(await env.get("a", f"{F}/records?ref={CURL}"))
        assert {r["exercise_ref"] for r in only["items"]} == {CURL}

        detail = await _ok(await env.get("a", f"{F}/sessions/{w2['id']}"))
        assert detail["previous"][0]["session_id"] == w1["id"]
        assert [x["weight_kg"] for x in detail["previous"][0]["sets"]] == [100, 105]
        hist = await _ok(await env.get("a", f"{F}/exercises/history?ref={SQUAT}&limit=5"))
        assert [h["session_id"] for h in hist["items"]] == [w2["id"], w1["id"]]

        # Editing history changes the records at once: the 120 kg set was really 90 kg.
        heavy = next(x for x in detail["sets"] if x["weight_kg"] == 120)
        await _ok(
            await env.send(
                "a", "PATCH", f"{F}/sessions/{w2['id']}/sets/{heavy['id']}", json={"weight_kg": 90}
            )
        )
        recs = {
            (r["exercise_ref"], r["kind"]): r
            for r in (await _ok(await env.get("a", f"{F}/records")))["items"]
        }
        assert recs[(SQUAT, "max_weight")]["value"] == 105
        # Deleting the old workout removes its records too.
        assert (await env.send("a", "DELETE", f"{F}/sessions/{w1['id']}")).status_code == 204
        recs = {
            (r["exercise_ref"], r["kind"]): r
            for r in (await _ok(await env.get("a", f"{F}/records")))["items"]
        }
        assert recs[(SQUAT, "max_weight")]["value"] == 90
        assert (await env.get("a", f"{F}/sessions/{w1['id']}")).status_code == 404
        # B sees none of it.
        assert (await env.get("b", f"{F}/records")).json() == {"items": []}


async def test_stats_from_real_rows_only(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        empty = await _ok(await env.get("a", f"{F}/stats"))
        assert (
            empty["sessions"],
            empty["muscles"],
            empty["streak_days"],
            empty["rest_days"],
            empty["last_workout_at"],
        ) == (0, [], 0, 0, None)
        assert all(w["sessions"] == 0 and w["volume_kg"] == 0 for w in empty["weeks"])
        assert set(empty) >= {"from", "to", "scheduled", "completed_scheduled"}
        await _workout(env, "a", "w1", [(SQUAT, 5, 100), (BENCH, 5, 80)], days_ago=1)
        await _workout(env, "a", "w2", [(SQUAT, 5, 100)], days_ago=0)
        await _workout(env, "a", "w3", [(CURL, 10, 20)], days_ago=3, finish="abandon")
        st = await _ok(await env.get("a", f"{F}/stats"))
        assert st["sessions"] == 2 and st["streak_days"] == 2 and st["last_workout_at"]
        muscles = {m["muscle"]: m for m in st["muscles"]}
        assert muscles["quadriceps"] == {"muscle": "quadriceps", "sets": 2, "volume_kg": 1000}
        assert muscles["chest"]["volume_kg"] == 400 and "biceps" not in muscles  # abandoned
        assert sum(w["minutes"] for w in st["weeks"]) == 100
        bad = await env.get("a", f"{F}/stats?tz=Mars/Base")
        assert bad.status_code == 422 and bad.json()["detail"]["code"] == "invalid_timezone"
        assert (await env.get("b", f"{F}/stats")).json()["sessions"] == 0


# --- sync, export, delete-all -------------------------------------------------------------------


async def test_changes_with_tombstones_and_truncation(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        since = "2000-01-01T00:00:00Z"
        assert (await env.get("a", f"{F}/changes?since=2025-01-01T00:00:00")).status_code == 422
        w = await _workout(env, "a", "w", [(SQUAT, 5, 100)] * 3, days_ago=1)
        ch = await _ok(await env.get("a", f"{F}/changes?since={since}"))
        assert len(ch["sessions"]) == 1 and len(ch["sets"]) == 3 and ch["truncated"] is False
        cursor = ch["cursor"]
        assert (await env.send("a", "DELETE", f"{F}/sessions/{w['id']}")).status_code == 204
        later = await _ok(await env.get("a", f"{F}/changes", params={"since": cursor}))
        assert later["sessions"] == [] and later["sets"] == []
        assert later["deleted"][0]["kind"] == "session" and later["deleted"][0]["ref"] == w["id"]
        env.app.state.settings = env.app.state.settings.model_copy(
            update={"FITNESS_CHANGES_MAX_ROWS": 10}
        )
        for i in range(12):
            await env.send(
                "a",
                "POST",
                f"{F}/body",
                json={
                    "measured_at": _day(i).isoformat(),
                    "kind": "bodyweight",
                    "value": 70 + i,
                    "unit": "kg",
                },
            )
        page = await _ok(await env.get("a", f"{F}/changes?since={since}"))
        assert page["truncated"] is True and len(page["body"]) == 10
        rest = await _ok(await env.get("a", f"{F}/changes", params={"since": page["cursor"]}))
        assert rest["truncated"] is False and len(rest["body"]) >= 2


async def test_export_is_only_own_rate_limited_and_audited(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        await _workout(env, "a", "w", [(SQUAT, 5, 100)], days_ago=1)
        await _workout(env, "b", "w", [(BENCH, 5, 60)], days_ago=1)
        r = await env.get("a", f"{F}/export")
        assert r.status_code == 200, r.text
        assert r.headers["content-disposition"].startswith("attachment;")
        data = r.json()
        t = data["tables"]
        assert len(t["sessions"]) == 1 and len(t["session_sets"]) == 1
        assert t["session_sets"][0]["exercise_ref"] == SQUAT
        assert {row["user_id"] for name in t for row in t[name]} == {str(env.ids["a"])}
        assert set(t) >= {
            "exercises",
            "routines",
            "programs",
            "scheduled_workouts",
            "body_metrics",
            "ai_invocations",
            "ai_preferences",
            "favorites",
            "tombstones",
        }
        rows = await env.sql(
            "SELECT actor_user_id, details FROM audit.audit_events "
            "WHERE event_type = 'fitness_exported'"
        )
        assert rows[0][0] == env.ids["a"] and rows[0][1]["rows"]["sessions"] == 1
        env.app.state.settings = env.app.state.settings.model_copy(
            update={"FITNESS_EXPORT_PER_HOUR": 2}
        )
        codes = [(await env.get("a", f"{F}/export")).status_code for _ in range(2)]
        assert codes == [200, 429]  # 3 this hour in all
        assert (await env.get("b", f"{F}/export")).status_code == 200  # per user


async def test_delete_all_only_own_and_audited(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        for who in ("a", "b"):
            await _workout(env, who, "w", [(SQUAT, 5, 100)], days_ago=1)
            await env.send(who, "POST", f"{F}/exercises", json={"name": "Mine"})
            await env.send(who, "PUT", f"{F}/favorites/{SQUAT}")
            await env.send(who, "PUT", f"{F}/ai/preferences", json={"consent_external_ai": True})
        wrong = await env.send("a", "DELETE", f"{F}/data", json={"confirm": "yes"})
        assert (
            wrong.status_code == 422 and wrong.json()["detail"]["code"] == "confirmation_required"
        )
        r = await _ok(
            await env.send(
                "a", "DELETE", f"{F}/data", json={"confirm": "delete all my fitness data"}
            )
        )
        d = r["deleted"]
        assert (
            d["sessions"],
            d["session_sets"],
            d["exercises"],
            d["favorites"],
            d["ai_preferences"],
        ) == (1, 1, 1, 1, 1)
        mine = await env.sql(
            "SELECT (SELECT count(*) FROM fitness.sessions WHERE user_id = :a),"
            " (SELECT count(*) FROM fitness.sessions WHERE user_id = :b),"
            " (SELECT count(*) FROM fitness.session_sets WHERE user_id = :b),"
            " (SELECT count(*) FROM fitness.exercises WHERE user_id = :b)",
            a=env.ids["a"],
            b=env.ids["b"],
        )
        assert mine == [(0, 1, 1, 1)]
        audit = await env.sql(
            "SELECT actor_user_id, details FROM audit.audit_events "
            "WHERE event_type = 'fitness_data_deleted'"
        )
        assert audit[0][0] == env.ids["a"] and audit[0][1]["deleted"]["sessions"] == 1
        # Other devices learn of it through /changes.
        ch = await _ok(await env.get("a", f"{F}/changes?since=2000-01-01T00:00:00Z"))
        assert ch["deleted"] == [
            {"kind": "all", "ref": "*", "deleted_at": ch["deleted"][0]["deleted_at"]}
        ]
        assert (await env.get("b", f"{F}/sessions")).json()["total"] == 1
