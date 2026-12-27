"""Instagram (API with Instagram Login) and Threads: containers, then one publish call.

Both work the same way: create a container per item from a public media URL, poll it until
FINISHED, then publish it. A container that is never published expires after 24 hours, so
creating one again is harmless; the publish call is made once and otherwise reconciled.

IDs (H1 of the PR #111 review): Instagram's token exchange returns the app-scoped user ID. `/me`
returns that as `id` and the professional account ID, which publishing uses, as `user_id`.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from app.studio.credentials import Tokens
from app.studio.platforms import insights
from app.studio.platforms.base import (
    AuthExpired,
    Checked,
    Http,
    Identity,
    Metrics,
    NotPosted,
    PlatformError,
    Post,
    Posted,
    Ready,
    Rejected,
    Temporary,
    Wait,
    callback_url,
)
from app.studio.platforms.rules import is_image
from app.studio.settings import StudioSettings

# Meta: "once per minute, for no more than 5 minutes"; long videos take longer, so go on slower.
POLL_S = 60
SLOW_POLL_S = 180
QUOTA_WAIT_S = 1800


class _Meta:
    name: str
    scopes: tuple[str, ...]
    graph: str
    exchange_grant: str
    refresh_grant: str
    create_path: str
    publish_path: str
    quota_path: str
    posts_path: str
    status_field: str
    text_field: str
    caption_field: str

    def __init__(self, studio: StudioSettings, http: Http) -> None:
        self.studio, self.http = studio, http

    # --- connecting ---------------------------------------------------------------------

    async def _long_lived(self, short: str) -> tuple[str, int]:
        _, secret = self.studio.app_credentials(self.name)
        doc = await self.http.json(
            "GET", f"{self._host}/access_token",
            params={"grant_type": self.exchange_grant, "client_secret": secret,
                    "access_token": short},
        )  # fmt: skip
        return str(doc["access_token"]), int(doc["expires_in"])

    async def refresh(self, tokens: Tokens) -> tuple[Tokens, int | None]:
        doc = await self.http.json(
            "GET", f"{self._host}/refresh_access_token",
            params={"grant_type": self.refresh_grant, "access_token": tokens.access_token},
        )  # fmt: skip
        return Tokens(str(doc["access_token"])), int(doc["expires_in"])

    @property
    def _host(self) -> str:
        return self.graph.rsplit("/", 1)[0]

    def _form(self, code: str) -> dict[str, str]:
        cid, secret = self.studio.app_credentials(self.name)
        return {
            "client_id": cid,
            "client_secret": secret,
            "grant_type": "authorization_code",
            "redirect_uri": callback_url(self.studio, self.name),
            "code": code,
        }

    def _authorize(self, base: str, state: str) -> str:
        cid, _ = self.studio.app_credentials(self.name)
        query = {
            "client_id": cid,
            "redirect_uri": callback_url(self.studio, self.name),
            "response_type": "code",
            "scope": ",".join(self.scopes),
            "state": state,
        }
        return f"{base}?{urlencode(query)}"

    # --- requests -----------------------------------------------------------------------

    async def _get(self, path: str, tokens: Tokens, **params: str) -> dict[str, Any]:
        return await self.http.json(
            "GET", f"{self.graph}/{path}", params={**params, "access_token": tokens.access_token}
        )

    async def _create(self, account: str, tokens: Tokens, **fields: str) -> str:
        doc = await self.http.json(
            "POST", f"{self.graph}/{account}/{self.create_path}",
            data={**fields, "access_token": tokens.access_token},
        )  # fmt: skip
        if not doc.get("id"):
            raise Temporary("invalid_answer", "No container id was returned.")
        return str(doc["id"])

    async def _status(self, container: str, tokens: Tokens) -> tuple[str, str]:
        doc = await self._get(container, tokens, fields=self.status_field)
        return (
            str(doc.get("status_code") or doc.get("status") or ""),
            str(doc.get("error_message") or doc.get("status") or ""),
        )

    # --- preparing ----------------------------------------------------------------------

    async def _item(self, post: Post, m: dict[str, Any], child: bool) -> dict[str, str]:
        raise NotImplementedError

    async def _single(self, post: Post) -> dict[str, str]:
        raise NotImplementedError

    async def prepare(self, post: Post, account: str, tokens: Tokens) -> Ready | Wait | Posted:
        r = post.remote
        text = {self.caption_field: post.destination["caption"]}
        if post.kind == "carousel":
            children: list[str] = r.setdefault("children", [])
            for m in post.destination["media"][len(children) :]:
                fields = await self._item(post, m, child=True)
                children.append(await self._create(account, tokens, **fields))
                await post.save()
            if not r.get("container"):
                for c in children:
                    if (wait := await self._pending(post, c, tokens)) is not None:
                        return wait
                r["container"] = await self._create(
                    account, tokens, media_type="CAROUSEL", children=",".join(children), **text
                )
                await post.save()
        elif not r.get("container"):
            fields = await self._single(post)
            if post.kind != "story" and post.destination["caption"]:
                fields.update(text)
            r["container"] = await self._create(account, tokens, **fields)
            await post.save()
        wait = await self._pending(post, r["container"], tokens)
        if wait is not None:
            return wait
        return await self._quota(account, tokens) or Ready()

    async def _pending(self, post: Post, container: str, tokens: Tokens) -> Wait | Posted | None:
        """None when FINISHED."""
        status, detail = await self._status(container, tokens)
        if status == "FINISHED":
            return None
        if status == "IN_PROGRESS":
            n = post.remote["polls"] = int(post.remote.get("polls", 0)) + 1
            await post.save()
            return Wait("processing", POLL_S if n <= 5 else SLOW_POLL_S)
        if status == "PUBLISHED" and container == post.remote.get("container"):
            return await self._published(post, container, tokens)
        if status == "EXPIRED":  # never published within 24 hours: start again
            post.remote.clear()
            await post.save()
            return Wait("container_expired", 5)
        if status == "ERROR":
            raise Rejected("container_error", f"{self.name} could not process the media: {detail}")
        raise Temporary("unknown_status", f"Container status {status[:40]!r}")

    async def _usage(self, account: str, tokens: Tokens) -> tuple[int | None, int | None]:
        """(posts used, posts allowed) in the platform's own 24 hours; None when not answered."""
        doc = await self._get(f"{account}/{self.quota_path}", tokens, fields="quota_usage,config")
        rows = doc.get("data") or [{}]
        used, total = rows[0].get("quota_usage"), (rows[0].get("config") or {}).get("quota_total")
        return used if isinstance(used, int) else None, total if isinstance(total, int) else None

    async def _quota(self, account: str, tokens: Tokens) -> Wait | None:
        used, total = await self._usage(account, tokens)
        if used is not None and total is not None and used >= total:
            return Wait("platform_quota", QUOTA_WAIT_S)
        return None

    # --- publishing ---------------------------------------------------------------------

    async def publish(self, post: Post, account: str, tokens: Tokens) -> Posted:
        try:
            doc = await self.http.publish(
                "POST", f"{self.graph}/{account}/{self.publish_path}",
                data={"creation_id": post.remote["container"],
                      "access_token": tokens.access_token},
            )  # fmt: skip
        except Rejected as exc:
            if exc.code.startswith("meta_9007"):  # the media is not ready yet
                raise Temporary(exc.code, exc.message) from None
            raise
        post_id = str(doc.get("id") or "") or None
        return Posted(post_id, await self._permalink(post_id, tokens))

    async def _permalink(self, post_id: str | None, tokens: Tokens) -> str | None:
        """Best effort: the post is live whether or not its link can be read now."""
        if post_id is None:
            return None
        try:
            return str((await self._get(post_id, tokens, fields="permalink"))["permalink"])
        except (PlatformError, KeyError):
            return None

    async def _published(self, post: Post, container: str, tokens: Tokens) -> Posted:
        raise NotImplementedError

    async def _find(self, post: Post, account: str, tokens: Tokens) -> Posted | None:
        """The one recent post with exactly this text, made since the publish call."""
        since = (post.publishing_at or datetime.now(UTC) - timedelta(days=1)) - timedelta(minutes=2)
        doc = await self._get(
            f"{account}/{self.posts_path}", tokens,
            fields=f"id,permalink,timestamp,{self.text_field}", limit="25",
        )  # fmt: skip
        want = post.destination["caption"].strip()
        found = [
            m
            for m in doc.get("data", [])
            if str(m.get(self.text_field) or "").strip() == want and _time(m) >= since
        ]
        if len(found) != 1:
            return None
        return Posted(str(found[0]["id"]), found[0].get("permalink"))

    async def reconcile(
        self, post: Post, account: str, tokens: Tokens
    ) -> Posted | NotPosted | None:
        """None = still unknown. FINISHED does not prove that a lost publish call failed."""
        status, detail = await self._status(post.remote["container"], tokens)
        if status == "PUBLISHED":
            return await self._published(post, post.remote["container"], tokens)
        found = await self._find(post, account, tokens) if post.kind != "story" else None
        if found is not None:
            return found
        if status in ("ERROR", "EXPIRED"):
            return NotPosted(
                f"container_{status.lower()}", f"{self.name} did not post it. {detail}"
            )
        return None

    async def lookup(self, post_id: str, account: str, tokens: Tokens) -> Posted | None:
        """A post of this account by its id."""
        doc = await self._get(f"{account}/{self.posts_path}", tokens, fields="id,permalink",
                              limit="100")  # fmt: skip
        for m in doc.get("data", []):
            if str(m.get("id")) == post_id:
                return Posted(post_id, m.get("permalink"))
        return None

    # --- insights -----------------------------------------------------------------------

    async def _insights(self, path: str, tokens: Tokens, metrics: str, **params: str) -> Metrics:
        return insights.read_meta(await self._get(path, tokens, metric=metrics, **params))

    async def _optional(self, path: str, tokens: Tokens, metrics: str, **params: str) -> Metrics:
        """Numbers some posts or accounts do not have; a refusal means "not available"."""
        try:
            return await self._insights(path, tokens, metrics, **params)
        except Rejected:
            return {}


