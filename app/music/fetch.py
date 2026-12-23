"""SSRF-safe HTTPS transfers for Aureon Music (docs/46-music.md): importing a track by URL,
fetching render inputs, and PUTting a finished render to a client's pre-signed URL.

Safety rules (implemented in app/core/safe_http.py, shared with Places):
- `check_url`: https only, no userinfo, port 443 (or none), no IP-literal hosts, and the host
  (lower-cased, IDNA-normalised, trailing dot removed) must match the caller's allowlist
  exactly or through a "*.example.com" entry (subdomains only, never the apex).
- Every DNS answer must be a public unicast address: private, loopback, link-local, reserved,
  multicast, unspecified, CGNAT (100.64/10), and IPv4 addresses embedded in IPv6 (mapped,
  6to4, Teredo, NAT64) are checked too. One bad answer refuses the whole host.
- The connection goes to the vetted IP itself (URL host replaced by the IP), while TLS SNI,
  certificate verification and the Host header use the hostname. DNS is therefore resolved
  exactly once and cannot be re-bound between the check and the connect.
- No redirects, no proxies from the environment, `Accept-Encoding: identity` (no
  decompression bombs), byte caps enforced on Content-Length and while streaming, a total
  deadline, and downloads written to `<dest>.part` then renamed.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import os
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import IO, Any

import httpx

from app.core import safe_http
from app.core.safe_http import SafeHttpError
from app.music.contracts import FetchError

CHUNK = 64 * 1024
CONNECT_TIMEOUT_S = safe_http.CONNECT_TIMEOUT_S
USER_AGENT = "AureonMusic/1.0"
_IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


def _fetch_error(exc: SafeHttpError) -> FetchError:
    return FetchError(exc.code, exc.message, retryable=exc.retryable)


# --- URL and address checks (app/core/safe_http.py, Music's error type) --------------------


def host_allowed(host: str, allowed_hosts: Sequence[str]) -> bool:
    return safe_http.host_allowed(host, allowed_hosts)


def check_url(url: str, allowed_hosts: Sequence[str]) -> str:
    """Refuse anything but https://<allowlisted host>[:443]/... Returns the ASCII host."""
    try:
        return safe_http.check_url(url, allowed_hosts)
    except SafeHttpError as exc:
        raise _fetch_error(exc) from exc


def address_refusal(addr: _IPAddress) -> str | None:
    """Why `addr` is not a public unicast address, or None when it is."""
    return safe_http.address_refusal(addr)


async def resolve_public(host: str) -> list[str]:
    """Resolve once; every answer must be public. Returns the vetted IPs (resolver order)."""
    try:
        return await safe_http.resolve_public(host)
    except SafeHttpError as exc:
        raise _fetch_error(exc) from exc


# --- transport -----------------------------------------------------------------------------


def _client(timeout_s: float, verify: Any = True) -> httpx.AsyncClient:
    return safe_http.client(timeout_s, verify)


def pinned_request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    host: str,
    ip: str,
    *,
    headers: dict[str, str] | None = None,
    content: Any = None,
) -> httpx.Request:
    """A request to `ip` that presents `host` for SNI, certificate checks and Host."""
    return safe_http.pinned_request(
        client, method, url, host, ip, user_agent=USER_AGENT, headers=headers, content=content
    )


async def _prepare(url: str, allowed_hosts: Sequence[str]) -> tuple[str, str]:
    host = check_url(url, allowed_hosts)
    ips = await resolve_public(host)
    return host, ips[0]


def _open_part(path: Path) -> IO[bytes]:
    return path.open("wb")


# --- download / upload ---------------------------------------------------------------------


