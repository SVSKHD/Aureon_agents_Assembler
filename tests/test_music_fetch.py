"""app/music/fetch.py: URL allowlist, DNS vetting, IP pinning, size caps and redirects."""

from __future__ import annotations

import asyncio
import gzip
import ipaddress
import shutil
import socket
import ssl
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from app.music import fetch
from app.music.contracts import FetchError

HOSTS = ["cdn.example.com", "*.media.example.org", "BÜCHER.example"]
PUBLIC_IP = "93.184.216.34"


@pytest.mark.parametrize(
    ("url", "result"),
    [
        ("https://cdn.example.com/a.mp3", "cdn.example.com"),
        ("https://CDN.Example.com./a.mp3?x=1#f", "cdn.example.com"),
        ("https://cdn.example.com:443/a.mp3", "cdn.example.com"),
        ("https://a.media.example.org/x.png", "a.media.example.org"),
        ("https://a.b.media.example.org/x.png", "a.b.media.example.org"),
        ("https://xn--bcher-kva.example/x", "xn--bcher-kva.example"),
        ("https://bücher.example/x", "xn--bcher-kva.example"),
        ("http://cdn.example.com/a.mp3", "scheme_refused"),
        ("ftp://cdn.example.com/a.mp3", "scheme_refused"),
        ("file:///etc/passwd", "scheme_refused"),
        ("//cdn.example.com/a.mp3", "scheme_refused"),
        ("https://user:pw@cdn.example.com/a.mp3", "credentials_refused"),
        ("https://user@cdn.example.com/a.mp3", "credentials_refused"),
        ("https://cdn.example.com:8443/a.mp3", "port_refused"),
        ("https://cdn.example.com:80/a.mp3", "port_refused"),
        ("https://cdn.example.com:99999/a.mp3", "invalid_url"),
        ("https://127.0.0.1/a.mp3", "ip_literal_refused"),
        ("https://[::1]/a.mp3", "ip_literal_refused"),
        ("https://169.254.169.254/latest/meta-data", "ip_literal_refused"),
        ("https://2130706433/", "ip_literal_refused"),
        ("https://0x7f.1/", "ip_literal_refused"),
        ("https://media.example.org/x.png", "host_not_allowed"),  # wildcard is subdomains only
        ("https://evilmedia.example.org/x.png", "host_not_allowed"),
        ("https://cdn.example.com.evil.net/a.mp3", "host_not_allowed"),
        ("https://evil.net/a.mp3", "host_not_allowed"),
        ("https://cdn.example.com\\@evil.net/", "invalid_url"),
        ("https://cdn.example.com/a b.mp3", "invalid_url"),
        ("https:///a.mp3", "invalid_url"),
        ("", "scheme_refused"),
    ],
)
def test_check_url(url: str, result: str) -> None:
    if "." in result:
        assert fetch.check_url(url, HOSTS) == result
    else:
        with pytest.raises(FetchError) as ei:
            fetch.check_url(url, HOSTS)
        assert ei.value.code == result, ei.value.message


def test_empty_allowlist_refuses_everything() -> None:
    with pytest.raises(FetchError, match="allowlist"):
        fetch.check_url("https://cdn.example.com/a", [])


@pytest.mark.parametrize(
    ("ip", "ok"),
    [
        ("93.184.216.34", True),
        ("2606:2800:220:1:248:1893:25c8:1946", True),
        ("127.0.0.1", False),
        ("10.1.2.3", False),
        ("172.16.0.1", False),
        ("192.168.1.1", False),
        ("169.254.169.254", False),
        ("100.64.0.1", False),
        ("0.0.0.0", False),
        ("224.0.0.1", False),
        ("240.0.0.1", False),
        ("::1", False),
        ("::", False),
        ("fe80::1", False),
        ("fc00::1", False),
        ("ff02::1", False),
        ("::ffff:127.0.0.1", False),
        ("::ffff:10.0.0.1", False),
        ("2002:0a00:0001::1", False),  # 6to4 wrapping 10.0.0.1
        ("64:ff9b::a9fe:a9fe", False),  # NAT64 wrapping 169.254.169.254
    ],
)
def test_address_refusal(ip: str, ok: bool) -> None:
    assert (fetch.address_refusal(ipaddress.ip_address(ip)) is None) is ok


def _fake_dns(monkeypatch: pytest.MonkeyPatch, *ips: str) -> list[str]:
    asked: list[str] = []

    async def getaddrinfo(self: Any, host: str, port: int, **kw: Any) -> list[tuple[Any, ...]]:
        asked.append(host)
        out: list[tuple[Any, ...]] = []
        for ip in ips:
            fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
            addr: tuple[Any, ...] = (ip, port, 0, 0) if fam == socket.AF_INET6 else (ip, port)
            out.append((fam, socket.SOCK_STREAM, 6, "", addr))
        return out

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", getaddrinfo)
    return asked


