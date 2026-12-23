"""SSRF-safe outbound HTTPS, shared by Aureon Music (app/music/fetch.py) and Places
(app/places/links.py: Google Maps short links).

Rules:
- `check_url`: https only, no userinfo, port 443 (or none), no IP-literal hosts (including
  the numeric forms libc accepts, like 2130706433 or 0x7f.1), and the host (lower-cased,
  IDNA-normalised, trailing dot removed) must match the caller's allowlist exactly or through
  a "*.example.com" entry (subdomains only, never the apex).
- `resolve_public`: every DNS answer must be a public unicast address: private, loopback,
  link-local, reserved, multicast, unspecified, CGNAT (100.64/10), and IPv4 addresses embedded
  in IPv6 (mapped, 6to4, Teredo, NAT64) are refused. One bad answer refuses the whole host.
- `pinned_request`: the connection goes to the vetted IP itself (URL host replaced by the
  IP), while TLS SNI, certificate verification and the Host header use the hostname. DNS is
  therefore resolved exactly once and cannot be re-bound between the check and the connect.
- `client`: no redirects, no proxies from the environment, HTTP/1.1.

Errors are `SafeHttpError(code, message, retryable)`; callers translate them to their own
error types (Music keeps its FetchError codes unchanged).
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit

import httpx

CONNECT_TIMEOUT_S = 10.0
MAX_URL_CHARS = 4096
# Carrier-grade NAT: not "private" to the ipaddress module, but never a public server.
_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


class SafeHttpError(Exception):
    """A refused URL or address, or a failed transfer, with a stable machine code."""

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


# --- URL and address checks ----------------------------------------------------------------


def idna_host(host: str) -> str:
    host = host.strip().rstrip(".").lower()
    if not host:
        raise SafeHttpError("invalid_url", "URL has no host")
    try:
        ascii_host = host.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise SafeHttpError("invalid_url", "URL host is not a valid domain name") from exc
    return ascii_host.lower()


def _normalise_entry(entry: str) -> str | None:
    entry = entry.strip().lower()
    if not entry:
        return None
    wildcard = entry.startswith("*.")
    try:
        base = idna_host(entry[2:] if wildcard else entry)
    except SafeHttpError:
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


def looks_numeric(host: str) -> bool:
    # 2130706433, 0x7f.1, 127.1: libc may parse these as IPv4 even though ipaddress does not.
    return all(part.isdigit() or part.startswith("0x") for part in host.split(".") if part)


def check_url(url: str, allowed_hosts: Sequence[str]) -> str:
    """Refuse anything but https://<allowlisted host>[:443]/... Returns the ASCII host."""
    if not isinstance(url, str) or len(url) > MAX_URL_CHARS:
        raise SafeHttpError("invalid_url", "URL is missing or too long")
    if any(ord(c) < 0x21 or c in "\\\x7f" for c in url):
        raise SafeHttpError("invalid_url", "URL contains whitespace, control characters or '\\'")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise SafeHttpError("invalid_url", "URL could not be parsed") from exc
    if parts.scheme.lower() != "https":
        raise SafeHttpError("scheme_refused", "only https:// URLs are accepted")
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        raise SafeHttpError("credentials_refused", "URLs with credentials are refused")
    if port not in (None, 443):
        raise SafeHttpError("port_refused", "only the default HTTPS port (443) is accepted")
    if not parts.hostname:
        raise SafeHttpError("invalid_url", "URL has no host")
    if parts.netloc.startswith("[") or ":" in (parts.hostname or ""):
        raise SafeHttpError("ip_literal_refused", "IP-address hosts are refused; use a host name")
    host = idna_host(parts.hostname)
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise SafeHttpError("ip_literal_refused", "IP-address hosts are refused; use a host name")
    if looks_numeric(host):
        raise SafeHttpError("ip_literal_refused", "IP-address hosts are refused; use a host name")
    if not host_allowed(host, allowed_hosts):
        raise SafeHttpError("host_not_allowed", f"host {host} is not on the allowlist")
    return host


def address_refusal(addr: IPAddress) -> str | None:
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
        raise SafeHttpError("dns_failed", f"{host} could not be resolved", retryable=True) from exc
    ips: list[str] = []
    for info in infos:
        raw = str(info[4][0]).split("%", 1)[0]
        try:
            addr = ipaddress.ip_address(raw)
        except ValueError as exc:
            raise SafeHttpError(
                "address_refused", f"{host} resolved to an invalid address"
            ) from exc
        if (reason := address_refusal(addr)) is not None:
            raise SafeHttpError("address_refused", f"{host} resolves to a {reason} address")
        if str(addr) not in ips:
            ips.append(str(addr))
    if not ips:
        raise SafeHttpError("dns_failed", f"{host} has no addresses", retryable=True)
    return ips


# --- transport -----------------------------------------------------------------------------


def client(timeout_s: float, verify: Any = True) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=httpx.Timeout(timeout_s, connect=min(CONNECT_TIMEOUT_S, timeout_s)),
        follow_redirects=False,
        trust_env=False,  # never route through an env proxy: we connect to the vetted IP
        verify=verify,
        http2=False,
    )


def pinned_request(
    http: httpx.AsyncClient,
    method: str,
    url: str,
    host: str,
    ip: str,
    *,
    user_agent: str,
    headers: dict[str, str] | None = None,
    content: Any = None,
) -> httpx.Request:
    """A request to `ip` that presents `host` for SNI, certificate checks and Host."""
    target = httpx.URL(url).copy_with(host=ip)
    return http.build_request(
        method,
        target,
        headers={
            "Host": host,
            "User-Agent": user_agent,
            "Accept-Encoding": "identity",
            **(headers or {}),
        },
        content=content,
        extensions={"sni_hostname": host},
    )


__all__ = [
    "SafeHttpError",
    "address_refusal",
    "check_url",
    "client",
    "host_allowed",
    "idna_host",
    "pinned_request",
    "resolve_public",
]
