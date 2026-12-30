"""YouTube: a resumable upload as a private video, then one visibility change.

Uploading as private first means that nothing is visible until everything is ready, and that the
step which makes the video visible (videos.update) can be repeated without a second post. The
upload session is asked how much it has before each part, so a restarted worker continues it.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from app.studio.credentials import Tokens
from app.studio.platforms import insights
from app.studio.platforms.base import (
    AuthExpired,
    Checked,
    Http,
    Identity,
    Metrics,
    NotPosted,
    Post,
    Posted,
    Ready,
    Rejected,
    Temporary,
    Wait,
    callback_url,
    failure,
)
from app.studio.settings import StudioSettings

API = "https://youtube.googleapis.com/youtube/v3"
UPLOAD = "https://youtube.googleapis.com/upload/youtube/v3"
ANALYTICS = "https://youtubeanalytics.googleapis.com/v2/reports"
# YouTube Analytics counts in days of this time zone.
PACIFIC = ZoneInfo("America/Los_Angeles")
TOKEN = "https://oauth2.googleapis.com/token"  # noqa: S105 - an address
G = "https://www.googleapis.com/auth/"
# A multiple of 256 KiB, as the protocol requires.
CHUNK = 8 * 1024 * 1024
POLL_S = 60


class YouTube:
    name = "youtube"
    scopes: tuple[str, ...] = (
        f"{G}youtube.upload",
        f"{G}youtube.readonly",
        f"{G}youtube.force-ssl",
        f"{G}yt-analytics.readonly",
    )

    def __init__(self, studio: StudioSettings, http: Http) -> None:
        self.studio, self.http = studio, http

    # --- connecting ---------------------------------------------------------------------

    def authorize_url(self, state: str) -> str:
        query = {
            "client_id": self.studio.app_credentials(self.name)[0],
            "redirect_uri": callback_url(self.studio, self.name),
            "response_type": "code",
            "scope": " ".join(self.scopes),
            "state": state,
            # Both are needed to get a refresh token when the person connected before.
            "access_type": "offline",
            "prompt": "consent",
        }
        return f"https://accounts.google.com/o/oauth2/v2/auth?{urlencode(query)}"

    async def connect(self, code: str) -> Identity:
        cid, secret = self.studio.app_credentials(self.name)
        doc = await self.http.json(
            "POST", TOKEN,
            data={"client_id": cid, "client_secret": secret, "code": code,
                  "grant_type": "authorization_code",
                  "redirect_uri": callback_url(self.studio, self.name)},
        )  # fmt: skip
        scopes = str(doc.get("scope", "")).split()
        if missing := [s for s in self.scopes[:3] if s not in scopes]:
            raise Rejected(
                "missing_permission",
                f"Allow every requested permission; missing: {missing[0].removeprefix(G)}.",
            )
        if not doc.get("refresh_token"):
            raise Rejected("no_refresh_token", "Google sent no lasting login; connect again.")
        tokens = Tokens(str(doc["access_token"]), str(doc["refresh_token"]))
        channels = await self.http.json(
            "GET", f"{API}/channels", params={"part": "snippet", "mine": "true"},
            headers=_auth(tokens),
        )  # fmt: skip
        items = channels.get("items") or []
        if len(items) != 1:
            raise Rejected("no_channel", "This Google account has no single YouTube channel.")
        name = items[0]["snippet"].get("customUrl") or items[0]["snippet"].get("title") or ""
        # The refresh token has no fixed end, so the account shows no expiry.
        return Identity(str(items[0]["id"]), str(name)[:128], tokens, scopes, None)

    async def refresh(self, tokens: Tokens) -> tuple[Tokens, int | None]:
        cid, secret = self.studio.app_credentials(self.name)
        doc = await self.http.json(
            "POST", TOKEN,
            data={"client_id": cid, "client_secret": secret,
                  "refresh_token": tokens.refresh_token or "", "grant_type": "refresh_token"},
        )  # fmt: skip
        return Tokens(str(doc["access_token"]), tokens.refresh_token), None

    async def check(self, account: str, tokens: Tokens) -> Checked:
        tokens, _ = await self.refresh(tokens)
        doc = await self.http.json(
            "GET", f"{API}/channels", params={"part": "snippet", "mine": "true"},
            headers=_auth(tokens),
        )  # fmt: skip
        own = next((i for i in doc.get("items") or [] if str(i.get("id")) == account), None)
        if own is None:
            raise Rejected("identity_mismatch", "The login belongs to a different channel.")
        name = own["snippet"].get("customUrl") or own["snippet"].get("title") or ""
        return Checked(str(name))  # Google does not report how much of the quota is used

    # --- uploading ----------------------------------------------------------------------

    @staticmethod
    def _metadata(post: Post) -> dict[str, Any]:
        d, o = post.destination, post.destination["options"]
        snippet: dict[str, Any] = {
            "title": d["title"],
            "description": d["caption"],
            "categoryId": o.get("category_id", "22"),
        }
        if tags := [t.strip() for t in str(o.get("tags", "")).split(",") if t.strip()]:
            snippet["tags"] = tags
        return {"snippet": snippet, "status": _status(post, "private")}

    async def _start(self, post: Post, tokens: Tokens, video: dict[str, Any]) -> None:
        notify = post.destination["options"].get("notify_subscribers", True)
        r = await self.http.request(
            "POST", f"{UPLOAD}/videos",
            params={"uploadType": "resumable", "part": "snippet,status",
                    "notifySubscribers": "true" if notify else "false"},
            json=self._metadata(post),
            headers={**_auth(tokens), "X-Upload-Content-Length": str(video["bytes"]),
                     "X-Upload-Content-Type": video["mediaType"]},
        )  # fmt: skip
        if not r.is_success:
            raise failure(r)
        url = r.headers.get("location", "")
        # The file and the token go to this address, so it must be Google's.
        if not re.match(r"^https://([a-z0-9-]+\.)*googleapis\.com/", url):
            raise Temporary("invalid_answer", "No upload address was returned.")
        post.remote["upload"] = url
        await post.save()

    async def _upload(self, post: Post, tokens: Tokens, video: dict[str, Any]) -> bool:
        """Send what is missing. False when the session expired and a new one is needed."""
        url, size = post.remote["upload"], int(video["bytes"])
        r = await self.http.request(
            "PUT", url, headers={**_auth(tokens), "Content-Range": f"bytes */{size}"}, content=b""
        )
        while True:
            if r.status_code in (200, 201):
                try:
                    post.remote["video_id"] = str(r.json()["id"])
                except (ValueError, KeyError, TypeError):
                    raise Temporary("invalid_answer", "The upload returned no video id.") from None
                post.remote.pop("upload")
                await post.save()
                return True
            if r.status_code == 404:
                post.remote.pop("upload")
                await post.save()
                return False
            if r.status_code != 308:
                raise failure(r)
            got = re.fullmatch(r"bytes=0-(\d+)", r.headers.get("range", ""))
            offset = int(got[1]) + 1 if got else 0
            if offset >= size:
                raise Temporary("upload_finishing", "The upload is being finished.")
            post.remote["sent"] = offset
            await post.save()
            part = await post.read(video["assetId"], offset, min(CHUNK, size - offset))
            r = await self.http.request(
                "PUT", url, content=part,
                headers={**_auth(tokens), "Content-Type": video["mediaType"],
                         "Content-Range": f"bytes {offset}-{offset + len(part) - 1}/{size}"},
            )  # fmt: skip

    async def _video(self, video_id: str, tokens: Tokens) -> dict[str, Any] | None:
        doc = await self.http.json(
            "GET", f"{API}/videos", params={"part": "status,processingDetails", "id": video_id},
            headers=_auth(tokens),
        )  # fmt: skip
        items = doc.get("items") or []
        return items[0] if items else None

    async def prepare(self, post: Post, account: str, tokens: Tokens) -> Ready | Wait | Posted:
        video = post.video
        assert video is not None  # platforms/rules.py
        tokens, _ = await self.refresh(tokens)
        if not post.remote.get("video_id"):
            if not post.remote.get("upload"):
                await self._start(post, tokens, video)
            if not await self._upload(post, tokens, video):
                return Wait("upload_expired", 5)
        v = await self._video(post.remote["video_id"], tokens)
        if v is None:
            raise Temporary("video_not_listed", "The uploaded video is not listed yet.")
        status = v.get("status", {})
        if status.get("uploadStatus") in ("failed", "rejected", "deleted"):
            reason = status.get("failureReason") or status.get("rejectionReason") or ""
            raise Rejected(
                f"video_{status['uploadStatus']}", f"YouTube did not accept the video: {reason}"
            )
        if status.get("uploadStatus") != "processed":
            return Wait("processing", POLL_S)
        if post.cover and "thumbnail" not in post.remote:
            await self._thumbnail(post, tokens)
        return Ready()

    async def _thumbnail(self, post: Post, tokens: Tokens) -> None:
        """A refused thumbnail (an unverified channel may not set one) does not stop the post."""
        c = post.cover
        assert c is not None
        r = await self.http.request(
            "POST", f"{UPLOAD}/thumbnails/set", params={"videoId": post.remote["video_id"]},
            content=await post.read(c["assetId"], 0, int(c["bytes"])),
            headers={**_auth(tokens), "Content-Type": c["mediaType"]},
        )  # fmt: skip
        if not r.is_success:
            exc = failure(r)
            if not isinstance(exc, Rejected):
                raise exc
            post.events.append({"event": "thumbnail_refused", "code": exc.code})
        post.remote["thumbnail"] = "set" if r.is_success else "refused"
        await post.save()

    # --- publishing ---------------------------------------------------------------------

    async def publish(self, post: Post, account: str, tokens: Tokens) -> Posted:
        video_id = post.remote["video_id"]
        if _privacy(post) != "private":
            tokens, _ = await self.refresh(tokens)
            await self.http.publish(
                "PUT", f"{API}/videos", params={"part": "status"}, headers=_auth(tokens),
                json={"id": video_id, "status": _status(post, _privacy(post))},
            )  # fmt: skip
        return self._posted(post)

    @staticmethod
    def _posted(post: Post) -> Posted:
        v = post.remote["video_id"]
        path = f"shorts/{v}" if post.kind == "short" else f"watch?v={v}"
        return Posted(v, f"https://www.youtube.com/{path}")

    async def reconcile(
        self, post: Post, account: str, tokens: Tokens
    ) -> Posted | NotPosted | None:
        tokens, _ = await self.refresh(tokens)
        v = await self._video(post.remote["video_id"], tokens)
        if v is None:
            return None
        if v.get("status", {}).get("privacyStatus") == _privacy(post):
            return self._posted(post)
        return NotPosted("still_private", "The video is still private.", repeatable=True)

    async def lookup(self, post_id: str, account: str, tokens: Tokens) -> Posted | None:
        tokens, _ = await self.refresh(tokens)
        doc = await self.http.json(
            "GET", f"{API}/videos", params={"part": "snippet", "id": post_id},
            headers=_auth(tokens),
        )  # fmt: skip
        items = doc.get("items") or []
        if not items or items[0]["snippet"].get("channelId") != account:
            return None
        return Posted(post_id, f"https://www.youtube.com/watch?v={post_id}")

    # --- insights -----------------------------------------------------------------------

    async def _report(self, tokens: Tokens, start: datetime, end: datetime, **kw: str) -> Metrics:
        doc = await self.http.json(
            "GET", ANALYTICS, headers=_auth(tokens),
            params={"ids": "channel==MINE", "metrics": ",".join(insights.YOUTUBE), **kw,
                    "startDate": start.astimezone(PACIFIC).date().isoformat(),
                    "endDate": end.astimezone(PACIFIC).date().isoformat()},
        )  # fmt: skip
        return insights.read_youtube(doc)

    async def post_insights(
        self, post_id: str, kind: str, published_at: datetime, tokens: Tokens
    ) -> Metrics:
        """Everything since the video was published."""
        now = datetime.now(UTC)
        return await self._report(tokens, min(published_at, now), now, filters=f"video=={post_id}")

    async def followers(self, account: str, tokens: Tokens) -> int | None:
        """YouTube rounds the public count; the weekly report uses gained and lost instead."""
        return None

    async def account_insights(
        self, account: str, start: datetime, end: datetime, tokens: Tokens
    ) -> Metrics:
        # The Pacific days that begin inside the week: seven, like the IST week.
        return await self._report(tokens, start + timedelta(days=1), end)


def _auth(tokens: Tokens) -> dict[str, str]:
    if not tokens.access_token:
        raise AuthExpired("no_token", "Connect the channel again.")
    return {"Authorization": f"Bearer {tokens.access_token}"}


def _privacy(post: Post) -> str:
    return str(post.destination["options"].get("privacy", "public"))


def _status(post: Post, privacy: str) -> dict[str, Any]:
    """Complete on purpose: videos.update resets what is left out of the part."""
    o = post.destination["options"]
    return {
        "privacyStatus": privacy,
        "selfDeclaredMadeForKids": o["made_for_kids"],
        "containsSyntheticMedia": o.get("synthetic_media", False),
        "embeddable": True,
        "publicStatsViewable": True,
        "license": "youtube",
    }