@pytest.mark.parametrize(
    "ips",
    [
        ("127.0.0.1",),
        ("10.0.0.5",),
        ("169.254.169.254",),
        ("::1",),
        (PUBLIC_IP, "192.168.0.10"),  # one bad answer refuses the host
    ],
)
async def test_download_refuses_private_dns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ips: tuple[str, ...]
) -> None:
    _fake_dns(monkeypatch, *ips)
    with respx.mock(assert_all_called=False) as mock:
        route = mock.route().respond(200, content=b"x")
        with pytest.raises(FetchError) as ei:
            await fetch.download(
                "https://cdn.example.com/a.mp3",
                tmp_path / "a.mp3",
                allowed_hosts=HOSTS,
                max_bytes=1000,
            )
        assert not route.called  # nothing was ever sent
    assert ei.value.code == "address_refused"
    assert not (tmp_path / "a.mp3").exists()


async def test_dns_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def boom(self: Any, *a: Any, **kw: Any) -> Any:
        raise socket.gaierror(-2, "Name or service not known")

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", boom)
    with pytest.raises(FetchError) as ei:
        await fetch.download(
            "https://cdn.example.com/a", tmp_path / "a", allowed_hosts=HOSTS, max_bytes=10
        )
    assert ei.value.code == "dns_failed" and ei.value.retryable


async def test_download_connects_to_the_vetted_ip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    asked = _fake_dns(monkeypatch, PUBLIC_IP)
    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(f"https://{PUBLIC_IP}/a.mp3?sig=1").respond(200, content=b"abc" * 100)
        n = await fetch.download(
            "https://cdn.example.com/a.mp3?sig=1",
            tmp_path / "a.mp3",
            allowed_hosts=HOSTS,
            max_bytes=1000,
        )
    assert n == 300 and (tmp_path / "a.mp3").read_bytes() == b"abc" * 100
    assert asked == ["cdn.example.com"]  # resolved exactly once
    req = route.calls.last.request
    assert req.headers["host"] == "cdn.example.com"
    assert req.headers["accept-encoding"] == "identity"
    assert req.extensions["sni_hostname"] == "cdn.example.com"
    assert not (tmp_path / "a.mp3.part").exists()


async def test_download_size_caps(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _fake_dns(monkeypatch, PUBLIC_IP)
    dest = tmp_path / "big.mp3"
    with respx.mock() as mock:
        mock.get(f"https://{PUBLIC_IP}/declared").respond(
            200, headers={"Content-Length": "5000"}, content=b"x" * 5000
        )

        async def chunks() -> Any:
            for _ in range(50):
                yield b"y" * 100

        mock.get(f"https://{PUBLIC_IP}/streamed").respond(200, stream=chunks())  # type: ignore[arg-type]
        for path in ("declared", "streamed"):
            with pytest.raises(FetchError) as ei:
                await fetch.download(
                    f"https://cdn.example.com/{path}",
                    dest,
                    allowed_hosts=HOSTS,
                    max_bytes=1000,
                )
            assert ei.value.code == "too_large", path
            assert not dest.exists() and not (tmp_path / "big.mp3.part").exists()


@pytest.mark.parametrize("status", [301, 302, 307, 308])
async def test_download_refuses_redirects(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: int
) -> None:
    _fake_dns(monkeypatch, PUBLIC_IP)
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"https://{PUBLIC_IP}/a").respond(
            status, headers={"Location": "http://169.254.169.254/latest/meta-data"}
        )
        inner = mock.get("http://169.254.169.254/latest/meta-data").respond(200)
        with pytest.raises(FetchError) as ei:
            await fetch.download(
                "https://cdn.example.com/a", tmp_path / "a", allowed_hosts=HOSTS, max_bytes=100
            )
        assert not inner.called
    assert ei.value.code == "redirect_refused"


