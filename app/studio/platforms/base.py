"""What the publisher needs from a platform, and one way to read a platform's HTTP errors.

`prepare` is repeatable and makes nothing visible; `publish` is the one call that does;
`reconcile` finds out what happened when its answer was lost. Every failure is one of:

- Temporary   nothing happened, try again later (network, 429, 5xx, a documented transient code)
- Rejected    the platform refused this post for good; nothing was posted
- AuthExpired the account must be connected again
- Uncertain   the publish call may have worked; only `reconcile` may follow, never a resend
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

import httpx

from app.core.logging import scrub
from app.studio.credentials import Tokens
from app.studio.settings import StudioSettings

Metrics = dict[str, int | float]
TIMEOUT = httpx.Timeout(60.0, connect=15.0)
# Meta's documented "try again" codes: unknown, service, and the rate limits.
META_TRANSIENT = frozenset({1, 2, 4, 17, 32, 341, 613})
META_LIMITS = frozenset({4, 17, 32, 341, 613})
META_AUTH = frozenset({102, 190})


class PlatformError(Exception):
    def __init__(self, code: str, message: str = "", retry_after: int | None = None) -> None:
        super().__init__(message or code)
        self.code = code[:64]
        self.message = (message or code)[:400]
        self.retry_after = retry_after


class Temporary(PlatformError):
    pass


class Rejected(PlatformError):
    pass


class AuthExpired(PlatformError):
    pass


class Uncertain(PlatformError):
    pass


@dataclass(frozen=True, slots=True)
class Ready:
    """Everything is prepared; only the publish call is left."""


@dataclass(frozen=True, slots=True)
class Wait:
    code: str
    delay_s: int


@dataclass(frozen=True, slots=True)
class Posted:
    post_id: str | None
    permalink: str | None = None


@dataclass(frozen=True, slots=True)
class NotPosted:
    code: str
    message: str
    # True when preparing and publishing again cannot make a second post.
    repeatable: bool = False


@dataclass(slots=True)
class Post:
    """One destination of an approval, and what the platform returned for it so far."""

    destination: dict[str, Any]
    video: dict[str, Any] | None
    cover: dict[str, Any] | None
    remote: dict[str, Any]
    publishing_at: datetime | None
    # Store `remote` now. Raises when the publication was cancelled or the lease was lost.
    save: Callable[[], Awaitable[None]]
    # A short-lived public URL for an approved asset (Meta downloads media itself).
    media_url: Callable[[str], Awaitable[str]]
    # A part of an approved file (YouTube is sent the bytes).
    read: Callable[[str, int, int], Awaitable[bytes]]
    events: list[dict[str, Any]] = field(default_factory=list)

    @property
    def kind(self) -> str:
        return str(self.destination["postType"])

    @property
    def main_video(self) -> dict[str, Any] | None:
        media = self.destination["media"]
        return media[0] if media else self.video


@dataclass(frozen=True, slots=True)
class Identity:
    external_id: str
    username: str
    tokens: Tokens
    scopes: list[str]
    expires_in: int | None


@dataclass(frozen=True, slots=True)
class Checked:
    """What a working login answered. The platform's own posting limit is None when it has none
    that can be read."""

    username: str
    quota_used: int | None = None
    quota_total: int | None = None


class Platform(Protocol):
    name: str
    scopes: tuple[str, ...]

    def authorize_url(self, state: str) -> str: ...
    async def connect(self, code: str) -> Identity: ...
    async def refresh(self, tokens: Tokens) -> tuple[Tokens, int | None]: ...

    # Reads only: the login works, belongs to this account and may ask for its posting limit.
    async def check(self, account: str, tokens: Tokens) -> Checked: ...
    async def prepare(self, post: Post, account: str, tokens: Tokens) -> Ready | Wait | Posted: ...
    async def publish(self, post: Post, account: str, tokens: Tokens) -> Posted: ...
    async def reconcile(
        self, post: Post, account: str, tokens: Tokens
    ) -> Posted | NotPosted | None: ...
    async def lookup(self, post_id: str, account: str, tokens: Tokens) -> Posted | None: ...

    # app/studio/platforms/insights.py describes the names. `tokens` are ready to use.
    async def post_insights(
        self, post_id: str, kind: str, published_at: datetime, tokens: Tokens
    ) -> Metrics: ...
    async def followers(self, account: str, tokens: Tokens) -> int | None: ...
    async def account_insights(
        self, account: str, start: datetime, end: datetime, tokens: Tokens
    ) -> Metrics: ...


def callback_url(studio: StudioSettings, platform: str) -> str:
    return f"{studio.STUDIO_PUBLIC_BASE_URL}/api/v1/studio/oauth/{platform}/callback"


def _retry_after(r: httpx.Response) -> int | None:
    v = r.headers.get("retry-after", "")
    return min(int(v), 3600) if v.isdigit() else None


def failure(r: httpx.Response) -> PlatformError:
    """The error of a response that is not a success."""
    try:
        err = r.json().get("error")
    except (ValueError, AttributeError):
        err = None
    code, message, auth, transient = f"http_{r.status_code}", "", r.status_code == 401, False
    if isinstance(err, dict):
        n = err.get("code")
        message = str(err.get("error_user_msg") or err.get("message") or "")
        if "is_transient" in err or "error_subcode" in err or "fbtrace_id" in err:  # Meta
            code = f"meta_{n}" + (f"_{s}" if (s := err.get("error_subcode")) else "")
            auth = n in META_AUTH
            transient = bool(err.get("is_transient")) or n in META_TRANSIENT
        else:  # Google
            reasons = [e.get("reason") for e in err.get("errors", []) if isinstance(e, dict)]
            if reasons and reasons[0]:
                code = f"youtube_{reasons[0]}"
            transient = code in ("youtube_rateLimitExceeded", "youtube_userRateLimitExceeded")
    elif isinstance(err, str):  # OAuth token endpoints
        code, auth = f"oauth_{err}", err == "invalid_grant"
    message = str(scrub(message))
    if auth:
        return AuthExpired(code, message)
    if transient or r.status_code == 429 or r.status_code >= 500:
        return Temporary(code, message, _retry_after(r))
    return Rejected(code, message)


class Http:
    """One client per platform call sequence. No redirects, no proxy from the environment."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.transport = transport

    async def request(self, method: str, url: str, **kw: Any) -> httpx.Response:
        """A response of any status; a network problem is Temporary."""
        async with httpx.AsyncClient(
            transport=self.transport, timeout=TIMEOUT, follow_redirects=False, trust_env=False
        ) as http:
            try:
                return await http.request(method, url, **kw)
            except httpx.TransportError as exc:
                raise Temporary("network", type(exc).__name__) from None

    async def json(self, method: str, url: str, **kw: Any) -> dict[str, Any]:
        return _object(await self.request(method, url, **kw))

    async def publish(self, method: str, url: str, **kw: Any) -> dict[str, Any]:
        """The call that makes a post visible. It is Temporary only when the request certainly
        never left; a lost answer or a server error is Uncertain."""
        async with httpx.AsyncClient(
            transport=self.transport, timeout=TIMEOUT, follow_redirects=False, trust_env=False
        ) as http:
            try:
                r = await http.request(method, url, **kw)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
                raise Temporary("network", type(exc).__name__) from None
            except httpx.TransportError as exc:
                raise Uncertain("no_answer", type(exc).__name__) from None
        if r.status_code >= 500:
            raise Uncertain(f"http_{r.status_code}", "The platform did not confirm the post.")
        try:
            return _object(r)
        except Temporary as exc:
            # A rate limit refused the call. Anything else "transient" may have been carried out.
            if r.status_code == 429 or exc.code.split("_")[1:2] in [[str(n)] for n in META_LIMITS]:
                raise
            raise Uncertain(exc.code, exc.message) from None


def _object(r: httpx.Response) -> dict[str, Any]:
    if not r.is_success:
        raise failure(r)
    try:
        doc = r.json()
    except ValueError:
        raise Temporary("invalid_answer", "The platform's answer is not JSON.") from None
    if not isinstance(doc, dict):
        raise Temporary("invalid_answer", "The platform's answer is not an object.")
    return doc
