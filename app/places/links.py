"""Google Maps short links (maps.app.goo.gl, goo.gl/maps/...) expanded safely.

Only the `Location` header is read: redirects are never followed by the client, the body is
never read, and Google Maps HTML is never fetched. Every hop is re-checked against the Maps
allow-list (app/places/pure.py `check_maps_url`) and the public-address rules of
app/core/safe_http.py (https only, DNS answers all public, connect to the vetted IP, no env
proxies), with at most MAX_HOPS hops. A hop that lands on a full Maps link stops there: that
link is parsed, never fetched.
"""

from __future__ import annotations

from urllib.parse import urljoin

from app.core import safe_http
from app.core.safe_http import SafeHttpError
from app.places import pure
from app.places.pure import LinkError

MAX_HOPS = 5
REDIRECTS = (301, 302, 303, 307, 308)


class ResolveFailed(Exception):
    """422 resolve_failed: the short link could not be expanded."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


async def expand(url: str, *, user_agent: str, timeout_s: float = 8.0) -> str:
    """The full Maps link a (short) link stands for. Raises LinkError or ResolveFailed."""
    checked = pure.check_maps_url(url)
    hops = 0
    while checked.kind == "short":
        if hops >= MAX_HOPS:
            raise ResolveFailed(f"the short link redirected more than {MAX_HOPS} times")
        try:
            host = safe_http.check_url(checked.url, [checked.host])
            ip = (await safe_http.resolve_public(host))[0]
        except SafeHttpError as exc:
            if exc.code in ("dns_failed",):
                raise ResolveFailed("the short link's host could not be resolved") from None
            raise LinkError("url_not_allowed", exc.message) from None
        try:
            async with safe_http.client(timeout_s) as http:
                req = safe_http.pinned_request(http, "GET", checked.url, host, ip,
                                               user_agent=user_agent)  # fmt: skip
                resp = await http.send(req, stream=True)
                status, location = resp.status_code, resp.headers.get("location")
                await resp.aclose()  # the body is never read
        except Exception as exc:  # httpx errors, TLS failures, timeouts
            raise ResolveFailed(
                f"the short link could not be opened ({type(exc).__name__})"
            ) from None
        if status not in REDIRECTS or not location:
            raise ResolveFailed(f"the short link did not redirect (HTTP {status})")
        if len(location) > pure.MAX_URL_CHARS:
            raise LinkError("invalid_url", "the short link redirected to an overlong link")
        checked = pure.check_maps_url(urljoin(checked.url, location.strip()))
        hops += 1
    return checked.url


__all__ = ["MAX_HOPS", "ResolveFailed", "expand"]
