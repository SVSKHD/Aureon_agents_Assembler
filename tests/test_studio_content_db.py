"""Existing content, labels, comparisons, request limits and health on PostgreSQL."""

from __future__ import annotations

import json
import shutil
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.core.config import Settings
from app.studio import alerts, performance, weekly
from app.studio.settings import set_studio_settings
from tests.studio_helpers import (
    API,
    BRAND,
    STUDIO,
    drain,
    grant,
    import_project,
    make_folder,
    worker,
)
from tests.test_finance_db import Env, EnvFactory, make_env  # noqa: F401
from tests.test_studio_discovery import SLOT, campaign, write

pytestmark = pytest.mark.db


async def scan(env: Env, settings: Settings, studio: Any, key: str) -> dict[str, Any]:
    r = await env.send(
        "a", "POST", f"{API}/{BRAND}/content/scans", json={"idempotency_key": f"scan-{key}"}
    )
    assert r.status_code == 202, r.text
    await drain(worker(settings, env.maker, studio=studio))
    job = (await env.get("a", f"{API}/{BRAND}/jobs/{r.json()['id']}")).json()
    return dict(job)


async def test_existing_content_is_registered_without_copies(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    tmp_path: Path,
) -> None:
    root = tmp_path / "campaign"
    campaign(root)
    studio = STUDIO.model_copy(update={"STUDIO_CONTENT_ROOTS": {BRAND: {"campaign": str(root)}}})
    url = f"{API}/{BRAND}/content"
    async with make_env() as env:
        await grant(env, "a")
        r = await env.send("a", "POST", f"{url}/scans", json={"idempotency_key": "scan-nothing"})
        assert (r.status_code, r.json()["detail"]["code"]) == (409, "no_content_folders")
        set_studio_settings(studio)
        try:
            # The same video is in a Studio project already.
            folder = make_folder(settings)
            shutil.copyfile(folder / "reel.mp4", root / "reels" / SLOT / "final.mp4")
            await import_project(env, settings)
            before = sorted(p.as_posix() for p in root.rglob("*"))
            job = await scan(env, settings, studio, "first-one")
            assert job["status"] == "succeeded", job
            assert (job["result"]["items"], job["result"]["new"]) == (1, 1)
            assert sorted(p.as_posix() for p in root.rglob("*")) == before
            page = (await env.get("a", url)).json()
            (item,) = page["items"]
            assert (page["sources"], page["total"]) == (["campaign"], 1)
            assert (item["source"], item["path"]) == ("campaign", f"reels/{SLOT}")
            assert item["project_id"] == "reel-1" and item["video_available"]
            assert [p["status"] for p in item["posts"]] == ["published", "unconfirmed"]
            one = (await env.get("a", f"{url}/{item['id']}")).json()
            assert one["readings"][0]["metrics"]["views"] == 144
            # No answer names a folder of the server.
            assert str(tmp_path) not in json.dumps([page, one, job])

            again = await scan(env, settings, studio, "second-one")
            assert (again["result"]["new"], again["result"]["bytes_read"]) == (0, 0)
            shutil.rmtree(root / "reels" / SLOT)
            assert (await scan(env, settings, studio, "third-one"))["result"]["missing"] == 1
            (item,) = (await env.get("a", f"{url}?missing=true&published=true&q=squat")).json()[
                "items"
            ]
            assert item["missing"] and item["readings"] == 1
            assert (await env.get("a", f"{url}?published=false")).json()["total"] == 0
            shutil.rmtree(root)  # a disk that is away says nothing about its content
            assert (await scan(env, settings, studio, "fourth-one"))["error_code"] == (
                "content_unavailable"
            )

            assert (await env.get("b", url)).status_code == 404
            await grant(env, "b", "svskhd", ["view"])
            other = url.replace(BRAND, "svskhd")
            assert (await env.get("b", other)).json() == {"sources": [], "total": 0, "items": []}
            assert (await env.get("b", f"{other}/{item['id']}")).status_code == 404
            r = await env.send(
                "b", "POST", f"{other}/scans", json={"idempotency_key": "scan-viewer"}
            )
            assert r.status_code == 403
        finally:
            set_studio_settings(None)


