"""Content rules and the posting queue on PostgreSQL (app/studio/planner.py)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest

from app.core.config import Settings
from app.studio import planner
from app.studio.calendar import IST
from app.studio.files import StudioFiles
from app.studio.settings import set_studio_settings
from tests.studio_helpers import API, BRAND, grant, import_project, make_folder, studio_root
from tests.test_finance_db import Env, EnvFactory, make_env  # noqa: F401
from tests.test_studio_creative_db import ON as CREATIVE
from tests.test_studio_publishing_db import STUDIO, account, approved

pytestmark = pytest.mark.db
ON = CREATIVE.model_copy(
    update={"STUDIO_AUTOMATION_ENABLED": True, "STUDIO_PUBLISHING_ENABLED": True,
            "STUDIO_CREATIVE_BRAND_BUDGET_USD": Decimal(10)}
)  # fmt: skip
RULES = f"{API}/{BRAND}/content-rules"


@pytest.fixture(autouse=True)
def _on() -> Iterator[None]:
    set_studio_settings(ON)
    yield
    set_studio_settings(None)


def noon() -> datetime:
    """A fixed IST time in two days: always ahead of the rules' own checks."""
    day = datetime.now(IST).date() + timedelta(days=2)
    return datetime.combine(day, time(12), IST)


def rule(at: datetime, **kw: Any) -> dict[str, Any]:
    return {"name": "Protein tips", "instructions": "One reel about a protein myth.",
            "weekdays": [at.weekday()], "time": "11:30", "max_usd": "3", "enabled": True,
            "ends_on": str(at.date() + timedelta(days=60)), **kw}  # fmt: skip


async def save(env: Env, body: dict[str, Any], status: int = 201, who: str = "a") -> Any:
    r = await env.send(who, "POST", RULES, json=body)
    assert r.status_code == status, r.text
    return r.json()


async def tick(env: Env, settings: Settings, at: datetime, studio: Any = ON) -> dict[str, int]:
    return await planner.tick(env.maker, StudioFiles(settings, studio), studio, at)


async def the_rule(env: Env) -> Any:
    return (await env.get("a", RULES)).json()["rules"][0]


