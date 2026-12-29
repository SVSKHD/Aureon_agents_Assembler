"""Studio publishing on PostgreSQL against fake platforms: connecting accounts, scheduling,
lost answers, crashes, deadlines and approval changes (docs/54-studio.md)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import func, select

from app.core.config import Settings
from app.models.auth import AuditEvent
from app.models.studio import StudioPublication, StudioSocialAccount
from app.services.app_settings import Cipher
from app.studio import accounts, alerts, publications
from app.studio.credentials import Tokens, seal, unseal
from app.studio.errors import StudioError
from app.studio.platforms.base import Http
from app.studio.settings import set_studio_settings
from app.workers import studio as ws
from tests.studio_helpers import API, BRAND, approve, grant, import_project, make_folder
from tests.studio_platforms import IG, TH, YT, FakePlatforms, meta_error, state_of
from tests.test_finance_db import Env, EnvFactory, make_env  # noqa: F401
from tests.test_studio_publishing_unit import STUDIO as UNIT

pytestmark = pytest.mark.db
STUDIO = UNIT.model_copy(update={"STUDIO_MIN_FREE_GB": 0, "STUDIO_PUBLISHING_ENABLED": True})
KEY = Fernet.generate_key().decode()
PUBLISH = {lane.platform: lane for lane in ws.LANES if lane.platform}


@pytest.fixture(autouse=True)
def _studio(settings: Settings) -> Any:
    settings.SETTINGS_MASTER_KEY = SecretStr(KEY)
    set_studio_settings(STUDIO)
    yield
    set_studio_settings(None)


@pytest.fixture
def fake() -> FakePlatforms:
    return FakePlatforms()


def worker(settings: Settings, env: Env, fake: FakePlatforms) -> ws.StudioWorker:
    return ws.StudioWorker(settings, STUDIO, env.maker, transport=fake.transport)


async def account(env: Env, brand: str = BRAND, platform: str = "instagram", **kw: Any) -> Any:
    ext = kw.pop("external_id", {"instagram": "178400001", "threads": "555", "youtube": "UC1"}[
        platform])  # fmt: skip
    async with env.maker() as db, db.begin():
        a = StudioSocialAccount(brand_id=brand, platform=platform, external_id=ext, **kw)
        a.username, a.status = f"{brand}.{platform}", "connected"
        a.credentials_encrypted = seal(Cipher(KEY), a, Tokens("tok", "g-refresh"))
        db.add(a)
        await db.flush()
        return a.id


async def approved(env: Env, p: Any, acc: uuid.UUID, **dest: Any) -> str:
    r = await approve(env, p, acc, **dest)
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


async def schedule(
    env: Env, approval: str, acc: uuid.UUID, at: datetime | None = None, key: str = "schedule-1",
    brand: str = BRAND, project: str = "reel-1",
) -> httpx.Response:  # fmt: skip
    r: httpx.Response = await env.send(
        "a", "POST", f"{API}/{brand}/projects/{project}/publications",
        json={"approval_id": approval, "idempotency_key": key,
              "slots": [{"account_id": str(acc), "publish_at": (at or datetime.now(UTC))
                         .isoformat()}]},
    )  # fmt: skip
    return r


async def ready(env: Env, settings: Settings, brand: str = BRAND, **dest: Any) -> tuple[Any, Any]:
    """(scheduled publication, account id): imported, approved and due now."""
    make_folder(settings, brand)
    await grant(env, "a", brand)
    p = await import_project(env, settings, brand=brand)
    platform = dest.pop("platform", "instagram")
    acc = await account(env, brand, platform, **dest.pop("account", {}))
    r = await schedule(env, await approved(env, p, acc, **dest), acc, brand=brand)
    assert r.status_code == 201, r.text
    return r.json()[0], acc


async def step(env: Env, w: ws.StudioWorker) -> None:
    """Run one waiting post, whatever its platform, with every waiting job due now."""
    await env.sql("UPDATE studio.jobs SET run_after = now() WHERE status = 'queued'")
    for lane in PUBLISH.values():
        if await w.run_once(lane):
            return


async def show(env: Env, pub: Any, brand: str = BRAND) -> Any:
    return (await env.get("a", f"{API}/{brand}/publications/{pub['id']}")).json()


async def until_done(env: Env, w: ws.StudioWorker, pub: Any, n: int = 12) -> Any:
    for _ in range(n):
        await step(env, w)
        now = await show(env, pub)
        if now["status"] not in ("scheduled", "processing", "publishing"):
            return now
    raise AssertionError(now)


# --- connecting ------------------------------------------------------------------------------


async def test_connecting_belongs_to_one_person_session_and_brand(
    make_env: EnvFactory,  # noqa: F811
    fake: FakePlatforms,
) -> None:
    async with make_env() as env:
        env.app.state.studio_transport = fake.transport
        for who in ("a", "b"):
            await grant(env, who)
        await grant(env, "a", "svskhd")
        url = f"{API}/{BRAND}/accounts/connect"
        r = await env.send("a", "POST", url, json={"platform": "instagram"})
        assert r.status_code == 200, r.text
        cookie = r.headers["set-cookie"].lower()
        assert "httponly" in cookie and "samesite=lax" in cookie
        state = state_of(r.json()["authorize_url"])
        back = "/api/v1/studio/oauth/instagram/callback"

        async def land(client: Any, **q: str) -> str:
            resp = await client.get(back, params=q)
            assert resp.status_code == 303
            return str(resp.headers["location"])

        # Another browser holding the state, and a forged state in this browser, get nowhere.
        assert "no_pending_login" in await land(env.clients["b"], code="code1", state=state)
        assert "no_pending_login" in await land(env.clients["a"], code="code1", state="x" * 43)
        early = await env.send("a", "POST", f"{url}/complete")
        assert early.json()["detail"]["code"] == "login_not_returned"
        assert "studio_connect=ready" in await land(env.clients["a"], code="code1", state=state)
        assert "duplicate_callback" in await land(env.clients["a"], code="code2", state=state)

        # Another brand of the same person, and another person with the stolen cookie.
        r = await env.send("a", "POST", f"{API}/svskhd/accounts/connect/complete")
        assert (r.status_code, r.json()["detail"]["code"]) == (403, "login_other_owner")
        for c in env.clients["a"].cookies.jar:
            if "studio_oauth" in c.name:
                env.clients["b"].cookies.set(c.name, c.value, domain=c.domain, path=c.path)
        r = await env.send("b", "POST", f"{url}/complete")
        assert (r.status_code, r.json()["detail"]["code"]) == (403, "login_other_owner")
        # The same person in another session.
        await env.sql("UPDATE core.sessions SET id = gen_random_uuid() WHERE user_id = :u",
                      u=env.ids["a"])  # fmt: skip
        r = await env.send("a", "POST", f"{url}/complete")
        assert r.json()["detail"]["code"] == "login_other_owner"
        assert await env.sql("SELECT 1 FROM studio.social_accounts") == []


async def _connect(env: Env, brand: str = BRAND, platform: str = "instagram") -> httpx.Response:
    url = f"{API}/{brand}/accounts/connect"
    r = await env.send("a", "POST", url, json={"platform": platform})
    state = state_of(r.json()["authorize_url"])
    back = f"/api/v1/studio/oauth/{platform}/callback"
    await env.clients["a"].get(back, params={"code": "code1", "state": state})
    out: httpx.Response = await env.send("a", "POST", f"{url}/complete")
    return out


async def test_an_account_serves_one_brand_and_its_login_is_encrypted(
    make_env: EnvFactory,  # noqa: F811
    fake: FakePlatforms,
) -> None:
    async with make_env() as env:
        env.app.state.studio_transport = fake.transport
        await grant(env, "a")
        await grant(env, "a", "svskhd")
        r = await _connect(env)
        assert r.status_code == 200, r.text
        a = r.json()["account"]
        assert (a["external_id"], a["status"]) == ("178400001", "connected")
        assert "long-" not in r.text
        ((sealed, by),) = await env.sql(
            "SELECT credentials_encrypted, connected_by FROM studio.social_accounts"
        )
        assert "long-" not in sealed and by == env.ids["a"]
        # A finished login cannot be used again.
        again = await env.send("a", "POST", f"{API}/{BRAND}/accounts/connect/complete")
        assert again.status_code == 409
        r = await _connect(env, "svskhd")
        assert (r.status_code, r.json()["detail"]["code"]) == (409, "account_in_use")
        assert (await _connect(env)).json()["reconnected"] is True
        r = await env.send("a", "POST", f"{API}/{BRAND}/accounts/{a['id']}/disconnect")
        assert r.json()["account"]["status"] == "disconnected"
        assert await env.sql("SELECT credentials_encrypted FROM studio.social_accounts") == [
            (None,)
        ]
        assert (await _connect(env, "svskhd")).status_code == 200  # free again
        async with env.maker() as db:
            events = set(
                await db.scalars(
                    select(AuditEvent.event_type).where(AuditEvent.actor_user_id == env.ids["a"])
                )
            )
        assert {"studio.account_connected", "studio.account_disconnected"} <= events


async def test_a_login_is_checked_with_the_platform_without_a_post(
    make_env: EnvFactory,  # noqa: F811
    fake: FakePlatforms,
) -> None:
    async with make_env() as env:
        env.app.state.studio_transport = fake.transport
        await grant(env, "a")
        a = (await _connect(env)).json()["account"]
        url = f"{API}/{BRAND}/accounts/{a['id']}/check"
        ok = (await env.send("a", "POST", url)).json()
        assert (ok["ok"], ok["code"], ok["username"]) == (True, None, "motiondozze.official")
        assert ok["quota_total"] == 50 and ok["account"]["status"] == "connected"

        # A problem that passes keeps the login; one the platform refuses does not.
        fake.fault("GET", "/me", httpx.Response(503))
        r = (await env.send("a", "POST", url)).json()
        assert (r["ok"], r["code"], r["account"]["status"]) == (False, "http_503", "connected")
        fake.fault("GET", "/me", meta_error(190))
        r = (await env.send("a", "POST", url)).json()
        assert (r["ok"], r["code"]) == (False, "meta_190")
        assert r["account"]["status"] == "needs_reconnect"
        r = await env.send("a", "POST", url)
        assert (r.status_code, r.json()["detail"]["code"]) == (409, "account_unavailable")
        assert not (fake.containers or fake.posts)
        async with env.maker() as db:
            n = await db.scalar(
                select(func.count()).where(AuditEvent.event_type == "studio.account_checked")
            )
        assert n == 3
        # Another brand's person cannot check it, and the setup page is for administrators.
        await grant(env, "b", "svskhd")
        assert (await env.send("b", "POST", url)).status_code in (403, 404)
        assert (await env.get("b", "/api/v1/studio/publishing/setup")).status_code == 403


# --- scheduling ------------------------------------------------------------------------------


async def test_two_simultaneous_requests_make_one_post(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
) -> None:
    make_folder(settings)
    async with make_env() as env:
        await grant(env, "a")
        p = await import_project(env, settings)
        acc = await account(env)
        ok = await approved(env, p, acc)
        at = datetime.now(UTC) + timedelta(hours=1)
        rs = await asyncio.gather(
            *(schedule(env, ok, acc, at, key=f"different-{i}") for i in range(5))
        )
        assert sorted(r.status_code for r in rs) == [201, 409, 409, 409, 409]
        assert {r.json()["detail"]["code"] for r in rs if r.status_code == 409} == {
            "duplicate_publication"
        }
        # Without the lock and the check, the index alone still refuses a second one.
        with pytest.raises(Exception, match="uq_publications_target"):
            await env.sql(
                "INSERT INTO studio.publications SELECT (jsonb_populate_record(p, "
                "jsonb_build_object('id', gen_random_uuid(), 'idempotency_key', 'other'))).* "
                "FROM studio.publications p"
            )
        won = next(i for i, r in enumerate(rs) if r.status_code == 201)
        same = await schedule(env, ok, acc, at, key=f"different-{won}")
        assert same.json()[0]["id"] == rs[won].json()[0]["id"]
        other = await schedule(env, ok, acc, at + timedelta(hours=1), key=f"different-{won}")
        assert other.json()["detail"]["code"] == "idempotency_conflict"
        assert await env.sql("SELECT count(*) FROM studio.jobs WHERE kind = 'publish'") == [(1,)]


async def test_what_cannot_be_scheduled(make_env: EnvFactory, settings: Settings) -> None:  # noqa: F811
    make_folder(settings)
    async with make_env() as env:
        await grant(env, "a")
        await grant(env, "b", caps=["view", "edit", "approve"])
        p = await import_project(env, settings)
        acc, not_approved = await account(env), await account(env, external_id="2")
        ok = await approved(env, p, acc)
        past = datetime.now(UTC) - timedelta(days=30)

        async def code(*a: Any, **kw: Any) -> str:
            return str((await schedule(env, *a, **kw)).json()["detail"]["code"])

        assert await code(ok, acc, past) == "time_in_past"  # H5: never "send it now"
        assert await code(ok, acc, datetime.now(UTC) + timedelta(days=200)) == "time_too_far"
        assert await code(ok, not_approved) == "destination_not_approved"
        assert await code(str(uuid.uuid4()), acc) == "approval_not_found"
        # C1: there is no way to send text along with a schedule.
        r = await env.send(
            "a", "POST", f"{API}/{BRAND}/projects/reel-1/publications",
            json={"approval_id": ok, "idempotency_key": "12345678", "slots": [
                {"account_id": str(acc), "publish_at": datetime.now(UTC).isoformat(),
                 "caption": "NEVER APPROVED"}]},
        )  # fmt: skip
        assert r.status_code == 422
        slot = {"account_id": str(acc), "publish_at": datetime.now(UTC).isoformat()}
        body = {"approval_id": ok, "idempotency_key": "12345678", "slots": [slot]}
        r = await env.send("b", "POST", f"{API}/{BRAND}/projects/reel-1/publications", json=body)
        assert (r.status_code, r.json()["detail"]["code"]) == (403, "capability_required")
        set_studio_settings(STUDIO.model_copy(update={"STUDIO_PUBLISHING_ENABLED": False}))
        assert await code(ok, acc) == "publishing_disabled"


# --- publishing ------------------------------------------------------------------------------


async def test_a_reel_goes_out_once_with_the_approved_bytes_and_text(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    fake: FakePlatforms,
) -> None:
    async with make_env() as env:
        pub, acc = await ready(env, settings, options={"share_to_feed": True})
        w = worker(settings, env, fake)
        await step(env, w)
        assert (await show(env, pub))["status"] == "processing"
        (c,) = fake.containers.values()
        assert (c["media_type"], c["caption"], c["share_to_feed"]) == (
            "REELS", "How muscles grow", "true",
        )  # fmt: skip
        # Meta downloads the media with no session, from a URL that only works now.
        path = c["video_url"].removeprefix("https://studio.test")
        async with httpx.AsyncClient(
            transport=env.clients["a"]._transport, base_url="https://t"
        ) as anonymous:
            got = await anonymous.get(path)
            assert got.status_code == 200 and got.content.startswith(b"video ")
            assert (await anonymous.get(path[:-1] + "_")).status_code == 404
            done = await until_done(env, w, pub)
            assert (await anonymous.get(path)).status_code == 404
        assert (done["status"], done["post_id"], done["permalink"]) == (
            "published", "p2", "https://post.test/p2",
        )  # fmt: skip
        assert [e["event"] for e in done["events"]] == [
            "scheduled", "processing", "publishing", "published",
        ]  # fmt: skip
        assert done["events"][0]["actor"] == str(env.ids["a"])
        await step(env, w)
        assert fake.count("POST", "media_publish") == 1
        r = await env.send("a", "POST", f"{API}/{BRAND}/publications/{pub['id']}/cancel")
        assert r.json()["detail"]["code"] == "not_cancellable"
        assert acc


@pytest.mark.parametrize(
    ("dest", "urls"),
    [
        ({"post_type": "carousel", "media_asset_ids": ["cover", "cover2"]}, 2),
        ({"post_type": "story", "media_asset_ids": ["cover"]}, 1),
        ({"post_type": "image", "media_asset_ids": ["cover"]}, 1),
        ({"platform": "threads", "post_type": "text"}, 0),
        ({"platform": "threads", "post_type": "video"}, 1),
        ({"platform": "threads", "post_type": "carousel",
          "media_asset_ids": ["cover", "cover2"]}, 2),
        ({"platform": "youtube", "post_type": "short", "options": {"made_for_kids": False}}, 0),
    ],
)  # fmt: skip
async def test_every_post_type(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    fake: FakePlatforms,
    dest: dict[str, Any],
    urls: int,
) -> None:
    async with make_env() as env:
        pub, _ = await ready(env, settings, **dest)
        done = await until_done(env, worker(settings, env, fake), pub)
        assert done["status"] == "published", done
        sent = [k for c in fake.containers.values() for k in c if k in ("image_url", "video_url")]
        assert len(sent) == urls
        assert len(fake.posts) + len(fake.videos) == 1
        if dest["post_type"] == "carousel":
            assert [c["is_carousel_item"] for c in list(fake.containers.values())[:2]] == [
                "true", "true",
            ]  # fmt: skip


async def test_temporary_problems_only_delay_a_post(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    fake: FakePlatforms,
) -> None:
    async with make_env() as env:
        pub, _ = await ready(env, settings)
        w = worker(settings, env, fake)
        # H2: at every stage before the publish call, and a rate limit on the call itself.
        fake.fault("POST", r"/media$", httpx.Response(503), httpx.ReadTimeout("x"))
        fake.fault("GET", r"/c\d+$", httpx.Response(503), httpx.Response(429), meta_error(2))
        fake.fault("GET", "content_publishing_limit", httpx.ConnectError("x"))
        fake.fault("POST", "media_publish", meta_error(4), httpx.ConnectTimeout("x"))
        done = await until_done(env, w, pub, 20)
        assert done["status"] == "published", done
        assert len(fake.posts) == 1


@pytest.mark.parametrize(
    ("status", "end", "posts"),
    [("ERROR", "failed", 0), ("EXPIRED", "published", 1), ("PUBLISHED", "published", 1)],
)
async def test_every_documented_container_status(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    fake: FakePlatforms,
    status: str,
    end: str,
    posts: int,
) -> None:
    async with make_env() as env:
        pub, _ = await ready(env, settings)
        w = worker(settings, env, fake)
        await step(env, w)
        (cid,) = fake.containers
        if status == "PUBLISHED":
            fake.containers[cid]["status"] = "FINISHED"
            fake.publish(cid)
        else:
            fake.containers[cid]["status"] = status
        done = await until_done(env, w, pub)
        assert (done["status"], len(fake.posts)) == (end, posts), done
        assert fake.count("POST", "media_publish") == (1 if status == "EXPIRED" else 0)


async def test_a_full_quota_waits(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    fake: FakePlatforms,
) -> None:
    async with make_env() as env:
        pub, _ = await ready(env, settings)
        fake.quota = 50
        w = worker(settings, env, fake)
        for _ in range(3):
            await step(env, w)
        assert (await show(env, pub))["status"] == "processing" and not fake.posts
        fake.quota = 49
        assert (await until_done(env, w, pub))["status"] == "published"


# --- lost answers and crashes ----------------------------------------------------------------


async def test_a_lost_answer_is_looked_up_and_never_sent_again(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    fake: FakePlatforms,
) -> None:
    async with make_env() as env:
        pub, _ = await ready(env, settings)
        fake.lose_answer()
        done = await until_done(env, worker(settings, env, fake), pub)
        assert (done["status"], done["post_id"]) == ("published", "p2")
        assert "answer_lost" in [e["event"] for e in done["events"]]
        assert fake.count("POST", "media_publish") == 1


async def test_an_unknown_outcome_waits_for_a_person(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    fake: FakePlatforms,
) -> None:
    async with make_env() as env:
        env.app.state.studio_transport = fake.transport
        pub, acc = await ready(env, settings)
        w = worker(settings, env, fake)
        fake.fault("POST", "media_publish", httpx.Response(500))  # and nothing was posted
        for _ in range(6):
            await step(env, w)
        url = f"{API}/{BRAND}/publications/{pub['id']}"
        assert (await show(env, pub))["status"] == "publishing"
        for action, body in (("cancel", None), ("reschedule", {"publish_at": _soon()})):
            r = await env.send("a", "POST", f"{url}/{action}", json=body)
            assert r.status_code == 409, (action, r.text)
        await env.sql("UPDATE studio.publications SET publishing_at = now() - interval '31 min'")
        done = await until_done(env, w, pub)
        assert (done["status"], done["error_code"]) == ("needs_review", "outcome_unknown")
        assert fake.count("POST", "media_publish") == 1
        found = await alerts.collect(env.maker)
        assert [(k, s) for k, _, s, _, _ in found] == [("studio_post", "error")]

        # A post id must really exist on this account.
        r = await env.send("a", "POST", f"{url}/resolve",
                           json={"outcome": "published", "post_id": "p999"})  # fmt: skip
        assert r.json()["detail"]["code"] == "post_not_found"
        r = await env.send("a", "POST", f"{url}/resolve", json={"outcome": "not_posted"})
        assert (r.json()["status"], r.json()["error_code"]) == ("failed", "confirmed_not_posted")
        # Now a new attempt is allowed, with new containers.
        r = await env.send("a", "POST", f"{url}/reschedule", json={"publish_at": _soon(0)})
        assert r.status_code == 200, r.text
        done = await until_done(env, w, pub)
        assert (done["status"], len(fake.posts)) == ("published", 1)
        actors = {e["event"]: e["actor"] for e in done["events"]}
        assert actors["failed"] == str(env.ids["a"]) and acc


def _soon(hours: float = 1) -> str:
    return (datetime.now(UTC) + timedelta(hours=hours)).isoformat()


async def test_a_person_can_confirm_a_post_by_its_id(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    fake: FakePlatforms,
) -> None:
    async with make_env() as env:
        env.app.state.studio_transport = fake.transport
        pub, _ = await ready(env, settings)
        await env.sql("UPDATE studio.publications SET status = 'needs_review', "
                      "publishing_at = now()")  # fmt: skip
        fake.posts.append({"id": "p7", "permalink": "https://post.test/p7"})
        r = await env.send("a", "POST", f"{API}/{BRAND}/publications/{pub['id']}/resolve",
                           json={"outcome": "published", "post_id": "p7"})  # fmt: skip
        assert (r.json()["status"], r.json()["permalink"]) == ("published", "https://post.test/p7")


async def test_a_worker_killed_while_publishing_leaves_one_post_and_blocks_nobody(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    fake: FakePlatforms,
) -> None:
    async with make_env() as env:
        pub, _ = await ready(env, settings)
        other, _ = await ready(env, settings, "svskhd", account={"external_id": "42"})
        dead = worker(settings, env, fake)
        started = asyncio.Event()

        async def hang() -> None:
            started.set()
            await asyncio.sleep(3600)

        handle = fake.handle

        async def killed(r: httpx.Request) -> httpx.Response:
            out = await handle(r)
            if "178400001/media_publish" in r.url.path:
                await hang()  # posted, and the worker dies before it learns that
            return out

        dead.transport = httpx.MockTransport(killed)
        await env.sql("UPDATE studio.jobs SET status = 'cancelled' WHERE brand_id = 'svskhd' "
                      "AND kind = 'publish'")  # fmt: skip
        for _ in range(6):
            task = asyncio.create_task(step(env, dead))
            waiter = asyncio.create_task(started.wait())
            await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
            waiter.cancel()
            if started.is_set():
                break
        assert (await show(env, pub))["status"] == "publishing"
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert len(fake.posts) == 1
        # H4: the other brand goes on while this one's lease is still held.
        await env.sql("UPDATE studio.jobs SET status = 'queued' WHERE brand_id = 'svskhd' "
                      "AND kind = 'publish'")  # fmt: skip
        w = worker(settings, env, fake)
        for _ in range(6):
            await step(env, w)
        assert (await show(env, other, "svskhd"))["status"] == "published"
        assert (await show(env, pub))["status"] == "publishing"
        await env.sql("UPDATE studio.jobs SET locked_until = now() - interval '1 second' "
                      "WHERE status = 'running'")  # fmt: skip
        done = await until_done(env, w, pub)
        assert done["status"] == "published"
        assert fake.count("POST", "178400001/media_publish") == 1


async def everywhere(env: Env, settings: Settings) -> dict[str, Any]:
    """One approved reel, due now on Instagram, Threads and YouTube: platform -> publication."""
    make_folder(settings)
    await grant(env, "a")
    p = await import_project(env, settings)
    kinds = {"instagram": "reel", "threads": "video", "youtube": "short"}
    accs = {k: await account(env, BRAND, k) for k in kinds}
    a = await env.send(
        "a", "POST", f"{API}/{BRAND}/projects/reel-1/approvals",
        json={"revision": p["current_revision"],
              "destinations": [
                  {"account_id": str(accs[k]), "post_type": kinds[k],
                   "options": {"made_for_kids": False} if k == "youtube" else {}}
                  for k in kinds]},
    )  # fmt: skip
    assert a.status_code == 201, a.text
    now = datetime.now(UTC).isoformat()
    r = await env.send(
        "a", "POST", f"{API}/{BRAND}/projects/reel-1/publications",
        json={"approval_id": a.json()["id"], "idempotency_key": "schedule-all",
              "slots": [{"account_id": str(x), "publish_at": now} for x in accs.values()]},
    )  # fmt: skip
    assert r.status_code == 201, r.text
    return {x["platform"]: x for x in r.json()}


@pytest.mark.parametrize("stuck", ["youtube", "instagram", "threads"])
async def test_a_hanging_platform_holds_up_no_other_platform_or_brand(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    fake: FakePlatforms,
    stuck: str,
) -> None:
    async with make_env() as env:
        pubs = await everywhere(env, settings)
        w = worker(settings, env, fake)
        hosts = {"youtube": YT, "instagram": IG, "threads": TH}
        reached, go_on = asyncio.Event(), asyncio.Event()

        async def slow(r: httpx.Request) -> httpx.Response:
            if r.url.host == hosts[stuck] and r.method in ("POST", "PUT") and not go_on.is_set():
                reached.set()
                await go_on.wait()
            return await fake.handle(r)

        w.transport = httpx.MockTransport(slow)

        async def lane(platform: str) -> None:
            await env.sql("UPDATE studio.jobs SET run_after = now() WHERE status = 'queued'")
            await w.run_once(PUBLISH[platform])

        held = asyncio.create_task(lane(stuck))
        await asyncio.wait_for(reached.wait(), 20)
        for other in set(pubs) - {stuck}:
            for _ in range(8):
                await lane(other)
            assert (await show(env, pubs[other]))["status"] == "published", other
        assert (await show(env, pubs[stuck]))["status"] in ("processing", "publishing")
        # The slot of this brand on this platform is taken; nobody starts the post a second time.
        assert await w.run_once(PUBLISH[stuck]) is False
        go_on.set()
        await held
        for _ in range(8):
            await lane(stuck)
        assert (await show(env, pubs[stuck]))["status"] == "published"
        assert fake.count("POST", "/media_publish") == 1
        assert fake.count("POST", "/threads_publish") == 1
        assert len(fake.videos) == 1


# --- deadlines, approvals and accounts -------------------------------------------------------


async def test_a_late_post_is_missed_and_not_sent(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    fake: FakePlatforms,
) -> None:
    async with make_env() as env:
        pub, _ = await ready(env, settings)
        await env.sql("UPDATE studio.publications SET publish_at = now() - interval '2 hours', "
                      "expires_at = now() - interval '1 hour'")  # fmt: skip
        done = await until_done(env, worker(settings, env, fake), pub)
        assert (done["status"], done["error_code"]) == ("missed", "too_late")
        assert fake.calls == []
        # The same without a worker: the scheduler's watch notices.
        r = await env.send("a", "POST", f"{API}/{BRAND}/publications/{pub['id']}/reschedule",
                           json={"publish_at": _soon()})  # fmt: skip
        assert r.json()["status"] == "scheduled"
        await env.sql("UPDATE studio.publications SET publish_at = now() - interval '2 hours', "
                      "expires_at = now() - interval '1 hour'")  # fmt: skip
        async with env.maker() as db, db.begin():
            assert (await publications.watch(db))["missed"] == 1
        assert (await show(env, pub))["status"] == "missed"
        assert await env.sql("SELECT count(*) FROM studio.jobs WHERE kind = 'publish' "
                             "AND status = 'queued'") == [(0,)]  # fmt: skip


async def test_an_edit_stops_a_post_that_is_being_prepared(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    fake: FakePlatforms,
) -> None:
    async with make_env() as env:
        pub, _ = await ready(env, settings)
        w = worker(settings, env, fake)
        await step(env, w)
        r = await env.send("a", "POST", f"{API}/{BRAND}/projects/reel-1/revisions",
                           json={"base_revision": 1, "caption": "Edited"})  # fmt: skip
        assert r.status_code == 200
        now = await show(env, pub)
        assert (now["status"], now["error_code"]) == ("cancelled", "approval_ended")
        for _ in range(3):
            await step(env, w)
        assert fake.count("POST", "media_publish") == 0


async def test_an_altered_approval_is_refused_before_the_publish_call(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    fake: FakePlatforms,
) -> None:
    async with make_env() as env:
        pub, _ = await ready(env, settings)
        w = worker(settings, env, fake)
        await step(env, w)
        await env.sql(
            "UPDATE studio.approvals SET artifact = jsonb_set(artifact, "
            "'{destinations,0,caption}', '\"NEVER APPROVED\"')"
        )
        done = await until_done(env, w, pub)
        assert (done["status"], done["error_code"]) == ("failed", "approval_ended")
        assert not fake.posts


async def test_approving_the_same_content_again_keeps_the_slot(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    fake: FakePlatforms,
) -> None:
    make_folder(settings)
    async with make_env() as env:
        await grant(env, "a")
        p = await import_project(env, settings)
        ig, th = await account(env), await account(env, platform="threads")
        pub = (await schedule(env, await approved(env, p, ig), ig, _in_an_hour())).json()[0]
        both = await env.send(
            "a", "POST", f"{API}/{BRAND}/projects/reel-1/approvals",
            json={"revision": 1, "destinations": [
                {"account_id": str(ig), "post_type": "reel"},
                {"account_id": str(th), "post_type": "text"}]},
        )  # fmt: skip
        now = await show(env, pub)
        assert (now["status"], now["approval_id"]) == ("scheduled", both.json()["id"])
        await approved(env, p, ig, caption="Another text")
        assert (await show(env, pub))["status"] == "cancelled"


def _in_an_hour() -> datetime:
    return datetime.now(UTC) + timedelta(hours=1)


async def test_a_refused_login_fails_the_post_and_asks_to_reconnect(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    fake: FakePlatforms,
) -> None:
    async with make_env() as env:
        pub, acc = await ready(env, settings)
        fake.fault("POST", r"/media$", meta_error(190, 401))
        done = await until_done(env, worker(settings, env, fake), pub)
        assert (done["status"], done["error_code"]) == ("failed", "reconnect_required")
        (a,) = (await env.get("a", f"{API}/{BRAND}/accounts")).json()
        assert (a["id"], a["status"]) == (str(acc), "needs_reconnect")
        # H5: reconnecting later does not send it by itself.
        await env.sql("UPDATE studio.social_accounts SET status = 'connected'")
        await step(env, worker(settings, env, fake))
        assert (await show(env, pub))["status"] == "failed" and not fake.posts


async def test_a_replaced_file_is_not_sent(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    fake: FakePlatforms,
) -> None:
    async with make_env() as env:
        pub, _ = await ready(env, settings)
        reel = next((settings.DATA_ROOT / STUDIO.STUDIO_DIR / "projects").rglob("reel.mp4"))
        reel.write_bytes(b"other " * 100)
        done = await until_done(env, worker(settings, env, fake), pub)
        assert (done["status"], done["error_code"], fake.calls) == ("failed", "asset_changed", [])


async def test_tokens_are_renewed_and_a_refusal_is_visible(
    make_env: EnvFactory,  # noqa: F811
    fake: FakePlatforms,
) -> None:
    async with make_env() as env:
        old = {"connected_at": datetime.now(UTC) - timedelta(days=50),
               "token_expires_at": datetime.now(UTC) + timedelta(days=10)}  # fmt: skip
        ids = [await account(env, external_id=str(i), **old) for i in range(3)]
        await account(env, external_id="fresh")
        fake.fault("GET", "refresh_access_token", httpx.Response(503), meta_error(190))
        n = await accounts.refresh_due(env.maker, STUDIO, Cipher(KEY), Http(fake.transport))
        assert n == {"renewed": 1, "temporary": 1, "needs_reconnect": 1}
        async with env.maker() as db:
            rows = [await db.get_one(StudioSocialAccount, i) for i in ids]
        assert sorted(a.status for a in rows) == ["connected", "connected", "needs_reconnect"]
        new = next(a for a in rows if a.status == "connected" and a.last_error_code is None)
        assert unseal(Cipher(KEY), new).access_token.startswith("long-")
        assert [k for k, *_ in await alerts.collect(env.maker)] == ["studio_account"]


async def test_disconnecting_cancels_waiting_posts_only(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    fake: FakePlatforms,
) -> None:
    async with make_env() as env:
        pub, acc = await ready(env, settings)
        await step(env, worker(settings, env, fake))
        url = f"{API}/{BRAND}/accounts/{acc}/disconnect"
        assert (await env.send("a", "POST", url)).json()["detail"]["code"] == "account_busy"
        await env.sql("UPDATE studio.publications SET status = 'scheduled'")
        r = await env.send("a", "POST", url)
        assert r.json()["cancelled"] == [pub["id"]]
        # A publish job is never cancelled behind the publication's back.
        (row,) = await env.sql("SELECT id FROM studio.jobs WHERE kind = 'publish'")
        r = await env.send("a", "POST", f"{API}/{BRAND}/jobs/{row[0]}/cancel")
        assert r.json()["detail"]["code"] == "not_cancellable"


async def test_a_worker_without_the_lease_cannot_start_the_publish_call(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    fake: FakePlatforms,
) -> None:
    async with make_env() as env:
        pub, _ = await ready(env, settings)
        w = worker(settings, env, fake)
        await step(env, w)

        handle = fake.handle

        async def lose_lease(r: httpx.Request) -> httpx.Response:
            if "content_publishing_limit" in r.url.path:
                await env.sql("UPDATE studio.jobs SET lease_token = gen_random_uuid() "
                              "WHERE status = 'running'")  # fmt: skip
            return await handle(r)

        w.transport = httpx.MockTransport(lose_lease)
        await step(env, w)
        assert fake.count("POST", "media_publish") == 0
        async with env.maker() as db:
            row = await db.get_one(StudioPublication, uuid.UUID(pub["id"]))
        assert row.status == "processing"
        with pytest.raises(StudioError):
            async with env.maker() as db:
                await publications.get(db, "svskhd", row.id)  # another brand never sees it


async def test_key_rotation_covers_publishing_logins(
    make_env: EnvFactory,  # noqa: F811
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.workers import settings_key

    async with make_env() as env:
        acc = await account(env)
        new = Fernet.generate_key().decode()
        settings.SETTINGS_MASTER_KEY = SecretStr(f"{new},{KEY}")
        monkeypatch.setattr(settings_key, "get_env_settings", lambda: settings)
        assert await settings_key.run("rotate") == 0
        async with env.maker() as db:
            a = await db.get_one(StudioSocialAccount, acc)
        assert unseal(Cipher(new), a).access_token == "tok"  # the old key is not needed any more
        settings.SETTINGS_MASTER_KEY = SecretStr(Fernet.generate_key().decode())
        assert await settings_key.run("check") == 1
