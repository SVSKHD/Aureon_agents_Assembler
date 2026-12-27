"""A fake of the Instagram, Threads and YouTube APIs with the state a real one keeps, so a
second publish call would be seen. No request leaves the test."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

IG, TH, YT = "graph.instagram.com", "graph.threads.com", "youtube.googleapis.com"
META_ERROR = {"message": "x", "code": 100, "fbtrace_id": "t"}
Reply = httpx.Response | Exception


def meta_error(code: int, status: int = 400, **kw: Any) -> httpx.Response:
    return httpx.Response(status, json={"error": {**META_ERROR, "code": code, **kw}})


class FakePlatforms:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.containers: dict[str, dict[str, Any]] = {}
        self.posts: list[dict[str, Any]] = []
        self.videos: dict[str, dict[str, Any]] = {}
        self.uploads: dict[str, bytearray] = {}
        self.quota = 0
        self.n = 0
        # (method, path pattern) -> replies used once each, before the normal answer.
        self.faults: list[tuple[str, str, Reply | Callable[[], Reply]]] = []
        # Instagram's two different ids for one account (H1).
        self.ig = {"id": "9001", "user_id": "178400001", "username": "motiondozze.official"}
        self.scope: str | None = None
        # Insights: metric name as the platform calls it -> value. A missing one is refused.
        self.numbers: dict[str, Any] = {}
        self.account_numbers: dict[str, Any] = {}
        self.followers: int | None = 100
        self.asked: list[dict[str, str]] = []
        self.transport = httpx.MockTransport(self.handle)

    def fault(self, method: str, path: str, *replies: Reply | Callable[[], Reply]) -> None:
        self.faults += [(method, path, r) for r in replies]

    def count(self, method: str, path: str) -> int:
        return sum(m == method and re.search(path, p) is not None for m, p in self.calls)

    def _id(self, prefix: str) -> str:
        self.n += 1
        return f"{prefix}{self.n}"

    async def handle(self, r: httpx.Request) -> httpx.Response:
        path = r.url.path
        self.calls.append((r.method, f"{r.url.host}{path}"))
        for i, (m, p, reply) in enumerate(self.faults):
            if m == r.method and re.search(p, f"{r.url.host}{path}"):
                self.faults.pop(i)
                out = reply() if callable(reply) and not isinstance(reply, Exception) else reply
                if isinstance(out, Exception):
                    raise out
                return out
        body = {k: v[0] for k, v in parse_qs(r.content.decode("latin-1")).items()}
        q = dict(r.url.params)
        if r.url.host in (IG, TH, "api.instagram.com"):
            return self.meta(r, path, q, body)
        return self.google(r, path, q, body)

    # --- Meta -------------------------------------------------------------------------------

    def meta(
        self, r: httpx.Request, path: str, q: dict[str, str], body: dict[str, str]
    ) -> httpx.Response:
        ig = r.url.host != TH
        if path == "/oauth/access_token":
            assert body["redirect_uri"].startswith("https://studio.test/api/v1/studio/oauth/")
            user = self.ig["id"] if ig else "555"
            doc: dict[str, Any] = {"access_token": "short", "user_id": int(user)}
            if ig:
                doc["permissions"] = "instagram_business_basic,instagram_business_content_publish"
            return httpx.Response(200, json=doc)
        if path in ("/access_token", "/refresh_access_token"):
            return httpx.Response(
                200, json={"access_token": self._id("long-"), "expires_in": 5184000}
            )
        path = re.sub(r"^/v[\d.]+/", "/", path)
        if path == "/me":
            if not ig:
                return httpx.Response(200, json={"id": "555", "username": "threads.user"})
            if q.get("fields") == "followers_count":
                return httpx.Response(200, json={"followers_count": self.followers, "id": "1"})
            return httpx.Response(200, json=self.ig)
        if path == "/555":
            return httpx.Response(200, json={"id": "555", "username": "threads.user"})
        account, _, edge = path.strip("/").partition("/")
        if edge in ("insights", "threads_insights"):
            return self.insights(account, q)
        assert r.method == "GET" or body["access_token"]
        if edge in ("media", "threads") and r.method == "POST":
            cid = self._id("c")
            self.containers[cid] = {**body, "status": "IN_PROGRESS", "polls": 0}
            return httpx.Response(200, json={"id": cid})
        if edge in ("media_publish", "threads_publish"):
            return self.publish(body["creation_id"])
        if edge in ("content_publishing_limit", "threads_publishing_limit"):
            row = {"quota_usage": self.quota, "config": {"quota_total": 50}}
            return httpx.Response(200, json={"data": [row]})
        if edge in ("media", "threads"):
            return httpx.Response(200, json={"data": self.posts})
        if account in self.containers:
            c = self.containers[account]
            c["polls"] += 1
            if c["status"] == "IN_PROGRESS" and c["polls"] > 1:
                c["status"] = "FINISHED"
            return httpx.Response(
                200, json={"id": account, "status_code" if ig else "status": c["status"]}
            )
        for p in self.posts:
            if p["id"] == account:
                return httpx.Response(200, json={"permalink": p["permalink"]})
        return meta_error(100)

    def insights(self, node: str, q: dict[str, str]) -> httpx.Response:
        self.asked.append({"node": node, **q})
        own = node in ("555", self.ig["user_id"])
        have = {**self.account_numbers, "followers_count": self.followers} if own else self.numbers
        names = q["metric"].split(",")
        if any(n not in have for n in names):
            return meta_error(100, message="metric not supported")
        # Both documented shapes: totals for accounts, a list of values for media.
        return httpx.Response(200, json={"data": [
            {"name": n, "total_value": {"value": have[n]}} if own
            else {"name": n, "period": "lifetime", "values": [{"value": have[n]}]}
            for n in names if have[n] is not None
        ]})  # fmt: skip

    def publish(self, cid: str) -> httpx.Response:
        c = self.containers[cid]
        if c["status"] == "PUBLISHED":
            return httpx.Response(200, json={"id": c["post"]})
        assert c["status"] == "FINISHED", c
        pid = self._id("p")
        text = c.get("caption") or c.get("text") or ""
        self.posts.append(
            {
                "id": pid, "caption": text, "text": text, "permalink": f"https://post.test/{pid}",
                "timestamp": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S+0000"),
            }
        )  # fmt: skip
        c.update(status="PUBLISHED", post=pid)
        return httpx.Response(200, json={"id": pid})

    def lose_answer(self, exc: Exception | None = None) -> None:
        """The next publish call works, but its answer never arrives."""

        def lost() -> Reply:
            cid = next(k for k, c in self.containers.items() if c["status"] == "FINISHED")
            self.publish(cid)
            return exc or httpx.ReadTimeout("lost")

        self.fault("POST", r"(media|threads)_publish$", lost)

    # --- Google -----------------------------------------------------------------------------

    def google(
        self, r: httpx.Request, path: str, q: dict[str, str], body: dict[str, str]
    ) -> httpx.Response:
        if path == "/token":
            from app.studio.platforms.youtube import YouTube

            doc = {"access_token": "g-access", "scope": self.scope or " ".join(YouTube.scopes)}
            if body["grant_type"] == "authorization_code":
                doc["refresh_token"] = "g-refresh"
            return httpx.Response(200, json=doc)
        if path == "/revoke":
            return httpx.Response(200, json={})
        assert r.headers["authorization"] == "Bearer g-access"
        if path == "/v2/reports":
            self.asked.append(q)
            names = q["metrics"].split(",")
            have = self.numbers if "filters" in q else self.account_numbers
            doc = {"columnHeaders": [{"name": n} for n in names]}
            if have:
                doc["rows"] = [[have.get(n) for n in names]]
            return httpx.Response(200, json=doc)
        if path.endswith("/channels"):
            item = {"id": "UC1", "snippet": {"title": "Channel", "customUrl": "@channel"}}
            return httpx.Response(200, json={"items": [item]})
        if path == "/upload/youtube/v3/videos" and r.method == "POST":
            uid = self._id("u")
            self.uploads[uid] = bytearray()
            self.videos[uid] = {"meta": json.loads(r.content), "size": 0}
            url = f"https://youtube.googleapis.com/upload/youtube/v3/session?upload_id={uid}"
            return httpx.Response(200, headers={"location": url})
        if path.endswith("/session"):
            return self.upload(r, q["upload_id"])
        if path.endswith("/thumbnails/set"):
            return httpx.Response(200, json={})
        if path.endswith("/videos") and r.method == "PUT":
            doc = json.loads(r.content)
            self.videos[doc["id"]]["meta"]["status"] = doc["status"]
            return httpx.Response(200, json={"id": doc["id"]})
        if path.endswith("/videos"):
            v = self.videos.get(q["id"])
            if v is None:
                return httpx.Response(200, json={"items": []})
            status = {
                "uploadStatus": v.get("state", "processed"),
                "privacyStatus": v["meta"]["status"]["privacyStatus"],
            }
            snippet = {"channelId": "UC1"}
            return httpx.Response(200, json={"items": [{"status": status, "snippet": snippet}]})
        raise AssertionError(path)

    def upload(self, r: httpx.Request, uid: str) -> httpx.Response:
        have = self.uploads[uid]
        total = int(r.headers["content-range"].rpartition("/")[2])
        if r.content:
            start = int(re.match(r"bytes (\d+)-", r.headers["content-range"])[1])  # type: ignore[index]
            assert start == len(have), "a part was sent twice or skipped"
            have += r.content
        if len(have) == total:
            return httpx.Response(201, json={"id": uid})
        headers = {"range": f"bytes=0-{len(have) - 1}"} if have else {}
        return httpx.Response(308, headers=headers)


def state_of(url: str) -> str:
    return parse_qs(urlsplit(url).query)["state"][0]
