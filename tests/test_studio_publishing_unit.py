"""Studio publishing without a database: platform rules, error classes, OAuth identities, the
resumable upload and log redaction."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr, ValidationError

from app.core.logging import scrub
from app.models.studio import StudioSocialAccount
from app.services.app_settings import Cipher
from app.studio import oauth
from app.studio.credentials import Tokens, seal, unseal
from app.studio.errors import StudioError
from app.studio.platforms import platform_for, rules
from app.studio.platforms.base import (
    AuthExpired,
    Http,
    Post,
    Posted,
    Ready,
    Rejected,
    Temporary,
    Uncertain,
    Wait,
    failure,
)
from app.studio.platforms.youtube import CHUNK
from app.studio.settings import StudioSettings
from tests.studio_platforms import FakePlatforms, meta_error

STUDIO = StudioSettings(
    STUDIO_PUBLIC_BASE_URL="https://studio.test",
    STUDIO_INSTAGRAM_APP_ID="ig-app",
    STUDIO_INSTAGRAM_APP_SECRET=SecretStr("ig-secret-value"),
    STUDIO_THREADS_APP_ID="th-app",
    STUDIO_THREADS_APP_SECRET=SecretStr("th-secret-value"),
    STUDIO_YOUTUBE_CLIENT_ID="yt-app",
    STUDIO_YOUTUBE_CLIENT_SECRET=SecretStr("yt-secret-value"),
)
VIDEO = {"assetId": "video", "sha256": "a" * 64, "bytes": 1000, "mediaType": "video/mp4"}
JPEG = {"assetId": "cover", "sha256": "b" * 64, "bytes": 1000, "mediaType": "image/jpeg"}
PNG = {**JPEG, "mediaType": "image/png"}


def dest(platform: str = "instagram", kind: str = "reel", **kw: Any) -> dict[str, Any]:
    d = {"platform": platform, "postType": kind, "title": "T", "caption": "C", "media": [],
         "options": {"made_for_kids": False} if platform == "youtube" else {},
         "externalId": "178400001"}  # fmt: skip
    return {**d, **kw}


@pytest.mark.parametrize(
    ("d", "video", "cover", "code"),
    [
        (dest(), None, None, "video_required"),
        (dest(), VIDEO, PNG, "unsupported_image"),
        (dest(), {**VIDEO, "mediaType": "video/webm"}, None, "unsupported_video"),
        (dest(), {**VIDEO, "bytes": 301 * 1024**2}, None, "video_too_large"),
        (dest(caption="x" * 2201), VIDEO, None, "caption_too_long"),
        (dest(caption="#a " * 31), VIDEO, None, "too_many_hashtags"),
        (dest(caption="@ab " * 21), VIDEO, None, "too_many_mentions"),
        (dest(media=[VIDEO]), VIDEO, None, "media_count"),
        (dest(options={"sound": "x"}), VIDEO, None, "unsupported_option"),
        (dest(options={"share_to_feed": 1}), VIDEO, None, "unsupported_option"),
        (dest(kind="image", media=[PNG]), None, None, "unsupported_image"),
        (dest(kind="carousel", media=[JPEG]), None, None, "media_count"),
        (dest(kind="carousel", media=[JPEG] * 21), None, None, "media_count"),
        (dest("threads", "text", caption=" "), None, None, "text_required"),
        (dest("threads", "text", caption="x" * 501), None, None, "caption_too_long"),
        (dest("threads", "text", caption="\U0001f600" * 126), None, None, "caption_too_long"),
        (dest("youtube", "video", title="x" * 101), VIDEO, None, "title_length"),
        (dest("youtube", "video", title="a<b"), VIDEO, None, "invalid_characters"),
        (dest("youtube", "video", options={}), VIDEO, None, "made_for_kids_required"),
    ],
)
def test_a_format_problem_is_named_before_posting(
    d: dict[str, Any], video: Any, cover: Any, code: str
) -> None:
    with pytest.raises(StudioError) as e:
        rules.check(d, video, cover)
    assert (e.value.status, e.value.code) == (422, code)


def test_accepted_formats() -> None:
    rules.check(dest(options={"share_to_feed": True}), VIDEO, JPEG)
    rules.check(dest(kind="story"), VIDEO, None)
    rules.check(dest(kind="story", media=[JPEG]), None, None)
    rules.check(dest(kind="carousel", media=[JPEG, VIDEO]), None, None)
    rules.check(dest("threads", "image", media=[PNG]), None, None)
    rules.check(dest("youtube", "short", caption="x" * 5000), VIDEO, PNG)


def test_error_classes() -> None:
    assert isinstance(failure(meta_error(190, 401)), AuthExpired)
    assert isinstance(failure(meta_error(4)), Temporary)
    assert isinstance(failure(meta_error(100)), Rejected)
    assert isinstance(failure(httpx.Response(503, text="<html>")), Temporary)
    e = failure(httpx.Response(429, headers={"retry-after": "30"}))
    assert isinstance(e, Temporary) and e.retry_after == 30
    assert isinstance(failure(httpx.Response(400, json={"error": "invalid_grant"})), AuthExpired)


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        (httpx.ConnectError("refused"), Temporary),  # certainly not sent
        (httpx.ReadTimeout("slow"), Uncertain),
        (httpx.RemoteProtocolError("closed"), Uncertain),
        (httpx.Response(503), Uncertain),
        (httpx.Response(200, text="not json"), Uncertain),
        (meta_error(2), Uncertain),  # "service unavailable" says nothing about the post
        (meta_error(4), Temporary),  # a rate limit refused it
        (httpx.Response(429), Temporary),
        (meta_error(100), Rejected),
        (meta_error(190, 401), AuthExpired),
    ],
)
async def test_only_a_clear_refusal_of_the_publish_call_may_be_repeated(
    reply: Any, error: type[Exception]
) -> None:
    def answer(_: httpx.Request) -> httpx.Response:
        if isinstance(reply, Exception):
            raise reply
        return reply

    with pytest.raises(error):
        await Http(httpx.MockTransport(answer)).publish("POST", "https://x.test/")


async def test_instagram_ids_are_not_the_same_number() -> None:
    fake = FakePlatforms()
    ig = platform_for("instagram", STUDIO, Http(fake.transport))
    who = await ig.connect("code")
    # The token named the app-scoped id 9001; publishing needs the professional account id.
    assert (who.external_id, who.username) == ("178400001", "motiondozze.official")
    assert who.expires_in == 5184000 and who.tokens.access_token.startswith("long-")
    fake.ig = {**fake.ig, "id": "1", "user_id": "2"}
    fake.fault("POST", "oauth/access_token",
               httpx.Response(200, json={"access_token": "t", "user_id": 3}))  # fmt: skip
    with pytest.raises(Rejected, match="different accounts"):
        await ig.connect("code")


async def test_instagram_refuses_a_login_that_may_not_publish() -> None:
    fake = FakePlatforms()
    ig = platform_for("instagram", STUDIO, Http(fake.transport))
    only = {"access_token": "t", "user_id": 9001, "permissions": "instagram_business_basic"}
    fake.fault("POST", "oauth/access_token", httpx.Response(200, json=only))
    with pytest.raises(Rejected, match="instagram_business_content_publish") as e:
        await ig.connect("code")
    assert e.value.code == "missing_permission"


@pytest.mark.parametrize(
    ("name", "account", "username", "quota"),
    [
        ("instagram", "178400001", "motiondozze.official", (7, 50)),
        ("threads", "555", "threads.user", (7, 50)),
        ("youtube", "UC1", "@channel", (None, None)),
    ],
)
async def test_a_check_reads_and_never_posts(
    name: str, account: str, username: str, quota: tuple[int | None, int | None]
) -> None:
    fake = FakePlatforms()
    fake.quota = 7
    p = platform_for(name, STUDIO, Http(fake.transport))
    tokens = Tokens("t", "r")
    found = await p.check(account, tokens)
    assert (found.username, found.quota_used, found.quota_total) == (username, *quota)
    with pytest.raises(Rejected, match="different"):
        await p.check("999", tokens)
    assert not (fake.containers or fake.posts or fake.uploads)


def test_the_setup_names_what_is_missing_and_never_a_value() -> None:
    bare = StudioSettings(_env_file=None)
    assert bare.platform_missing("youtube") == [
        "STUDIO_PUBLIC_BASE_URL", "STUDIO_YOUTUBE_CLIENT_ID", "STUDIO_YOUTUBE_CLIENT_SECRET",
    ]  # fmt: skip
    for p in ("instagram", "threads", "youtube"):
        assert set(bare.platform_missing(p)) <= set(StudioSettings.model_fields)
        assert STUDIO.platform_missing(p) == [] and STUDIO.platform_ready(p)


async def test_youtube_needs_every_permission_and_a_lasting_login() -> None:
    fake = FakePlatforms()
    yt = platform_for("youtube", STUDIO, Http(fake.transport))
    who = await yt.connect("code")
    assert (who.external_id, who.username, who.tokens.refresh_token) == (
        "UC1", "@channel", "g-refresh",
    )  # fmt: skip
    fake.scope = "https://www.googleapis.com/auth/youtube.upload"
    with pytest.raises(Rejected) as e:
        await yt.connect("code")
    assert e.value.code == "missing_permission"
    assert "access_type=offline" in yt.authorize_url("s") and "prompt=consent" in (
        yt.authorize_url("s")
    )


def make_post(data: bytes, remote: dict[str, Any], saved: list[dict[str, Any]]) -> Post:
    async def save() -> None:
        saved.append(dict(remote))

    async def read(_: str, offset: int, length: int) -> bytes:
        return data[offset : offset + length]

    async def url(asset: str) -> str:
        return f"https://studio.test/api/public/studio-media/{asset}"

    return Post(
        destination=dest("youtube", "video"), video={**VIDEO, "bytes": len(data)}, cover=None,
        remote=remote, publishing_at=None, save=save, media_url=url, read=read,
    )  # fmt: skip


async def test_an_interrupted_youtube_upload_continues_where_it_stopped() -> None:
    fake = FakePlatforms()
    yt = platform_for("youtube", STUDIO, Http(fake.transport))
    data = bytes(range(256)) * 4096 * 20  # 20 MiB: three parts
    remote: dict[str, Any] = {}
    saved: list[dict[str, Any]] = []
    # The connection breaks after the first part was received.
    calls = {"n": 0}
    handle = fake.handle

    async def breaking(r: httpx.Request) -> httpx.Response:
        if r.url.path.endswith("/session") and r.content:
            calls["n"] += 1
            if calls["n"] == 2:
                raise httpx.ReadError("broken")
        return await handle(r)

    broken = platform_for("youtube", STUDIO, Http(httpx.MockTransport(breaking)))
    with pytest.raises(Temporary):
        await broken.prepare(make_post(data, remote, saved), "UC1", Tokens("", "g-refresh"))
    post = make_post(data, remote, saved)
    assert remote["sent"] == CHUNK
    assert await yt.prepare(post, "UC1", Tokens("", "g-refresh")) == Ready()
    (uid,) = fake.uploads
    assert bytes(fake.uploads[uid]) == data  # the fake refuses a repeated or skipped part
    # Nobody could see it until the publish step, which may be repeated.
    assert fake.videos[uid]["meta"]["status"]["privacyStatus"] == "private"
    for _ in range(2):
        assert (await yt.publish(post, "UC1", Tokens("", "g-refresh"))).post_id == uid
    assert fake.videos[uid]["meta"]["status"]["privacyStatus"] == "public"
    assert isinstance(await yt.reconcile(post, "UC1", Tokens("", "g-refresh")), Posted)


async def test_an_upload_address_outside_google_is_refused() -> None:
    fake = FakePlatforms()
    elsewhere = httpx.Response(200, headers={"location": "https://googleapis.com.evil.test/x"})
    fake.fault("POST", "upload/youtube/v3/videos", elsewhere)
    yt = platform_for("youtube", STUDIO, Http(fake.transport))
    with pytest.raises(Temporary, match="upload address"):
        await yt.prepare(make_post(b"x", {}, []), "UC1", Tokens("", "r"))


async def test_a_processing_video_is_waited_for() -> None:
    fake = FakePlatforms()
    yt = platform_for("youtube", STUDIO, Http(fake.transport))
    post = make_post(b"x" * 10, {}, [])
    await yt.prepare(post, "UC1", Tokens("", "r"))
    fake.videos[post.remote["video_id"]]["state"] = "uploaded"
    assert isinstance(await yt.prepare(post, "UC1", Tokens("", "r")), Wait)
    fake.videos[post.remote["video_id"]]["state"] = "rejected"
    with pytest.raises(Rejected):
        await yt.prepare(post, "UC1", Tokens("", "r"))


def test_credentials_open_only_for_the_account_they_were_sealed_for() -> None:
    cipher = Cipher(Fernet.generate_key().decode())

    def account(**kw: Any) -> StudioSocialAccount:
        return StudioSocialAccount(
            **{"brand_id": "motiondozze", "platform": "instagram", "external_id": "1",
               "username": "u", "status": "connected", **kw}
        )  # fmt: skip

    a = account()
    a.credentials_encrypted = seal(cipher, a, Tokens("secret-token", "refresh"))
    assert "secret-token" not in a.credentials_encrypted
    assert unseal(cipher, a).access_token == "secret-token"
    assert "secret-token" not in repr(unseal(cipher, a))
    for kw in ({"brand_id": "svskhd"}, {"external_id": "2"}, {"platform": "threads"}):
        with pytest.raises(StudioError) as e:
            unseal(cipher, account(**kw, credentials_encrypted=a.credentials_encrypted))
        assert e.value.code == "credentials_mismatch"
    with pytest.raises(StudioError):
        unseal(Cipher(Fernet.generate_key().decode()), a)


def test_state_and_settings_validation() -> None:
    s = "a" * 43
    assert oauth.same_state(s, s)
    assert not oauth.same_state(s, "b" * 43)
    assert not oauth.same_state(None, None)
    assert not oauth.same_state("", "")
    for bad in ("http://x.test", "https://x.test/path", "https://u@x.test", "x.test"):
        with pytest.raises(ValidationError):
            StudioSettings(STUDIO_PUBLIC_BASE_URL=bad)
    assert not StudioSettings().platform_ready("instagram")
    assert STUDIO.platform_ready("youtube")


def test_secrets_in_urls_are_redacted_from_logs() -> None:
    for text in (
        "/api/public/studio-media/abcDEF123_-x",
        "https://graph.instagram.com/access_token?client_secret=abcDEF123_-x&grant_type=y",
        "https://youtube.googleapis.com/upload?upload_id=abcDEF123_-x",
        "/api/v1/studio/oauth/instagram/callback?code=abcDEF123_-x&state=abcDEF123_-x",
    ):
        assert "abcDEF123" not in scrub(text), text
