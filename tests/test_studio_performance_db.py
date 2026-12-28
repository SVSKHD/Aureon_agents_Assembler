"""Content performance from stored readings on PostgreSQL."""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.core.config import Settings
from tests.studio_helpers import API, BRAND, grant
from tests.studio_platforms import FakePlatforms
from tests.test_finance_db import EnvFactory, make_env  # noqa: F401
from tests.test_studio_insights_db import published
from tests.test_studio_publishing_db import _studio, account  # noqa: F401

pytestmark = pytest.mark.db


async def test_performance_uses_readings_of_the_same_age(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    async with make_env() as env:
        pub, _ = await published(env, settings, FakePlatforms())
        url = f"{API}/{BRAND}/performance"
        r = (await env.get("a", url)).json()
        assert (r["posts_total"], r["posts_too_young"], r["posts_unknown"]) == (1, 1, 0)
        assert r["best"] == r["patterns"] == r["reuse"] == []
        # A scan found the same post and another one: the first is Studio's own and counts once.
        await env.sql(
            "INSERT INTO studio.content_items (brand_id, source_key, title, posts) SELECT :b, "
            "'c:' || x, 't', jsonb_build_array(jsonb_build_object('platform', p.platform, "
            "'post_id', p.post_id || x, 'url', null, 'status', 'published', 'published_at', now()"
            ")) FROM studio.publications p, unnest(ARRAY['', '-other']) x", b=BRAND,
        )  # fmt: skip
        assert (await env.get("a", url)).json()["posts_total"] == 1
        r = (await env.get("a", f"{url}?discovered=true")).json()
        assert r["posts_total"] == 2

        await env.sql(  # the facts a real probe stores with the video
            "UPDATE studio.assets SET meta = jsonb_build_object('media', "
            "jsonb_build_object('kind', 'video', 'seconds', 28.5)) WHERE id = 'video'"
        )
        await env.sql("UPDATE studio.publications SET published_at = now() - interval '30 days'")
        await env.sql(
            "INSERT INTO studio.projects (brand_id, id) "
            "SELECT :b, 'more-' || n FROM generate_series(1, 5) n", b=BRAND,
        )  # fmt: skip
        await env.sql(
            "INSERT INTO studio.publications (brand_id, project_id, approval_id, account_id, "
            "platform, post_type, title, content_hash, status, publish_at, expires_at, "
            "idempotency_key, request_hash, published_at, post_id) "
            "SELECT b.brand_id, 'more-' || n, b.approval_id, b.account_id, b.platform, "
            "b.post_type, 'more ' || n, 'h', 'published', now(), now() + interval '1 hour', "
            "'k' || n, 'h', now() - interval '20 days', 'x' || n "
            "FROM studio.publications b, generate_series(1, 5) n"
        )
        # Readings at 1, 6.5, 7.1 and 12 days: day 7 uses the closest, day 3 and 28 have none.
        for age, views in ((1.0, 50), (6.5, 300), (7.1, 400), (12.0, 900)):
            await env.sql(
                "INSERT INTO studio.post_insights SELECT id, published_at + :age, "
                "jsonb_build_object('views', CAST(:v AS int), 'reach', 200, 'interactions', 20) "
                "FROM studio.publications WHERE id = CAST(:p AS uuid)",
                age=timedelta(days=age), v=views, p=pub["id"],
            )  # fmt: skip
        await env.sql(  # the fifth has no reading: unknown, not 0
            "INSERT INTO studio.post_insights SELECT id, published_at + interval '7 days', "
            "jsonb_build_object('views', 100) FROM studio.publications "
            "WHERE project_id LIKE 'more-%' AND project_id <> 'more-5'"
        )
        r = (await env.get("a", url)).json()
        assert (r["posts_total"], r["posts_known"], r["posts_unknown"]) == (6, 5, 1)
        top = r["best"][0]
        assert top["publication_id"] == pub["id"] and top["views"] == {
            "1": 50, "3": None, "7": 400, "28": None,
        }  # fmt: skip
        assert (top["index"], top["peers"]) == (4.0, 4)
        assert top["engagement"] == {"percent": 10.0, "of": "reach"}
        assert top["facts"]["length"] == "15-30 s"  # of the approved video
        assert r["weakest"] == [] and r["reuse"] == []
        await account(env, BRAND, "youtube")
        (again,) = (await env.get("a", url)).json()["reuse"]
        assert (again["project_id"], again["missing_platforms"]) == (pub["project_id"], ["youtube"])

        assert (await env.get("a", f"{url}?platform=youtube")).json()["posts_total"] == 0
        assert (await env.get("a", f"{url}?days=14")).json()["posts_total"] == 0
        assert (await env.get("a", f"{url}?days=3")).status_code == 422
        assert (await env.get("b", url)).status_code == 404
        await grant(env, "a", "svskhd")
        other = (await env.get("a", url.replace(BRAND, "svskhd"))).json()
        assert other["posts_total"] == 0
