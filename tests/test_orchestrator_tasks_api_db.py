"""HTTP surface of the task engine (docs/45): create and replay, CSRF, ownership, cancel.

The v1 catalogue is Freefall-only, and a user's token carries only agents:read, so these tasks
are owned by the admin. The other user must not see or change them: they get 404, not 403.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests import test_finance_db as fin_db
from tests.test_finance_db import PASSWORD

make_env = fin_db.make_env  # the shared signed-in fixture (two users + admin)

pytestmark = pytest.mark.db

KEY = "api-key-00000001"
BODY: dict[str, Any] = {
    "title": "check freefall",
    "steps": [{"name": "caps", "agent_id": "freefall", "action": "freefall.capabilities"}],
}


async def _create(env: Any, who: str, body: dict[str, Any], key: str = KEY) -> Any:
    return await env.clients[who].post(
        "/api/v1/orchestrator/tasks",
        json=body,
        headers={"x-csrf-token": env.csrf[who], "Idempotency-Key": key},
    )


async def test_admin_creates_a_task_and_a_replay_returns_it(make_env: Any) -> None:
    async with make_env() as env:
        created = await _create(env, "admin", BODY)
        assert created.status_code == 201, created.text
        task = created.json()
        assert task["status"] == "queued"
        assert [s["action"] for s in task["steps"]] == ["freefall.capabilities"]

        replay = await _create(env, "admin", BODY)
        assert replay.status_code == 200
        assert replay.json()["id"] == task["id"]

        other = {**BODY, "title": "a different request"}
        conflict = await _create(env, "admin", other)
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["code"] == "idempotency_conflict"


async def test_creating_without_csrf_is_refused(make_env: Any) -> None:
    async with make_env() as env:
        r = await env.clients["admin"].post(
            "/api/v1/orchestrator/tasks", json=BODY, headers={"Idempotency-Key": KEY}
        )
        assert r.status_code == 403


async def test_a_user_cannot_create_a_freefall_task(make_env: Any) -> None:
    async with make_env() as env:
        r = await _create(env, "a", BODY)
        assert r.status_code == 403
        assert r.json()["detail"]["code"] == "scope_not_allowed"


async def test_an_unknown_action_is_a_422_with_a_code(make_env: Any) -> None:
    async with make_env() as env:
        bad = {
            "title": "x",
            "steps": [{"name": "x", "agent_id": "freefall", "action": "freefall.format_disk"}],
        }
        r = await _create(env, "admin", bad)
        assert r.status_code == 422
        assert r.json()["detail"]["code"] == "unknown_action"


async def test_another_user_cannot_see_or_change_a_task(make_env: Any) -> None:
    async with make_env() as env:
        task = (await _create(env, "admin", BODY)).json()
        tid = task["id"]

        seen = await env.get("a", f"/api/v1/orchestrator/tasks/{tid}")
        assert seen.status_code == 404
        assert seen.json()["detail"]["code"] == "not_found"

        for action in ("cancel", "pause", "resume"):
            r = await env.send("a", "POST", f"/api/v1/orchestrator/tasks/{tid}/{action}")
            assert r.status_code == 404, action

        listed = await env.get("a", "/api/v1/orchestrator/tasks")
        assert listed.status_code == 200
        assert tid not in [t["id"] for t in listed.json()["tasks"]]


async def test_owner_sees_steps_and_events_then_cancels(make_env: Any) -> None:
    async with make_env() as env:
        tid = (await _create(env, "admin", BODY)).json()["id"]

        detail = await env.get("admin", f"/api/v1/orchestrator/tasks/{tid}")
        assert detail.status_code == 200
        body = detail.json()
        assert [e["event"] for e in body["events"]] == ["created"]
        assert body["steps"][0]["status"] == "pending"

        cancelled = await env.send("admin", "POST", f"/api/v1/orchestrator/tasks/{tid}/cancel")
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"
        assert [s["status"] for s in cancelled.json()["steps"]] == ["cancelled"]

        again = await env.send("admin", "POST", f"/api/v1/orchestrator/tasks/{tid}/cancel")
        assert again.status_code == 200  # cancelling a finished task changes nothing


async def test_pausing_a_finished_task_is_a_conflict(make_env: Any) -> None:
    async with make_env() as env:
        tid = (await _create(env, "admin", BODY)).json()["id"]
        await env.send("admin", "POST", f"/api/v1/orchestrator/tasks/{tid}/cancel")
        r = await env.send("admin", "POST", f"/api/v1/orchestrator/tasks/{tid}/pause")
        assert r.status_code == 409
        assert r.json()["detail"]["code"] == "task_finished"


async def test_task_creation_is_audited_without_the_instruction(make_env: Any) -> None:
    body = {
        "title": "send",
        "steps": [
            {
                "name": "submit",
                "agent_id": "freefall",
                "action": "freefall.task.submit",
                "input": {"session_id": "s-9", "instruction": "secret words go here"},
            }
        ],
    }
    async with make_env() as env:
        assert (await _create(env, "admin", body, key="api-key-00000002")).status_code == 201
        rows = await env.sql(
            "SELECT details::text FROM audit.audit_events WHERE event_type = 'orch_task_created'"
        )
        assert rows
        assert all("secret words" not in r[0] for r in rows)
        assert PASSWORD not in str(rows)
