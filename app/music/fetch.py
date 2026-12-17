"""SSRF-safe HTTPS transfers for Aureon Music (docs/46-music.md): importing a track by URL,
fetching render inputs, and PUTting a finished render to a client's pre-signed URL.

Safety rules:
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
import socket
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import IO, Any
from urllib.parse import urlsplit

import httpx

from app.music.contracts import FetchError

CHUNK = 64 * 1024
CONNECT_TIMEOUT_S = 10.0
USER_AGENT = "AureonMusic/1.0"
# Carrier-grade NAT: not "private" to the ipaddress module, but never a public server.
_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


# --- URL and address checks ----------------------------------------------------------------


def _idna(host: str) -> str:
    host = host.strip().rstrip(".").lower()
    if not host:
        raise FetchError("invalid_url", "URL has no host")
    try:
        ascii_host = host.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise FetchError("invalid_url", "URL host is not a valid domain name") from exc
    return ascii_host.lower()


def _normalise_entry(entry: str) -> str | None:
    entry = entry.strip().lower()
    if not entry:
        return None
    wildcard = entry.startswith("*.")
    try:
        base = _idna(entry[2:] if wildcard else entry)
    except FetchError:
        return None
    return f"*.{base}" if wildcard else base


def host_allowed(host: str, allowed_hosts: Sequence[str]) -> bool:
    for raw in allowed_hosts:
        entry = _normalise_entry(raw)
        if entry is None:
            continue
        if entry.startswith("*."):
            if host.endswith(entry[1:]) and len(host) > len(entry) - 1:
                return True
        elif host == entry:
            return True
    return False


def _looks_numeric(host: str) -> bool:
    # 2130706433, 0x7f.1, 127.1: libc may parse these as IPv4 even though ipaddress does not.
    return all(part.isdigit() or part.startswith("0x") for part in host.split(".") if part)


def check_url(url: str, allowed_hosts: Sequence[str]) -> str:
    """Refuse anything but https://<allowlisted host>[:443]/... Returns the ASCII host."""
    if not isinstance(url, str) or len(url) > 4096:
        raise FetchError("invalid_url", "URL is missing or too long")
    if any(ord(c) < 0x21 or c in "\\\x7f" for c in url):
        raise FetchError("invalid_url", "URL contains whitespace, control characters or '\\'")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise FetchError("invalid_url", "URL could not be parsed") from exc
    if parts.scheme.lower() != "https":
        raise FetchError("scheme_refused", "only https:// URLs are accepted")
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        raise FetchError("credentials_refused", "URLs with credentials are refused")
    if port not in (None, 443):
        raise FetchError("port_refused", "only the default HTTPS port (443) is accepted")
    if not parts.hostname:
        raise FetchError("invalid_url", "URL has no host")
    if parts.netloc.startswith("[") or ":" in (parts.hostname or ""):
        raise FetchError("ip_literal_refused", "IP-address hosts are refused; use a host name")
    host = _idna(parts.hostname)
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise FetchError("ip_literal_refused", "IP-address hosts are refused; use a host name")
    if _looks_numeric(host):
        raise FetchError("ip_literal_refused", "IP-address hosts are refused; use a host name")
    if not host_allowed(host, allowed_hosts):
        raise FetchError("host_not_allowed", f"host {host} is not on the allowlist")
    return host


def address_refusal(addr: _IPAddress) -> str | None:
    """Why `addr` is not a public unicast address, or None when it is."""
    if isinstance(addr, ipaddress.IPv6Address):
        embedded = addr.ipv4_mapped or addr.sixtofour
        if addr.teredo:
            embedded = addr.teredo[1]
        if embedded is None and addr in _NAT64:
            embedded = ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
        if embedded is not None:
            reason = address_refusal(embedded)
            if reason:
                return f"{reason} (embedded in IPv6)"
    checks = (
        ("unspecified", addr.is_unspecified),
        ("loopback", addr.is_loopback),
        ("private", addr.is_private),
        ("link-local", addr.is_link_local),
        ("multicast", addr.is_multicast),
        ("reserved", addr.is_reserved),
        ("shared address space", isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT),
        ("site-local", isinstance(addr, ipaddress.IPv6Address) and addr.is_site_local),
        ("not global", not addr.is_global),
    )
    return next((name for name, bad in checks if bad), None)


async def resolve_public(host: str) -> list[str]:
    """Resolve once; every answer must be public. Returns the vetted IPs (resolver order)."""
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP),
            CONNECT_TIMEOUT_S,
        )
    except (OSError, TimeoutError) as exc:
        raise FetchError("dns_failed", f"{host} could not be resolved", retryable=True) from exc
    ips: list[str] = []
    for info in infos:
        raw = str(info[4][0]).split("%", 1)[0]
        try:
            addr = ipaddress.ip_address(raw)
        except ValueError as exc:
            raise FetchError("address_refused", f"{host} resolved to an invalid address") from exc
        if (reason := address_refusal(addr)) is not None:
            raise FetchError("address_refused", f"{host} resolves to a {reason} address")
        if str(addr) not in ips:
            ips.append(str(addr))
    if not ips:
        raise FetchError("dns_failed", f"{host} has no addresses", retryable=True)
    return ips


# --- transport -----------------------------------------------------------------------------


def _client(timeout_s: float, verify: Any = True) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=httpx.Timeout(timeout_s, connect=min(CONNECT_TIMEOUT_S, timeout_s)),
        follow_redirects=False,
        trust_env=False,  # never route through an env proxy: we connect to the vetted IP
        verify=verify,
        http2=False,
    )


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
    target = httpx.URL(url).copy_with(host=ip)
    return client.build_request(
        method,
        target,
        headers={
            "Host": host,
            "User-Agent": USER_AGENT,
            "Accept-Encoding": "identity",
            **(headers or {}),
        },
        content=content,
        extensions={"sni_hostname": host},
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
