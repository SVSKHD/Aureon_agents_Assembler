"""Studio core on PostgreSQL: brand permissions, import, revisions, approvals, audit and the
leased job queue with real concurrent sessions (docs/54-studio.md)."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.config import Settings
from app.models.auth import AuditEvent
from app.models.studio import StudioJob
from app.studio import jobs
from app.studio.errors import StudioError
from app.studio.run import Outcome
from app.studio.settings import set_studio_settings
from app.workers import studio as ws
from tests.studio_helpers import (
    API,
    BRAND,
    STUDIO,
    add_account,
    approve,
    drain,
    grant,
    import_project,
    make_folder,
    timeline_v4,
    worker,
)
from tests.test_finance_db import Env, EnvFactory, make_env  # noqa: F401

pytestmark = pytest.mark.db


@pytest.fixture(autouse=True)
def _studio() -> Any:
    set_studio_settings(STUDIO)
    yield
    set_studio_settings(None)


async def _audit(env: Env, event: str) -> list[AuditEvent]:
    async with env.maker() as db:
        return list(
            await db.scalars(select(AuditEvent).where(AuditEvent.event_type == f"studio.{event}"))
        )


# --- brands and permissions ----------------------------------------------------------------


async def test_a_brand_exists_only_for_people_with_a_grant(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        for who in ("a", "admin"):  # an administrator has no implicit access either
            assert (await env.get(who, "/api/v1/studio/brands")).json() == []
            assert (await env.get(who, f"{API}/{BRAND}/projects")).status_code == 404
        put = {"json": {"capabilities": ["edit"]}}
        r = await env.send("a", "PUT", f"{API}/{BRAND}/grants/{env.ids['a']}", **put)
        assert r.status_code == 403  # nobody grants themselves access without being an admin
        await grant(env, "a", caps=["edit"])
        assert (await env.get("a", "/api/v1/studio/brands")).json() == [
            {"id": BRAND, "name": "MotionDozze", "capabilities": ["edit", "view"]}
        ]
        assert (await env.get("a", f"{API}/{BRAND}/projects")).status_code == 200
        assert (await env.get("a", f"{API}/svskhd/projects")).status_code == 404
        r = await env.send("a", "DELETE", f"{API}/{BRAND}/projects/x/approvals/{uuid.uuid4()}")
        assert (r.status_code, r.json()["detail"]["code"]) == (403, "capability_required")
        body = {"folder": "x", "idempotency_key": "12345678"}
        assert (
            await env.clients["a"].post(f"{API}/{BRAND}/imports", json=body)
        ).status_code == 403  # no CSRF header
        (ev,) = await _audit(env, "grant_set")
        assert (ev.actor_user_id, ev.target_user_id) == (env.ids["admin"], env.ids["a"])
        r = await env.send("admin", "DELETE", f"{API}/{BRAND}/grants/{env.ids['a']}")
        assert r.status_code == 204
        assert (await env.get("a", f"{API}/{BRAND}/projects")).status_code == 404


async def test_aquakart_can_never_be_a_studio_brand(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        with pytest.raises(IntegrityError):
            await env.sql("INSERT INTO studio.brands (id, name) VALUES ('aquakart', 'Aquakart')")


# --- projects ------------------------------------------------------------------------------


async def test_import_revise_approve_and_invalidate(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    make_folder(settings)
    async with make_env() as env:
        await grant(env, "a")
        p = await import_project(env, settings)
        assert (p["title"], p["current_revision"], p["render_required"]) == (
            "Muscle growth", 1, False,
        )  # fmt: skip
        account = await add_account(env)
        r = await approve(env, p, account)
        assert r.status_code == 201, r.text
        art = r.json()["artifact"]
        assert art["video"]["sha256"] == next(
            a["sha256"] for a in p["assets"] if a["id"] == "video"
        )
        assert art["destinations"][0]["caption"] == "How muscles grow"
        assert r.json()["approved_by"] == str(env.ids["a"])

        url = f"{API}/{BRAND}/projects/reel-1"
        # Saving without a change keeps the revision and the approval.
        same = await env.send(
            "a", "POST", f"{url}/revisions", json={"base_revision": 1, "title": "Muscle growth"}
        )
        assert same.json()["number"] == 1
        assert (await env.get("a", url)).json()["approval"]["status"] == "active"
        # A new caption ends it, and needs no new render.
        r = await env.send(
            "a", "POST", f"{url}/revisions", json={"base_revision": 1, "caption": "New text"}
        )
        assert (r.json()["number"], r.json()["render_required"]) == (2, False)
        assert (await env.get("a", url)).json()["approval"] is None
        (old,) = (await env.get("a", f"{url}/approvals")).json()
        assert (old["status"], old["ended_reason"]) == ("invalidated", "content_changed")
        # The older revision can neither be edited nor approved any more.
        stale = await env.send(
            "a", "POST", f"{url}/revisions", json={"base_revision": 1, "title": "x"}
        )
        assert (stale.status_code, stale.json()["detail"]["code"]) == (409, "revision_conflict")
        assert (await approve(env, p, account)).status_code == 409
        actors = {e.actor_user_id for e in await _audit(env, "approved")}
        assert actors == {env.ids["a"]}


async def test_an_override_is_part_of_what_is_approved(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    make_folder(settings)
    async with make_env() as env:
        await grant(env, "a")
        p = await import_project(env, settings)
        a1 = await add_account(env)
        first = (await approve(env, p, a1)).json()
        second = (await approve(env, p, a1, caption="Other text")).json()
        assert second["artifact"]["destinations"][0]["caption"] == "Other text"
        assert first["artifact_hash"] != second["artifact_hash"]
        rows = (await env.get("a", f"{API}/{BRAND}/projects/reel-1/approvals")).json()
        assert [r["status"] for r in rows] == ["active", "invalidated"]  # one at a time


async def test_changed_bytes_cannot_be_approved_or_viewed(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    folder = make_folder(settings)
    async with make_env() as env:
        await grant(env, "a")
        p = await import_project(env, settings)
        url = f"{API}/{BRAND}/projects/reel-1/assets/video/content"
        r = await env.get("a", url, headers={"Range": "bytes=0-4"})
        assert (r.status_code, r.content) == (206, b"video")
        (folder / "reel.mp4").write_bytes(b"something else")
        assert (await env.get("a", url)).json()["detail"]["code"] == "asset_changed"
        r = await approve(env, p, await add_account(env))
        assert (r.status_code, r.json()["detail"]["code"]) == (409, "asset_changed")


async def test_brands_are_isolated(make_env: EnvFactory, settings: Settings) -> None:  # noqa: F811
    make_folder(settings)
    make_folder(settings, brand="svskhd")  # the same project ID in another brand
    async with make_env() as env:
        await grant(env, "a")
        await grant(env, "b", "svskhd")
        p = await import_project(env, settings)
        q = await import_project(env, settings, "b", "svskhd")
        assert p["brand_id"] != q["brand_id"]
        # Another brand's account cannot be approved as a destination.
        foreign = await add_account(env, "svskhd", external_id="2")
        r = await approve(env, p, foreign)
        assert (r.status_code, r.json()["detail"]["code"]) == (404, "account_not_found")
        job = (await env.get("b", f"{API}/svskhd/jobs")).json()[0]["id"]
        assert (await env.get("a", f"{API}/{BRAND}/jobs/{job}")).status_code == 404
        # One external account can belong to one brand only.
        with pytest.raises(IntegrityError):
            await add_account(env, BRAND, external_id="2")


async def test_native_timeline_edit_needs_a_render(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    make_folder(settings, timeline=timeline_v4())
    async with make_env() as env:
        await grant(env, "a")
        p = await import_project(env, settings)
        listed = (await env.get("a", f"{API}/{BRAND}/projects")).json()["items"][0]
        assert "timeline" not in listed and "timeline" not in p and listed["native"]
        t = timeline_v4()
        t["clips"][0]["text"] = "Edited"
        url = f"{API}/{BRAND}/projects/reel-1/revisions"
        r = await env.send("a", "POST", url, json={"base_revision": 1, "timeline": t})
        assert r.status_code == 200 and r.json()["render_required"]
        p = (await env.get("a", f"{API}/{BRAND}/projects/reel-1")).json()
        r = await approve(env, p, await add_account(env))
        assert (r.status_code, r.json()["detail"]["code"]) == (409, "render_required")
        t["clips"][0]["trackId"] = "missing"
        r = await env.send("a", "POST", url, json={"base_revision": 2, "timeline": t})
        assert r.json()["detail"]["code"] == "invalid_timeline"


async def test_project_list_pages_without_gaps(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    async with make_env() as env:
        await grant(env, "a")
        for i in range(5):
            make_folder(settings, folder=f"r{i}", project=f"r{i}")
            await import_project(env, settings, folder=f"r{i}")
        seen: list[str] = []
        cursor: str | None = ""
        while cursor is not None:
            q = f"?limit=2&cursor={cursor}" if cursor else "?limit=2"
            page = (await env.get("a", f"{API}/{BRAND}/projects{q}")).json()
            seen += [x["id"] for x in page["items"]]
            cursor = page["next_cursor"]
        assert seen == ["r4", "r3", "r2", "r1", "r0"]
        assert (await env.get("a", f"{API}/{BRAND}/projects?cursor=xx")).status_code == 422


async def test_two_editors_cannot_both_save_the_same_base(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    make_folder(settings)
    async with make_env() as env:
        await grant(env, "a")
        await grant(env, "b")
        await import_project(env, settings)
        url = f"{API}/{BRAND}/projects/reel-1/revisions"
        rs = await asyncio.gather(
            *(
                env.send(w, "POST", url, json={"base_revision": 1, "title": f"{w}{i}"})
                for i in range(3)
                for w in ("a", "b")
            )
        )
        assert sorted(r.status_code for r in rs) == [200, 409, 409, 409, 409, 409]


async def test_an_edit_never_ends_an_approval_the_person_did_not_see(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    make_folder(settings)
    async with make_env() as env:
        await grant(env, "a")
        await grant(env, "b")
        p = await import_project(env, settings)
        acc = await add_account(env)
        url = f"{API}/{BRAND}/projects/reel-1"

        async def edit(base: int, title: str, **kw: Any) -> Any:
            return await env.send(
                "a", "POST", f"{url}/revisions", json={"base_revision": base, "title": title, **kw}
            )

        async def approvals() -> list[tuple[Any, ...]]:
            return await env.sql(
                "SELECT revision, status FROM studio.approvals ORDER BY approved_at"
            )

        first = (await approve(env, p, acc, who="b")).json()["id"]
        r = await edit(1, "one", expect_approval=None)
        assert (r.status_code, r.json()["detail"]["code"]) == (409, "approval_changed")
        r = await edit(1, "one", expect_approval=str(uuid.uuid4()))
        assert (r.status_code, r.json()["detail"]["code"]) == (409, "approval_changed")
        assert await approvals() == [(1, "active")]
        assert (await env.get("a", url)).json()["current_revision"] == 1
        # Saving what is there already changes nothing, so there is nothing to refuse.
        same = (await env.get("a", f"{url}/revisions/1")).json()["title"]
        assert (await edit(1, same, expect_approval=None)).json()["number"] == 1

        # A second approval does not replace one the person did not see either.
        body = {"revision": 1, "destinations": [{"account_id": str(acc), "post_type": "reel"}]}
        r = await env.send("a", "POST", f"{url}/approvals", json={**body, "expect_approval": None})
        assert (r.status_code, r.json()["detail"]["code"]) == (409, "approval_changed")
        r = await env.send("a", "POST", f"{url}/approvals", json={**body, "expect_approval": first})
        assert r.status_code == 201
        second = r.json()["id"]
        r = await edit(1, "one", expect_approval=first)
        assert (r.status_code, r.json()["detail"]["code"]) == (409, "approval_changed")

        r = await edit(1, "one", expect_approval=second)
        assert (r.status_code, r.json()["number"]) == (200, 2)
        assert await approvals() == [(1, "invalidated"), (1, "invalidated")]
        # The approval that was seen is gone: also a change the person should look at.
        r = await edit(2, "two", expect_approval=second)
        assert (r.status_code, r.json()["detail"]["code"]) == (409, "approval_changed")
        assert (await edit(2, "two", expect_approval=None)).status_code == 200
        # A client that says nothing keeps the behaviour of the first contract.
        assert (await edit(3, "three")).status_code == 200


async def test_an_approval_and_an_edit_at_the_same_moment_have_one_winner(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    make_folder(settings)
    async with make_env() as env:
        await grant(env, "a")
        await grant(env, "b")
        p = await import_project(env, settings)
        acc = await add_account(env)
        url = f"{API}/{BRAND}/projects/reel-1"
        winners = set()
        for i in range(12):
            n = (await env.get("a", url)).json()["current_revision"]

            async def change(wait: float, n: int = n, i: int = i) -> Any:
                await asyncio.sleep(wait)
                return await env.send(
                    "a", "POST", f"{url}/revisions",
                    json={"base_revision": n, "title": f"t{i}", "expect_approval": None},
                )  # fmt: skip

            e, a = await asyncio.gather(
                change(0.004 * (i % 6)), approve(env, {**p, "current_revision": n}, acc, who="b")
            )
            active = await env.sql("SELECT revision FROM studio.approvals WHERE status = 'active'")
            assert sorted((e.status_code == 200, a.status_code == 201)) == [False, True]
            if a.status_code == 201:
                winners.add("approval")
                assert (e.json()["detail"]["code"], active) == ("approval_changed", [(n,)])
                await env.sql("UPDATE studio.approvals SET status = 'withdrawn', "
                              "ended_at = now(), ended_reason = 'test' "
                              "WHERE status = 'active'")  # fmt: skip
            else:
                winners.add("edit")
                assert (a.json()["detail"]["code"], active) == ("revision_conflict", [])
        assert winners


# --- the job queue -------------------------------------------------------------------------


async def _submit(env: Env, brand: str, key: str, **kw: Any) -> uuid.UUID:
    async with env.maker() as db, db.begin():
        job, _ = await jobs.submit(
            db, brand=brand, kind=kw.pop("kind", "t"), payload=kw.pop("payload", {}),
            idempotency_key=key, created_by=None, **kw,
        )  # fmt: skip
        return job.id


async def _claim(env: Env, lease_s: int = 60, **kw: Any) -> StudioJob | None:
    async with env.maker() as db, db.begin():
        return await jobs.claim(db, ["t"], owner="w", lease_s=lease_s, **kw)


async def _job(env: Env, job_id: uuid.UUID) -> StudioJob:
    async with env.maker() as db:
        j = await db.get(StudioJob, job_id)
        assert j is not None
        return j


async def test_concurrent_submits_create_one_job(make_env: EnvFactory) -> None:  # noqa: F811
    async with make_env() as env:
        ids = await asyncio.gather(*(_submit(env, BRAND, "same-key") for _ in range(6)))
        assert len(set(ids)) == 1
        with pytest.raises(StudioError) as exc:
            await _submit(env, BRAND, "same-key", payload={"other": 1})
        assert exc.value.code == "idempotency_conflict"
        capped = await asyncio.gather(
            *(_submit(env, "svskhd", f"key-{i}", max_open=2) for i in range(6)),
            return_exceptions=True,
        )
        assert sum(isinstance(c, uuid.UUID) for c in capped) == 2


async def test_concurrent_claims_share_nothing_and_brands_take_turns(
    make_env: EnvFactory,  # noqa: F811
) -> None:
    async with make_env() as env:
        for i in range(3):
            await _submit(env, BRAND, f"m-{i}")
        await _submit(env, "svskhd", "s-0")
        got = await asyncio.gather(*(_claim(env, per_brand=1, total=5) for _ in range(6)))
        claimed = [j for j in got if j is not None]
        assert sorted(j.brand_id for j in claimed) == [BRAND, "svskhd"]
        assert await _claim(env, per_brand=1, total=2) is None  # the total cap holds too


async def test_a_crashed_worker_loses_its_job_and_cannot_finish_it(
    make_env: EnvFactory,  # noqa: F811
) -> None:
    async with make_env() as env:
        jid = await _submit(env, BRAND, "crash", max_attempts=2)
        other = await _submit(env, "svskhd", "other")
        dead = await _claim(env, lease_s=-1)  # its lease is already over: the worker is gone
        assert dead is not None and dead.id == jid and dead.lease_token is not None
        second = await _claim(env)
        assert second is not None and second.id == other  # the other brand is not held up
        async with env.maker() as db, db.begin():
            assert not await jobs.finish(db, jid, dead.lease_token, "succeeded")
            state = await jobs.heartbeat(db, jid, dead.lease_token, lease_s=60, progress=50)
            assert state == "lost"
        again = await _claim(env, lease_s=-1, total=5)
        assert again is not None and (again.id, again.attempts) == (jid, 2)
        await _claim(env, total=5)
        job = await _job(env, jid)
        assert (job.status, job.error_code) == ("failed", "worker_lost")


async def test_uncertain_work_goes_to_review_and_is_not_repeated(
    make_env: EnvFactory,  # noqa: F811
) -> None:
    async with make_env() as env:
        jid = await _submit(env, BRAND, "paid", on_lease_loss="review")
        assert await _claim(env, lease_s=-1) is not None
        assert await _claim(env) is None
        job = await _job(env, jid)
        assert (job.status, job.error_code, job.attempts) == ("needs_review", "outcome_unknown", 1)


async def test_worker_results_retry_cancel_and_errors(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with make_env() as env:
        w = worker(settings, env.maker)

        async def handler(run: ws.JobRun) -> Outcome:
            what = run.job.payload["do"]
            if what == "retry" and run.job.attempts == 1:
                raise ws.RetryLater("busy", "Busy", 0)
            if what == "boom":
                raise RuntimeError("secret detail")
            if what == "bad":
                raise StudioError(422, "bad_input", "Bad input.")
            if what == "wait":
                await asyncio.wait_for(run.cancel.wait(), 5)
                run.check()
            return Outcome({"did": what})

        lane = ws.Lane("t", {"t": handler})
        monkeypatch.setattr(ws, "BEAT_SECONDS", 0.05)
        expect = {
            "ok": ("succeeded", None), "retry": ("succeeded", None), "bad": ("failed", "bad_input"),
            "boom": ("failed", "internal_error"),
        }  # fmt: skip
        ids = {}
        for what in expect:
            ids[what] = await _submit(
                env, BRAND, f"do-{what}", payload={"do": what},
                max_attempts=1 if what == "boom" else 2,
            )  # fmt: skip
        while await w.run_once(lane):
            pass
        for what, (status, err) in expect.items():
            j = await _job(env, ids[what])
            assert (j.status, j.error_code if status != "succeeded" else None) == (status, err)
            assert "secret" not in (j.error or "")
        waiting = await _submit(env, BRAND, "do-wait", payload={"do": "wait"})
        task = asyncio.create_task(w.run_once(lane))
        while (await _job(env, waiting)).status != "running":  # noqa: ASYNC110
            await asyncio.sleep(0.02)
        async with env.maker() as db, db.begin():
            await jobs.cancel(db, BRAND, waiting)
        await task
        assert (await _job(env, waiting)).status == "cancelled"


async def test_failed_import_reports_its_reason_and_registers_nothing(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    make_folder(settings, project_id="bad id")
    async with make_env() as env:
        await grant(env, "a")
        r = await env.send(
            "a", "POST", f"{API}/{BRAND}/imports",
            json={"folder": "reel-1", "idempotency_key": "import-1"},
        )  # fmt: skip
        await drain(worker(settings, env.maker))
        job = (await env.get("a", f"{API}/{BRAND}/jobs/{r.json()['id']}")).json()
        assert (job["status"], job["error_code"]) == ("failed", "invalid_manifest")
        assert (await env.get("a", f"{API}/{BRAND}/projects")).json()["items"] == []
