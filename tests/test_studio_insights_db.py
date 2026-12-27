"""Studio calendar, insights and weekly reports on PostgreSQL against fake platforms."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.core.config import Settings
from app.services.app_settings import Cipher
from app.studio import insights, weekly
from app.studio.calendar import IST, midnight
from app.studio.platforms.base import Http
from tests.studio_helpers import API, BRAND, grant
from tests.studio_platforms import FakePlatforms, meta_error
from tests.test_finance_db import Env, EnvFactory, make_env  # noqa: F401
from tests.test_studio_publishing_db import (  # noqa: F401
    KEY,
    STUDIO,
    _studio,
    account,
    ready,
    show,
    step,
    worker,
)

pytestmark = pytest.mark.db
CORE = {"views": 900, "reach": 700, "likes": 50, "comments": 4, "saved": 3, "shares": 2,
        "total_interactions": 59}  # fmt: skip


async def published(env: Env, settings: Settings, fake: FakePlatforms, **kw: Any) -> Any:
    pub, acc = await ready(env, settings, **kw)
    w = worker(settings, env, fake)
    for _ in range(6):
        await step(env, w)
    done = await show(env, pub, kw.get("brand", BRAND))
    assert done["status"] == "published", done
    return done, acc


async def pull(env: Env, fake: FakePlatforms, limit: int = 60) -> dict[str, int]:
    return await insights.pull(env.maker, STUDIO, Cipher(KEY), Http(fake.transport), limit)


async def test_posts_are_read_when_due_and_only_real_numbers_are_kept(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    fake = FakePlatforms()
    async with make_env() as env:
        pub, acc = await published(env, settings, fake)
        url = f"{API}/{BRAND}/publications/{pub['id']}/insights"
        assert await pull(env, fake) == {"posts": 0, "accounts": 1, "no_data": 0, "failed": 0}
        await env.sql("UPDATE studio.publications SET published_at = now() - interval '2 hours'")
        fake.numbers = dict.fromkeys(CORE)
        assert (await pull(env, fake))["no_data"] == 1
        got = (await env.get("a", url)).json()
        assert (got["readings"], got["error"]) == ([], "no_data_yet") and got["next_read_at"]
        assert (await pull(env, fake))["posts"] == 0  # not due again yet
        fake.numbers = CORE
        await env.sql("UPDATE studio.publications SET insights_next_at = now()")
        assert (await pull(env, fake))["posts"] == 1
        got = (await env.get("a", url)).json()
        (row,) = got["readings"]
        assert row["metrics"]["views"] == 900 and "ig_avg_watch_time" not in row["metrics"]
        assert (got["failures"], got["error"]) == (0, None)
        r = await env.get("a", f"{API}/{BRAND}/accounts/{acc}/insights")
        assert [p["followers"] for p in r.json()["followers"]] == [100]
        # Another person and another brand see nothing.
        assert (await env.get("b", url)).status_code == 404
        await grant(env, "a", "svskhd")
        assert (await env.get("a", url.replace(BRAND, "svskhd"))).status_code == 404


async def test_failing_posts_make_room_for_the_others(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    """D2 of the review: posts that always fail blocked all others."""
    fake = FakePlatforms()
    async with make_env() as env:
        await published(env, settings, fake)
        await published(env, settings, fake, brand="svskhd", platform="threads", post_type="video")
        await env.sql(
            "UPDATE studio.social_accounts SET insights_next_at = now() + interval '1 day'"
        )
        # Twenty older posts of the first brand that no longer exist on the platform.
        await env.sql(
            "INSERT INTO studio.projects (brand_id, id) "
            "SELECT :b, 'old-' || n FROM generate_series(1, 20) n", b=BRAND,
        )  # fmt: skip
        await env.sql(
            "INSERT INTO studio.publications (brand_id, project_id, approval_id, account_id, "
            "platform, post_type, title, content_hash, status, publish_at, expires_at, "
            "idempotency_key, request_hash, published_at, post_id) "
            "SELECT b.brand_id, 'old-' || n, b.approval_id, b.account_id, 'instagram', 'reel', "
            "'t', 'h', 'published', now(), now() + interval '1 hour', 'k' || n, 'h', "
            "now() - interval '9 days', 'gone' || n "
            "FROM studio.publications b, generate_series(1, 20) n WHERE b.brand_id = :b",
            b=BRAND,
        )
        await env.sql(
            "UPDATE studio.publications SET published_at = now() - interval '2 hours' "
            "WHERE post_id NOT LIKE 'gone%'"
        )
        fake.numbers = {**CORE, "replies": 1, "reposts": 0, "quotes": 0}
        fake.fault("GET", "/gone", *[meta_error(100) for _ in range(40)])
        first = await pull(env, fake, limit=8)
        # The brands take turns, so the other brand is read in the first run.
        assert (first["posts"], first["failed"]) == (1, 7)
        for _ in range(2):
            await pull(env, fake, limit=8)
        rows = await env.sql(
            "SELECT p.brand_id FROM studio.post_insights i JOIN studio.publications p "
            "ON p.id = i.publication_id ORDER BY 1"
        )
        assert rows == [(BRAND,), ("svskhd",)]
        ((least, most),) = await env.sql(
            "SELECT min(insights_failures), max(insights_failures) FROM studio.publications "
            "WHERE post_id LIKE 'gone%'"
        )
        assert (least, most) == (1, 1)
        assert (await pull(env, fake, limit=8))["failed"] == 0


async def test_a_rate_limit_stops_that_account_and_a_missing_permission_is_named(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    fake = FakePlatforms()
    async with make_env() as env:
        await published(env, settings, fake)
        await env.sql("UPDATE studio.publications SET published_at = now() - interval '2 hours'")
        fake.numbers = CORE
        fake.fault("GET", "/me$", meta_error(4))
        got = await pull(env, fake)
        assert (got["failed"], got["posts"]) == (1, 0)
        await env.sql("UPDATE studio.social_accounts SET scopes = '{instagram_business_basic}'")
        asked = len(fake.calls)
        assert (await pull(env, fake))["failed"] == 1 and len(fake.calls) == asked
        ((code,),) = await env.sql("SELECT insights_error FROM studio.publications")
        assert code == "insights_not_allowed"


async def test_slots_and_calendar_of_each_brand(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    async with make_env() as env:
        pub, _ = await ready(env, settings)
        await grant(env, "a", "svskhd")
        await grant(env, "b", "svskhd", ["view"])
        today = datetime.now(IST).date()
        tomorrow = today + timedelta(days=1)
        slot = {"platform": "instagram", "weekday": tomorrow.weekday(), "time": "19:00"}
        for brand, time in ((BRAND, "19:00"), ("svskhd", "08:30")):
            r = await env.send(
                "a", "PUT", f"{API}/{brand}/slots", json={"slots": [{**slot, "time": time}] * 2}
            )
            assert r.status_code == 200, r.text
            assert r.json()["slots"] == [{**slot, "time": time}]
        r = await env.send("b", "PUT", f"{API}/svskhd/slots", json={"slots": []})
        assert r.status_code == 403
        q = f"?from={today}&to={tomorrow}"
        own = (await env.get("a", f"{API}/{BRAND}/calendar{q}")).json()
        assert [p["id"] for p in own["posts"]] == [pub["id"]]
        assert [s["brand_id"] for s in own["free_slots"]] == [BRAND]
        every = (await env.get("a", f"/api/v1/studio/calendar{q}")).json()
        assert {s["brand_id"] for s in every["free_slots"]} == {BRAND, "svskhd"}
        other = (await env.get("b", f"/api/v1/studio/calendar{q}")).json()
        assert other["posts"] == [] and {s["brand_id"] for s in other["free_slots"]} == {"svskhd"}
        # Moving the post shows at once: the calendar has no copy of it.
        at = datetime.combine(tomorrow, datetime.min.time(), IST) + timedelta(hours=19)
        r = await env.send(
            "a", "POST", f"{API}/{BRAND}/publications/{pub['id']}/reschedule",
            json={"publish_at": at.isoformat()},
        )  # fmt: skip
        assert r.status_code == 200, r.text
        own = (await env.get("a", f"{API}/{BRAND}/calendar{q}")).json()
        assert datetime.fromisoformat(own["posts"][0]["at"]) == at and own["free_slots"] == []
        r = await env.get("a", f"{API}/{BRAND}/calendar?from=2026-01-01&to=2026-12-31")
        assert (r.status_code, r.json()["detail"]["code"]) == (422, "bad_range")
        events = await env.sql(
            "SELECT count(*) FROM audit.audit_events WHERE event_type = 'studio.slots_changed'"
        )
        assert events == [(2,)]


async def test_weekly_report_from_stored_readings(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    fake = FakePlatforms()
    async with make_env() as env:
        pub, acc = await published(env, settings, fake)
        now = datetime.now(UTC)
        monday = weekly.last_week(now)
        start, end = midnight(monday), midnight(monday + timedelta(days=7))
        await env.sql(
            "UPDATE studio.publications SET published_at = :a, publish_at = :a, expires_at = :b",
            a=start - timedelta(days=2), b=start - timedelta(days=1),
        )  # fmt: skip
        await env.sql("UPDATE studio.social_accounts SET connected_at = :a", a=start)
        for at, views in ((start - timedelta(hours=1), 100), (end - timedelta(hours=1), 340)):
            await env.sql(
                "INSERT INTO studio.post_insights VALUES (CAST(:p AS uuid), :at, "
                "jsonb_build_object('views', CAST(:v AS int)))", p=pub["id"], at=at, v=views,
            )  # fmt: skip
        for day, n in ((monday - timedelta(days=1), 100), (monday + timedelta(days=6), 130)):
            await env.sql(
                "INSERT INTO studio.account_insights VALUES (:a, :d, :d, "
                "jsonb_build_object('followers_count', CAST(:n AS int)))", a=acc, d=day, n=n,
            )  # fmt: skip
        fake.account_numbers = {"reach": 5000, "views": 9000, "total_interactions": 300}

        async def run(at: datetime) -> dict[str, int]:
            return await weekly.run(env.maker, STUDIO, Cipher(KEY), Http(fake.transport), at)

        assert await run(end + timedelta(hours=6)) == {"provisional": 1, "final": 1}
        url = f"{API}/{BRAND}/reports"
        assert [r["final"] for r in (await env.get("a", url)).json()] == [False, True]
        r = (await env.get("a", f"{url}/{monday}")).json()
        (post,), (a,), (p,) = r["posts"], r["accounts"], r["platforms"]
        assert post["week"]["views"] == 240 and post["week"]["likes"] is None and not post["new"]
        assert p["views"] == {"known": 240, "posts_known": 1, "posts_unknown": 0}
        assert p["interactions"]["known"] is None
        assert (a["reach"], a["views"], a["follower_growth"]) == (5000, 9000, 30)
        # Later numbers replace a provisional report; a final one stays as it was.
        fake.account_numbers["reach"] = 5500
        assert await run(end + timedelta(days=4, hours=1)) == {"provisional": 0, "final": 1}
        fake.account_numbers["reach"] = 1
        assert await run(end + timedelta(days=5)) == {"provisional": 0, "final": 0}
        r = (await env.get("a", f"{url}/{monday}")).json()
        assert r["final"] and r["accounts"][0]["reach"] == 5500
        assert (await env.get("b", f"{url}/{monday}")).status_code == 404
        assert (await env.get("a", f"{url}/2020-01-06")).status_code == 404


async def test_an_account_that_does_not_answer_is_shown_as_unknown(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    fake = FakePlatforms()
    async with make_env() as env:
        await grant(env, "a")
        await account(env, connected_at=datetime.now(UTC) - timedelta(days=30))
        fake.fault("GET", "insights", *[meta_error(2) for _ in range(4)])
        await weekly.run(env.maker, STUDIO, Cipher(KEY), Http(fake.transport))
        monday = weekly.last_week(datetime.now(UTC))
        r = (await env.get("a", f"{API}/{BRAND}/reports/{monday}")).json()
        (a,) = r["accounts"]
        assert (a["reach"], a["follower_growth"], a["error"]) == (None, None, "meta_2")
        assert r["platforms"] == [] and r["recommendations"] == []