async def download(
    url: str,
    dest: Path,
    *,
    allowed_hosts: Sequence[str],
    max_bytes: int,
    timeout_s: float = 60.0,
) -> int:
    """GET `url` into `dest` (via `<dest>.part`). Returns bytes written. FetchError on refusal,
    redirects (redirect_refused), size (too_large), HTTP errors and timeouts."""
    part = dest.with_name(dest.name + ".part")
    try:
        async with asyncio.timeout(timeout_s):
            host, ip = await _prepare(url, allowed_hosts)
            async with _client(timeout_s) as client:
                written = await _download(client, url, host, ip, part, max_bytes)
        await asyncio.to_thread(os.replace, part, dest)
        return written
    except TimeoutError as exc:
        raise FetchError("timeout", "download timed out", retryable=True) from exc
    except httpx.TimeoutException as exc:
        raise FetchError("timeout", "download timed out", retryable=True) from exc
    except httpx.HTTPError as exc:
        raise FetchError(
            "transfer_failed", f"download failed: {type(exc).__name__}", retryable=True
        ) from exc
    finally:
        with contextlib.suppress(FileNotFoundError):
            await asyncio.to_thread(part.unlink)


async def _download(
    client: httpx.AsyncClient, url: str, host: str, ip: str, part: Path, max_bytes: int
) -> int:
    request = pinned_request(client, "GET", url, host, ip)
    response = await client.send(request, stream=True)
    try:
        if 300 <= response.status_code < 400:
            raise FetchError("redirect_refused", "the server answered with a redirect")
        if response.status_code != 200:
            retry = response.status_code >= 500 or response.status_code == 429
            raise FetchError(
                "http_error", f"the server answered {response.status_code}", retryable=retry
            )
        encoding = response.headers.get("content-encoding", "identity").strip().lower()
        if encoding not in ("", "identity"):
            raise FetchError("encoding_refused", "compressed transfer encodings are refused")
        length = response.headers.get("content-length")
        if length is not None and length.strip().isdigit() and int(length) > max_bytes:
            raise FetchError("too_large", f"file is larger than {max_bytes} bytes")
        written = 0
        f = await asyncio.to_thread(_open_part, part)
        try:
            async for chunk in response.aiter_raw(CHUNK):
                written += len(chunk)
                if written > max_bytes:
                    raise FetchError("too_large", f"file is larger than {max_bytes} bytes")
                await asyncio.to_thread(f.write, chunk)
        finally:
            await asyncio.to_thread(f.close)
        return written
    finally:
        await response.aclose()


async def _file_chunks(path: Path) -> AsyncIterator[bytes]:
    f = await asyncio.to_thread(path.open, "rb")
    try:
        while chunk := await asyncio.to_thread(f.read, CHUNK):
            yield chunk
    finally:
        await asyncio.to_thread(f.close)


async def upload_put(
    url: str,
    src: Path,
    *,
    allowed_hosts: Sequence[str],
    content_type: str,
    timeout_s: float = 120.0,
) -> int:
    """PUT `src` to a pre-signed `url`. Returns the HTTP status (2xx). Any other answer is
    FetchError("delivery_failed"), retryable for 5xx/429 and transport failures."""
    try:
        size = (await asyncio.to_thread(src.stat)).st_size
    except OSError as exc:
        raise FetchError("delivery_failed", "render output is missing") from exc
    try:
        async with asyncio.timeout(timeout_s):
            host, ip = await _prepare(url, allowed_hosts)
            async with _client(timeout_s) as client:
                request = pinned_request(
                    client,
                    "PUT",
                    url,
                    host,
                    ip,
                    headers={"Content-Type": content_type, "Content-Length": str(size)},
                    content=_file_chunks(src),
                )
                response = await client.send(request)
                await response.aclose()
    except TimeoutError as exc:
        raise FetchError("delivery_failed", "upload timed out", retryable=True) from exc
    except httpx.HTTPError as exc:
        raise FetchError(
            "delivery_failed", f"upload failed: {type(exc).__name__}", retryable=True
        ) from exc
    status = response.status_code
    if not 200 <= status < 300:
        retry = status >= 500 or status == 429
        raise FetchError("delivery_failed", f"upload answered {status}", retryable=retry)
    return status