async def test_labels_change_neither_revision_nor_approval(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    async with make_env() as env:
        await grant(env, "a")
        make_folder(settings)
        project = await import_project(env, settings)
        assert project["labels"] == {"topic": None, "format": None, "hook": None}
        url = f"{API}/{BRAND}/projects/reel-1"
        r = await env.send("a", "PUT", f"{url}/labels", json={"topic": "Legs", "hook": "question"})
        assert r.status_code == 200, r.text
        after = (await env.get("a", url)).json()
        assert after["labels"] == {"topic": "Legs", "format": None, "hook": "question"}
        assert after["current_revision"] == project["current_revision"]
        assert (await env.send("a", "PUT", f"{url}/labels", json={"topic": ""})).status_code == 422


def _published(env: Env, n: int, at: datetime, views: int, topic: str, skip: float) -> Any:
    posts = [{"platform": "instagram", "post_id": f"p{n}", "url": None, "status": "published",
              "published_at": at.isoformat()}]  # fmt: skip
    readings = [
        {"platform": "instagram", "observed_at": (at + timedelta(days=age)).isoformat(),
         "metrics": {"views": v, "ig_skip_rate": skip}}
        for age, v in ((1, views // 2), (7, views))
    ]  # fmt: skip
    return env.sql(
        "INSERT INTO studio.content_items (brand_id, source_key, title, labels, posts, readings) "
        "VALUES (:b, :k, :t, CAST(:l AS jsonb), CAST(:p AS jsonb), CAST(:r AS jsonb))",
        b=BRAND, k=f"campaign:{n}", t=f"Post {n}", l=json.dumps({"topic": topic}),
        p=json.dumps(posts), r=json.dumps(readings),
    )  # fmt: skip


async def test_posts_from_elsewhere_are_compared_and_reported(
    make_env: EnvFactory,  # noqa: F811
) -> None:
    monday = date(2026, 12, 14)
    noon = datetime(2026, 12, 7, 8, tzinfo=UTC)
    async with make_env() as env:
        await grant(env, "a")
        for n, (views, topic, skip) in enumerate(
            [(400, "Legs", 30.0), (420, "Legs", 32.0), (440, "Legs", 31.0), (100, "Arms", 33.0),
             (110, "Arms", 30.0), (120, "Arms", 60.0)]
        ):  # fmt: skip
            # The first two were posted a week earlier.
            await _published(env, n, noon + timedelta(days=7 if n > 1 else n), views, topic, skip)
        async with env.maker() as db:
            now = datetime(2026, 12, 28, tzinfo=UTC)
            assert (await performance.build(db, BRAND, now, 90))["posts_total"] == 0
            r = await performance.build(db, BRAND, now, 90, scanned=True)
            assert (r["posts_total"], r["posts_known"]) == (6, 6)
            assert r["best"][0]["publication_id"] is None and r["best"][0]["content_id"]
            (topic,) = [c for c in r["comparisons"] if c["facet"] == "topic"]
            assert topic["comparable"] and [
                (v["value"], v["posts"], v["median_views"]) for v in topic["values"]
            ] == [("Legs", 3, 420), ("Arms", 3, 110)]
            assert ("topic", "Legs") in {(p["facet"], p["value"]) for p in r["patterns"]}

            w = await weekly.build(db, BRAND, monday)
        assert (w["posts"], w["posts_elsewhere"]) == ([], 4)
        assert [x["title"] for x in w["best"]] == ["Post 2", "Post 5"]
        assert [x["title"] for x in w["weakest"]] == ["Post 3", "Post 4"]
        # The week ends before the seventh day: the first day's number is the last known one.
        assert (w["best"][0]["views"], w["best"][0]["median_of_the_others"]) == (220, 55)
        (h,) = w["hooks"]
        assert (h["measure"], h["median"], h["posts_known"]) == ("ig_skip_rate", 31.5, 6)
        assert [x["title"] for x in h["posts"] if x["weak"]] == ["Post 5"]
        codes = [x["code"] for x in w["recommendations"]]
        assert "topic" in codes and "weak_opening" in codes
        r = await env.get("a", f"{API}/{BRAND}/performance?discovered=true&days=365")
        assert r.status_code == 200 and r.json()["posts_total"] == 6


async def test_requests_that_start_work_are_limited(
    make_env: EnvFactory,  # noqa: F811
) -> None:
    async with make_env() as env:
        await grant(env, "a")
        url = f"{API}/{BRAND}/accounts/connect"
        got = [
            (await env.send("a", "POST", url, json={"platform": "instagram"})).status_code
            for _ in range(65)
        ]
        # Thirty a minute; at most twice that when the minute changes in between.
        assert 1 <= got.count(429) <= 35
        r = await env.send("a", "POST", url, json={"platform": "instagram"})
        assert r.status_code != 429 or r.json()["detail"]["code"] == "rate_limited"
        assert (await env.get("a", f"{API}/{BRAND}/accounts")).status_code == 200


async def test_health_names_what_is_wrong(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    async with make_env() as env:
        url = "/api/v1/studio/health"
        assert (await env.get("a", url)).status_code == 403
        await grant(env, "a")
        write(settings.DATA_ROOT / STUDIO.STUDIO_DIR / "projects" / "x", b"")
        await env.sql("DELETE FROM agents.agents WHERE id = 'studio'")
        r = (await env.get("admin", url)).json()
        assert r["disk"]["available"] and r["worker"] == {"state": "absent", "seen_at": None}
        assert "worker_not_running" in r["problems"] and not r["ok"]
        assert not any(r["features"][k] for k in ("creative", "publishing", "images", "backup"))
        assert await alerts.collect(env.maker) == []

        await env.sql(
            "INSERT INTO studio.jobs (brand_id, kind, payload, idempotency_key, request_hash, "
            "run_after) VALUES (:b, 'import', '{}', 'k', 'h', now() - interval '1 hour')", b=BRAND,
        )  # fmt: skip
        r = (await env.get("admin", url)).json()
        assert "jobs_waiting_long" in r["problems"]
        (q,) = r["queues"]
        assert (q["kind"], q["waiting"]) == ("import", 1) and q["longest_wait_seconds"] >= 3600
        (a,) = await alerts.collect(env.maker)
        assert a[:2] == ("studio_worker", "not_running") and "1 jobs wait" in a[4]
        await env.sql(  # it works through its queue
            "INSERT INTO agents.agents (id, name, kind, state, last_heartbeat_at) "
            "VALUES ('studio', 's', 'media', 'busy', now())"
        )
        assert await alerts.collect(env.maker) == []
        assert (await env.get("admin", url)).json()["worker"]["state"] == "busy"