async def test_a_rule_asks_once_a_day_for_a_draft_and_never_posts(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    make_folder(settings)
    async with make_env() as env:
        await grant(env, "a")
        await import_project(env, settings)
        at = noon()
        saved = await save(env, rule(at))
        assert saved["authorized_by"] == str(env.ids["a"])
        nothing = {"started": 0, "skipped": 0}
        assert await tick(env, settings, at - timedelta(days=1)) == nothing  # another weekday
        assert await tick(env, settings, at - timedelta(hours=1)) == nothing  # too early
        off = ON.model_copy(update={"STUDIO_AUTOMATION_ENABLED": False})
        assert await tick(env, settings, at, off) == nothing
        assert await tick(env, settings, at) == {"started": 1, "skipped": 0}
        assert await tick(env, settings, at + timedelta(minutes=10)) == nothing
        (row,) = await env.sql(
            "SELECT r.requested_by, r.max_cost_usd, r.reason, r.request->>'instructions', "
            "j.id::text FROM studio.creative_runs r JOIN studio.jobs j ON j.id = r.job_id"
        )
        assert row[:3] == (env.ids["a"], Decimal(3), "Content plan: Protein tips")
        # The earlier video's title goes along, so that the topic is not repeated.
        assert row[3].startswith("One reel about") and "\n- " in row[3]
        now = await the_rule(env)
        assert (now["last_job_id"], now["last_error"]) == (row[4], None)
        for table in ("publications", "approvals"):
            assert await env.sql(f"SELECT count(*) FROM studio.{table}") == [(0,)]


async def test_a_rule_stops_for_money_people_waiting_drafts_and_its_end(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    studio_root(settings)
    async with make_env() as env:
        await grant(env, "a")
        await grant(env, "b")
        at = noon()
        saved = await save(env, rule(at, weekdays=list(range(7))))

        async def day(n: int, studio: Any = ON) -> str | None:
            """The rule's error on the n-th day; None = a draft was started."""
            got = await tick(env, settings, at + timedelta(days=n), studio)
            assert sum(got.values()) == 1, got
            code: str | None = (await the_rule(env))["last_error"]
            return code

        poor = ON.model_copy(update={"STUDIO_CREATIVE_BRAND_BUDGET_USD": Decimal(2)})
        assert await day(0, poor) == "budget_exceeded"
        assert await env.sql("SELECT count(*) FROM studio.jobs") == [(0,)]  # nothing is left over
        assert await day(1) is None
        late = await tick(env, settings, at + timedelta(days=2, hours=7))
        assert late == {"started": 0, "skipped": 1}
        assert (await the_rule(env))["last_error"] == "too_late"
        # Its author lost the permission; another person takes it over by saving it.
        await env.sql(
            "UPDATE studio.brand_grants SET capabilities = '{view}' WHERE user_id = :u",
            u=env.ids["a"],
        )
        assert await day(3) == "not_authorized"
        body = rule(at, weekdays=list(range(7)))
        r = await env.send("b", "PUT", f"{RULES}/{saved['id']}", json=body)
        assert r.status_code == 200 and r.json()["authorized_by"] == str(env.ids["b"])
        assert await day(4) is None
        rich = ON.model_copy(update={"STUDIO_CREATIVE_BRAND_BUDGET_USD": Decimal(100),
                                     "STUDIO_CREATIVE_TOTAL_BUDGET_USD": Decimal(100)})  # fmt: skip
        assert await day(5, rich) is None
        assert await day(6, rich) == "drafts_waiting"
        # Archived drafts no longer wait.
        await env.sql("INSERT INTO studio.projects (brand_id, id, state) "
                      "VALUES (:b, 'made', 'archived')", b=BRAND)  # fmt: skip
        await env.sql("UPDATE studio.jobs SET status = 'succeeded', finished_at = now(), "
                      "result = '{\"project_id\": \"made\"}'")  # fmt: skip
        assert await day(7, rich) is None
        after = at + timedelta(days=61)
        assert await tick(env, settings, after, rich) == {"started": 0, "skipped": 0}


async def test_who_may_keep_rules_and_what_they_may_ask(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    async with make_env() as env:
        await grant(env, "a")
        await grant(env, "b", BRAND, ["view", "publish"])
        at = noon()
        saved = await save(env, rule(at))
        await save(env, rule(at), 409)  # the name
        await save(env, rule(at, name="x", max_usd="500"), 422)
        await save(env, rule(at, name="x", model="nobody"), 422)
        await save(env, rule(at, name="x", ends_on=str(at.date() + timedelta(days=100))), 422)
        await save(env, rule(at, name="x", weekdays=[7]), 422)
        await save(env, rule(at, name="x"), 403, "b")
        listed = (await env.get("b", RULES)).json()
        assert listed["enabled"] and [r["id"] for r in listed["rules"]] == [saved["id"]]
        q = f"?from={at.date()}&to={at.date() + timedelta(days=7)}"
        for url in (f"{API}/{BRAND}/calendar{q}", f"/api/v1/studio/calendar{q}"):
            planned = (await env.get("b", url)).json()["planned_drafts"]
            assert [p["rule_id"] for p in planned] == [saved["id"]] * 2
        # Another brand's rule does not exist here.
        await grant(env, "a", "svskhd")
        other = f"{API}/svskhd/content-rules/{saved['id']}"
        assert (await env.send("a", "DELETE", other)).status_code == 404
        assert (await env.send("a", "PUT", other, json=rule(at))).status_code == 404
        assert (await env.send("a", "DELETE", f"{RULES}/{saved['id']}")).status_code == 204
        assert (await env.get("a", RULES)).json()["rules"] == []


async def test_a_post_joins_the_queue_at_the_next_free_time(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    set_studio_settings(STUDIO)
    make_folder(settings)
    async with make_env() as env:
        await grant(env, "a")
        p = await import_project(env, settings)
        acc = await account(env)
        approval = await approved(env, p, acc)
        url = f"{API}/{BRAND}/projects/{p['id']}/publications/queue"

        async def add(key: str, **kw: Any) -> Any:
            body = {"approval_id": approval, "account_ids": [str(acc)], "idempotency_key": key}
            return await env.send("a", "POST", url, json={**body, **kw})

        r = await add("queue-0001")
        assert (r.status_code, r.json()["detail"]["code"]) == (409, "no_free_slot")
        day = datetime.now(IST).date() + timedelta(days=1)
        slots = [{"platform": "threads", "weekday": day.weekday(), "time": "08:00"},
                 {"platform": "instagram", "weekday": day.weekday(), "time": "19:00"}]  # fmt: skip
        r = await env.send("a", "PUT", f"{API}/{BRAND}/slots", json={"slots": slots})
        assert r.status_code == 200
        r = await add("queue-0001")
        assert r.status_code == 201, r.text
        (post,) = r.json()
        assert datetime.fromisoformat(post["publish_at"]) == datetime.combine(day, time(19), IST)
        # The same request again answers the same post; the key is not free for another one.
        assert [x["id"] for x in (await add("queue-0001")).json()] == [post["id"]]
        r = await add("queue-0001", account_ids=[str(uuid.uuid4())])
        assert r.json()["detail"]["code"] == "idempotency_conflict"
        # The time is taken, so the next one is a week later; the project is posted there already.
        q = f"?from={day}&to={day + timedelta(days=7)}"
        free = (await env.get("a", f"{API}/{BRAND}/calendar{q}")).json()["free_slots"]
        assert [f["platform"] for f in free] == ["threads", "threads", "instagram"]
        assert (await add("queue-0002")).json()["detail"]["code"] == "duplicate_publication"