async def test_download_http_errors(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _fake_dns(monkeypatch, PUBLIC_IP)
    with respx.mock() as mock:
        mock.get(f"https://{PUBLIC_IP}/404").respond(404)
        mock.get(f"https://{PUBLIC_IP}/503").respond(503)
        mock.get(f"https://{PUBLIC_IP}/gz").respond(
            200, headers={"Content-Encoding": "gzip"}, content=gzip.compress(b"zz")
        )
        mock.get(f"https://{PUBLIC_IP}/slow").mock(side_effect=httpx.ReadTimeout("slow"))
        cases = {"404": ("http_error", False), "503": ("http_error", True)}
        cases |= {"gz": ("encoding_refused", False), "slow": ("timeout", True)}
        for path, (code, retry) in cases.items():
            with pytest.raises(FetchError) as ei:
                await fetch.download(
                    f"https://cdn.example.com/{path}",
                    tmp_path / "f",
                    allowed_hosts=HOSTS,
                    max_bytes=100,
                )
            assert (ei.value.code, ei.value.retryable) == (code, retry), path


async def test_download_refuses_before_dns(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    asked = _fake_dns(monkeypatch, PUBLIC_IP)
    with pytest.raises(FetchError) as ei:
        await fetch.download(
            "https://evil.net/a", tmp_path / "a", allowed_hosts=HOSTS, max_bytes=10
        )
    assert ei.value.code == "host_not_allowed" and asked == []


async def test_upload_put(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _fake_dns(monkeypatch, PUBLIC_IP)
    src = tmp_path / "out.mp4"
    src.write_bytes(b"m" * 200_000)
    with respx.mock() as mock:
        ok = mock.put(f"https://{PUBLIC_IP}/up?X-Amz-Signature=abc").respond(200)
        mock.put(f"https://{PUBLIC_IP}/fail").respond(503)
        mock.put(f"https://{PUBLIC_IP}/deny").respond(403)
        mock.put(f"https://{PUBLIC_IP}/moved").respond(302, headers={"Location": "https://x/"})
        status = await fetch.upload_put(
            "https://a.media.example.org/up?X-Amz-Signature=abc",
            src,
            allowed_hosts=HOSTS,
            content_type="video/mp4",
        )
        assert status == 200
        req = ok.calls.last.request
        assert req.headers["host"] == "a.media.example.org"
        assert req.headers["content-type"] == "video/mp4"
        assert req.headers["content-length"] == "200000"
        assert req.read() == src.read_bytes()
        for path, retry in (("fail", True), ("deny", False), ("moved", False)):
            with pytest.raises(FetchError) as ei:
                await fetch.upload_put(
                    f"https://a.media.example.org/{path}",
                    src,
                    allowed_hosts=HOSTS,
                    content_type="video/mp4",
                )
            assert ei.value.code == "delivery_failed" and ei.value.retryable is retry, path
    with pytest.raises(FetchError) as ei:
        await fetch.upload_put(
            "http://a.media.example.org/up", src, allowed_hosts=HOSTS, content_type="video/mp4"
        )
    assert ei.value.code == "scheme_refused"


# --- real TLS: the connection goes to the pinned IP, SNI and cert checks use the hostname ---


@pytest.fixture
def tls_server(tmp_path: Path) -> Iterator[tuple[int, Path, dict[str, str]]]:
    if shutil.which("openssl") is None:
        pytest.skip("openssl CLI not installed")
    key, cert = tmp_path / "k.pem", tmp_path / "c.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key),
         "-out", str(cert), "-days", "1", "-subj", "/CN=music.test",
         "-addext", "subjectAltName=DNS:music.test"],
        check=True, capture_output=True, timeout=60,
    )  # fmt: skip
    seen: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen["host"] = self.headers["Host"]
            seen["sni"] = getattr(self.connection, "sni", "")
            self.send_response(200)
            self.send_header("Content-Length", "5")
            self.end_headers()
            self.wfile.write(b"hello")

        def log_message(self, *a: Any) -> None:
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert), str(key))
    ctx.sni_callback = lambda sock, name, _c: setattr(sock, "sni", name)  # type: ignore[assignment]
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield srv.server_address[1], cert, seen
    finally:
        srv.shutdown()
        srv.server_close()


async def test_pinned_ip_keeps_sni_and_certificate_hostname(
    tls_server: tuple[int, Path, dict[str, str]],
) -> None:
    port, cert, seen = tls_server
    trust = ssl.create_default_context(cafile=str(cert))
    async with fetch._client(5, verify=trust) as c:
        req = fetch.pinned_request(
            c, "GET", f"https://music.test:{port}/x", "music.test", "127.0.0.1"
        )
        r = await c.send(req)
        assert r.status_code == 200 and r.content == b"hello"
        assert seen == {"host": "music.test", "sni": "music.test"}
        # The certificate is checked against the hostname, not the IP we connect to.
        bad = fetch.pinned_request(
            c, "GET", f"https://other.test:{port}/x", "other.test", "127.0.0.1"
        )
        with pytest.raises(httpx.ConnectError):
            await c.send(bad)