def _time(m: dict[str, Any]) -> datetime:
    try:
        return datetime.strptime(str(m.get("timestamp")), "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)


def _flag(v: Any) -> str:
    return "true" if v else "false"


class Instagram(_Meta):
    name = "instagram"
    scopes: tuple[str, ...] = (
        "instagram_business_basic",
        "instagram_business_content_publish",
        "instagram_business_manage_insights",
    )
    exchange_grant, refresh_grant = "ig_exchange_token", "ig_refresh_token"
    create_path, publish_path = "media", "media_publish"
    quota_path, posts_path = "content_publishing_limit", "media"
    status_field, text_field, caption_field = "status_code,status", "caption", "caption"

    def __init__(self, studio: StudioSettings, http: Http) -> None:
        super().__init__(studio, http)
        self.graph = f"https://graph.instagram.com/{studio.STUDIO_INSTAGRAM_API_VERSION}"

    def authorize_url(self, state: str) -> str:
        return self._authorize("https://www.instagram.com/oauth/authorize", state)

    async def connect(self, code: str) -> Identity:
        doc = await self.http.json(
            "POST", "https://api.instagram.com/oauth/access_token", data=self._form(code)
        )
        if isinstance(doc.get("data"), list) and doc["data"]:  # both documented shapes
            doc = doc["data"][0]
        granted = doc.get("permissions") or []
        scopes = granted.split(",") if isinstance(granted, str) else [str(p) for p in granted]
        # Only when the answer lists them: a list without publishing would fail at the first post.
        if scopes and (missing := [s for s in self.scopes[:2] if s not in scopes]):
            raise Rejected(
                "missing_permission", f"Allow every requested permission; missing: {missing[0]}."
            )
        token, expires = await self._long_lived(str(doc["access_token"]))
        me = await self._get("me", Tokens(token), fields="id,user_id,username")
        if str(doc.get("user_id")) not in (str(me.get("id")), str(me.get("user_id"))):
            raise Rejected("identity_mismatch", "The login and the profile are different accounts.")
        if not me.get("user_id"):
            raise Rejected("not_professional", "Only a professional Instagram account can publish.")
        return Identity(
            str(me["user_id"]), str(me.get("username") or ""), Tokens(token), scopes, expires
        )

    async def check(self, account: str, tokens: Tokens) -> Checked:
        me = await self._get("me", tokens, fields="id,user_id,username")
        if str(me.get("user_id")) != account:
            raise Rejected("identity_mismatch", "The login belongs to a different account.")
        return Checked(str(me.get("username") or ""), *await self._usage(account, tokens))

    async def _item(self, post: Post, m: dict[str, Any], child: bool) -> dict[str, str]:
        url = await post.media_url(m["assetId"])
        fields = {"image_url": url} if is_image(m) else {"video_url": url, "media_type": "VIDEO"}
        return {**fields, "is_carousel_item": "true"} if child else fields

    async def _single(self, post: Post) -> dict[str, str]:
        if post.kind == "image":
            return await self._item(post, post.destination["media"][0], child=False)
        m = post.main_video
        assert m is not None  # platforms/rules.py
        if post.kind == "story":
            return {**await self._item(post, m, child=False), "media_type": "STORIES"}
        fields = {"media_type": "REELS", "video_url": await post.media_url(m["assetId"])}
        if post.cover:
            fields["cover_url"] = await post.media_url(post.cover["assetId"])
        if "share_to_feed" in post.destination["options"]:
            fields["share_to_feed"] = _flag(post.destination["options"]["share_to_feed"])
        return fields

    async def _published(self, post: Post, container: str, tokens: Tokens) -> Posted:
        """The container says PUBLISHED; its post id is found by text when that is unique."""
        if post.kind == "story":
            return Posted(None)
        account = post.destination["externalId"]
        try:
            return await self._find(post, account, tokens) or Posted(None)
        except (AuthExpired, Rejected):
            return Posted(None)

    async def post_insights(
        self, post_id: str, kind: str, published_at: datetime, tokens: Tokens
    ) -> Metrics:
        path = f"{post_id}/insights"
        if kind == "story":  # readable for 24 hours only
            return await self._insights(
                path, tokens, "views,reach,shares,total_interactions,replies"
            )
        out = await self._insights(
            path, tokens, "views,reach,likes,comments,saved,shares,total_interactions"
        )
        more = (
            ("ig_reels_avg_watch_time,ig_reels_video_view_total_time", "reels_skip_rate")
            if kind in ("reel", "video")
            else ("follows,profile_visits",)
        )
        for metrics in more:
            out |= await self._optional(path, tokens, metrics)
        return out

    async def followers(self, account: str, tokens: Tokens) -> int | None:
        return insights.count((await self._get("me", tokens, fields="followers_count")).get(
            "followers_count"))  # fmt: skip

    async def account_insights(
        self, account: str, start: datetime, end: datetime, tokens: Tokens
    ) -> Metrics:
        path, when = f"{account}/insights", insights.unix_range(start, end)
        common = {"period": "day", "metric_type": "total_value", **when}
        out = await self._insights(path, tokens, "reach,views,total_interactions", **common)
        return out | await self._optional(path, tokens, "accounts_engaged", **common)


class Threads(_Meta):
    name = "threads"
    scopes: tuple[str, ...] = (
        "threads_basic",
        "threads_content_publish",
        "threads_manage_insights",
    )
    graph = "https://graph.threads.com/v1.0"
    exchange_grant, refresh_grant = "th_exchange_token", "th_refresh_token"
    create_path, publish_path = "threads", "threads_publish"
    quota_path, posts_path = "threads_publishing_limit", "threads"
    status_field, text_field, caption_field = "status,error_message", "text", "text"

    def authorize_url(self, state: str) -> str:
        return self._authorize("https://threads.com/oauth/authorize", state)

    async def connect(self, code: str) -> Identity:
        doc = await self.http.json(
            "POST", f"{self._host}/oauth/access_token", data=self._form(code)
        )
        token, expires = await self._long_lived(str(doc["access_token"]))
        user = str(doc["user_id"])
        me = await self._get(user, Tokens(token), fields="id,username")
        if str(me.get("id")) != user:
            raise Rejected("identity_mismatch", "The login and the profile are different accounts.")
        # Threads does not list the granted permissions; a missing one fails when it is used.
        return Identity(
            user, str(me.get("username") or ""), Tokens(token), list(self.scopes), expires
        )

    async def check(self, account: str, tokens: Tokens) -> Checked:
        me = await self._get("me", tokens, fields="id,username")
        if str(me.get("id")) != account:
            raise Rejected("identity_mismatch", "The login belongs to a different account.")
        # Reading the limit needs the publishing permission, which the login did not list.
        return Checked(str(me.get("username") or ""), *await self._usage(account, tokens))

    async def _item(self, post: Post, m: dict[str, Any], child: bool) -> dict[str, str]:
        url = await post.media_url(m["assetId"])
        kind = "image" if is_image(m) else "video"
        fields = {"media_type": kind.upper(), f"{kind}_url": url}
        return {**fields, "is_carousel_item": "true"} if child else fields

    async def _single(self, post: Post) -> dict[str, str]:
        if post.kind == "text":
            return {"media_type": "TEXT"}
        m = post.main_video if post.kind == "video" else post.destination["media"][0]
        assert m is not None  # platforms/rules.py
        return await self._item(post, m, child=False)

    async def _published(self, post: Post, container: str, tokens: Tokens) -> Posted:
        """Documented: publishing a PUBLISHED container again returns the existing post's id."""
        try:
            return await self.publish(post, post.destination["externalId"], tokens)
        except PlatformError:
            return Posted(None)

    async def post_insights(
        self, post_id: str, kind: str, published_at: datetime, tokens: Tokens
    ) -> Metrics:
        return await self._insights(
            f"{post_id}/insights", tokens, "views,likes,replies,reposts,quotes,shares"
        )

    async def followers(self, account: str, tokens: Tokens) -> int | None:
        doc = await self._insights(f"{account}/threads_insights", tokens, "followers_count")
        return insights.count(doc.get("followers_count"))

    async def account_insights(
        self, account: str, start: datetime, end: datetime, tokens: Tokens
    ) -> Metrics:
        return await self._insights(
            f"{account}/threads_insights", tokens, "views,likes,replies,reposts,quotes",
            **insights.unix_range(start, end),
        )  # fmt: skip
