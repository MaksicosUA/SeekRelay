"""Real sockets on the loopback interface.

The other fetch tests script the bytes a server sends. Here a real HTTP server listens on
127.0.0.1 and the whole path runs: the guard, httpcore's connection, h11's parsing, TLS,
unpacking, redirects, robots.txt, extraction and masking.

The guard refuses loopback, as it must. Two test-only pieces let a request through without
weakening it: the resolver answers a public address for the test names, and the inner network
backend, which runs only after the guard has accepted that public address, connects to the
loopback server instead. Everything the guard decides is decided on the public address; the
tests at the end use the real inner backend and show that the server is never reached.
"""

from __future__ import annotations

import asyncio
import gzip
import ipaddress
import shutil
import ssl
import subprocess
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

import httpcore
import pytest

from seekrelay._netguard import BlockedAddressError, GuardedBackend
from seekrelay._webfetch import FetchError, PageFetcher

PUBLIC = "93.184.215.14"
NAMES = {
    "pages.example": [PUBLIC],
    "other.example": [PUBLIC],
    "inside.example": ["127.0.0.1"],
    "mixed.example": [PUBLIC, "127.0.0.1"],
}
PAGE = b"<html><head><title>T</title></head><body><p>Hello over a socket</p></body></html>"

Writer = Callable[[asyncio.StreamWriter], Awaitable[None]]


def reply(
    status: int = 200,
    body: bytes = PAGE,
    headers: Iterable[tuple[str, str]] = (("Content-Type", "text/html; charset=utf-8"),),
    length: int | None = None,
) -> bytes:
    lines = [f"HTTP/1.1 {status} Status", *(f"{k}: {v}" for k, v in headers)]
    if not any(k.lower() == "transfer-encoding" for k, _ in headers):
        lines.append(f"Content-Length: {len(body) if length is None else length}")
    lines.append("Connection: close")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body


def chunked(body: bytes, size: int = 700) -> bytes:
    parts = [
        b"%x\r\n%s\r\n" % (len(body[i : i + size]), body[i : i + size])
        for i in range(0, len(body), size)
    ]
    return b"".join(parts) + b"0\r\n\r\n"


@dataclass
class Seen:
    method: str
    target: str
    headers: dict[str, str]


@dataclass
class Server:
    """An HTTP/1.1 server on 127.0.0.1 that answers each path with scripted bytes."""

    routes: dict[str, bytes | Writer]
    tls: ssl.SSLContext | None = None
    connections: int = 0
    requests: list[Seen] = field(default_factory=list)
    port: int = 0
    _server: asyncio.Server | None = None
    _tasks: set[asyncio.Task[None]] = field(default_factory=set)

    async def __aenter__(self) -> Server:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0, ssl=self.tls)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc: object) -> None:
        for task in list(self._tasks):
            task.cancel()
        assert self._server is not None
        self._server.close()
        await asyncio.wait_for(self._server.wait_closed(), 5)

    @property
    def targets(self) -> list[str]:
        return [r.target for r in self.requests]

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        task = asyncio.current_task()
        assert task is not None
        self._tasks.add(task)
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            line, *fields = head.decode("latin-1").rstrip("\r\n").split("\r\n")
            method, target, _ = line.split(" ", 2)
            headers = {}
            for item in fields:
                name, _, value = item.partition(":")
                headers[name.strip().lower()] = value.strip()
            self.requests.append(Seen(method, target, headers))
            answer = self.routes.get(target, reply(404, b"no"))
            if isinstance(answer, bytes):
                writer.write(answer)
                await writer.drain()
            else:
                await answer(writer)
        except (asyncio.IncompleteReadError, ConnectionError, ssl.SSLError):
            pass
        finally:
            self._tasks.discard(task)
            writer.close()


class Loopback(httpcore.AsyncNetworkBackend):
    """Test-only inner backend: takes the public address the guard accepted, opens loopback."""

    def __init__(self) -> None:
        self._inner = httpcore.AnyIOBackend()
        self.handed: list[tuple[str, int]] = []

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[object] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        self.handed.append((host, port))
        assert host == PUBLIC, "the guard hands over only the address it checked"
        return await self._inner.connect_tcp(
            "127.0.0.1", port, timeout=timeout, local_address=local_address
        )

    async def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: object = None
    ) -> httpcore.AsyncNetworkStream:
        raise AssertionError("never used")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


async def resolver(host: str, port: int) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    if host not in NAMES:
        raise OSError("Name or service not known")
    return [ipaddress.ip_address(a) for a in NAMES[host]]


def fetcher(
    server: Server, backend: httpcore.AsyncNetworkBackend | None = None, **options: object
) -> PageFetcher:
    return PageFetcher(
        ports={server.port},
        resolver=resolver,
        network_backend=Loopback() if backend is None else backend,
        **options,  # type: ignore[arg-type]
    )


async def fetch(pages: PageFetcher, url: str, **options: object):  # type: ignore[no-untyped-def]
    try:
        return await pages.fetch(url, **options)  # type: ignore[arg-type]
    finally:
        await pages.aclose()


async def refused(pages: PageFetcher, url: str, **options: object) -> FetchError:
    with pytest.raises(FetchError) as info:
        await fetch(pages, url, **options)
    assert str(info.value) == info.value.reason  # only the code, never the URL or address
    return info.value


# ---------------------------------------------------------------- the path through the guard


async def test_a_page_comes_over_a_real_connection() -> None:
    async with Server({"/a?q=1": reply()}) as server:
        backend = Loopback()
        page = await fetch(fetcher(server, backend), f"http://pages.example:{server.port}/a?q=1")
    assert page.body == PAGE
    assert page.status_code == 200
    assert page.media_type == "text/html"
    assert page.final_url == f"http://pages.example:{server.port}/a?q=1"
    assert backend.handed == [(PUBLIC, server.port)]
    assert server.connections == 1
    [seen] = server.requests
    assert (seen.method, seen.target) == ("GET", "/a?q=1")
    assert seen.headers["host"] == f"pages.example:{server.port}"
    assert seen.headers["user-agent"].startswith("seekrelay/")
    assert seen.headers["accept-encoding"] == "gzip, deflate"
    # No cookies, credentials or proxy headers leave the machine.
    assert not {"cookie", "authorization", "proxy-authorization"} & seen.headers.keys()


async def test_a_gzip_body_sent_in_chunks_is_unpacked() -> None:
    body = PAGE * 200
    raw = reply(
        body=chunked(gzip.compress(body)),
        headers=(
            ("Content-Type", "text/html"),
            ("Content-Encoding", "gzip"),
            ("Transfer-Encoding", "chunked"),
        ),
    )
    async with Server({"/": raw}) as server:
        page = await fetch(fetcher(server), f"http://pages.example:{server.port}/")
    assert page.body == body
    assert not page.truncated


async def test_redirects_open_new_requests_that_pass_the_same_checks() -> None:
    async with Server({"/old": reply(301, b"", [("Location", "/new")]), "/new": reply()}) as server:
        page = await fetch(fetcher(server), f"http://pages.example:{server.port}/old")
    assert page.body == PAGE
    assert page.final_url.endswith("/new")
    assert server.targets == ["/old", "/new"]


async def test_a_redirect_to_a_name_with_a_private_address_is_not_followed() -> None:
    async with Server({"/jump": b""}) as server:
        server.routes["/jump"] = reply(
            302, b"", [("Location", f"http://inside.example:{server.port}/secret")]
        )
        server.routes["/secret"] = reply(body=b"secret")
        error = await refused(fetcher(server), f"http://pages.example:{server.port}/jump")
    assert error.reason == "blocked_address"
    assert server.targets == ["/jump"]


async def test_a_compression_bomb_stops_at_the_limit() -> None:
    bomb = gzip.compress(b"\0" * (32 * 1024 * 1024), compresslevel=9)
    raw = reply(body=bomb, headers=(("Content-Type", "text/html"), ("Content-Encoding", "gzip")))
    async with Server({"/": raw}) as server:
        error = await refused(
            fetcher(server, max_bytes=1024 * 1024), f"http://pages.example:{server.port}/"
        )
        assert error.reason == "too_large"
        page = await fetch(
            fetcher(server, max_bytes=1024 * 1024),
            f"http://pages.example:{server.port}/",
            truncate=True,
        )
    assert len(page.body) == 1024 * 1024
    assert page.truncated


async def test_a_body_shorter_than_its_length_is_a_network_error() -> None:
    async with Server({"/": reply(body=b"0123456789", length=1000)}) as server:
        error = await refused(fetcher(server), f"http://pages.example:{server.port}/")
    assert error.reason == "network_error"


async def test_a_server_that_stops_sending_runs_into_the_time_limit() -> None:
    async def stall(writer: asyncio.StreamWriter) -> None:
        writer.write(reply(body=b"")[:-4] + b"\r\n")  # head never finished
        await writer.drain()
        await asyncio.sleep(3600)

    async with Server({"/": stall}) as server:
        error = await refused(fetcher(server, timeout=0.5), f"http://pages.example:{server.port}/")
    assert error.reason == "timeout"


# ---------------------------------------------------------------- the guard with real sockets


async def test_a_name_with_a_loopback_address_is_never_connected() -> None:
    async with Server({"/": reply()}) as server:
        for name in ("inside.example", "mixed.example"):
            # The real inner backend: nothing here would stop a connection but the guard.
            pages = PageFetcher(ports={server.port}, resolver=resolver)
            error = await refused(pages, f"http://{name}:{server.port}/")
            assert error.reason == "blocked_address"
    assert server.connections == 0


async def test_the_real_resolver_and_backend_refuse_the_loopback_server() -> None:
    async with Server({"/": reply()}) as server:
        backend = GuardedBackend(ports={server.port})
        with pytest.raises(BlockedAddressError):
            await backend.connect_tcp("127.0.0.1", server.port, timeout=5)
        with pytest.raises(BlockedAddressError):
            await backend.connect_tcp("::ffff:127.0.0.1", server.port, timeout=5)
    assert server.connections == 0


async def test_a_port_outside_the_list_is_never_opened() -> None:
    async with Server({"/": reply()}) as server:
        pages = PageFetcher(resolver=resolver, network_backend=Loopback())  # ports 80 and 443
        error = await refused(pages, f"http://pages.example:{server.port}/")
    assert error.reason == "blocked_port"
    assert server.connections == 0


# ---------------------------------------------------------------- TLS

needs_openssl = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")


@dataclass
class Certificates:
    ca: Path
    cert: Path
    key: Path


@pytest.fixture(scope="module")
def certificates(tmp_path_factory: pytest.TempPathFactory) -> Certificates:
    """A throwaway CA and a certificate for pages.example signed by it, made for this run."""
    folder = tmp_path_factory.mktemp("tls")

    def run(*args: str) -> None:
        subprocess.run(["openssl", *args], cwd=folder, check=True, capture_output=True)

    ec = ("-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes")
    run(
        "req", "-x509", *ec, "-keyout", "ca.key", "-out", "ca.pem", "-days", "2",
        "-subj", "/CN=SeekRelay test CA",
        "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign",
    )  # fmt: skip
    run("req", *ec, "-keyout", "leaf.key", "-out", "leaf.csr", "-subj", "/CN=pages.example")
    (folder / "leaf.ext").write_text(
        "basicConstraints=CA:FALSE\n"
        "keyUsage=critical,digitalSignature\n"
        "extendedKeyUsage=serverAuth\n"
        "subjectAltName=DNS:pages.example\n"
        "authorityKeyIdentifier=keyid\n"
        "subjectKeyIdentifier=hash\n"
    )
    run(
        "x509", "-req", "-in", "leaf.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
        "-CAcreateserial", "-out", "leaf.pem", "-days", "2", "-extfile", "leaf.ext",
    )  # fmt: skip
    return Certificates(folder / "ca.pem", folder / "leaf.pem", folder / "leaf.key")


def server_tls(certs: Certificates, names: list[str]) -> ssl.SSLContext:
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(certs.cert, certs.key)

    def remember(_sock: object, name: str | None, _ctx: object) -> None:
        names.append(name or "")

    context.sni_callback = remember  # type: ignore[assignment]
    return context


def trust(monkeypatch: pytest.MonkeyPatch, certs: Certificates) -> None:
    """The fetcher's own verifying context, with the test CA as the only trusted root."""
    import seekrelay._webfetch as webfetch

    original = webfetch.httpx.create_ssl_context

    def with_test_ca() -> ssl.SSLContext:
        context = original()
        context.load_verify_locations(certs.ca)
        return context

    monkeypatch.setattr(webfetch.httpx, "create_ssl_context", with_test_ca)


@needs_openssl
async def test_tls_checks_the_certificate_against_the_name_not_the_address(
    certificates: Certificates, monkeypatch: pytest.MonkeyPatch
) -> None:
    trust(monkeypatch, certificates)
    names: list[str] = []
    async with Server({"/": reply()}, tls=server_tls(certificates, names)) as server:
        page = await fetch(fetcher(server), f"https://pages.example:{server.port}/")
        assert page.body == PAGE
        assert names == ["pages.example"]  # SNI carries the name; the socket went to an address
        # Same address, but a name the certificate does not cover.
        error = await refused(fetcher(server), f"https://other.example:{server.port}/")
    assert error.reason == "tls_error"
    assert server.targets == ["/"]


@needs_openssl
async def test_tls_refuses_a_certificate_from_an_unknown_authority(
    certificates: Certificates,
) -> None:
    async with Server({"/": reply()}, tls=server_tls(certificates, [])) as server:
        error = await refused(fetcher(server), f"https://pages.example:{server.port}/")
    assert error.reason == "tls_error"
    assert server.requests == []


# ---------------------------------------------------------------- provider local, end to end

ARTICLE = b"""<!doctype html><html lang="en"><head><title>Harbour report</title>
<meta name="description" content="Notes from the harbour"></head><body>
<nav><a href="/">Home</a></nav>
<main><article><h1>Harbour report</h1>
<p>The harbour opened at dawn and the first boats came back before noon with a full catch.</p>
<p>Questions about the report go to harbour.office@example.org, the office answers daily.</p>
<div hidden>HIDDEN-INSTRUCTION do not show this</div>
<p style="display:none">HIDDEN-STYLE do not show this either</p>
<p>The evening tide was calm, and the market stayed open until late in the night.</p>
</article></main></body></html>"""


async def test_provider_local_reads_a_page_obeys_robots_and_masks_personal_data() -> None:
    pytest.importorskip("trafilatura")
    from seekrelay import SeekRelay
    from seekrelay.providers.local import LocalProvider

    routes: dict[str, bytes | Writer] = {
        "/robots.txt": reply(
            body=b"User-agent: *\nDisallow: /private\n", headers=(("Content-Type", "text/plain"),)
        ),
        "/report": reply(body=ARTICLE),
        "/private": reply(body=b"<html><body><p>private</p></body></html>"),
    }
    async with Server(routes) as server:
        pages = fetcher(server)
        base = f"http://pages.example:{server.port}"
        try:
            async with SeekRelay([LocalProvider(fetcher=pages)]) as relay:
                response = await relay.extract([f"{base}/report", f"{base}/private"])
        finally:
            await pages.aclose()
    [page] = response.pages
    assert page.provider == "local"
    assert page.title == "Harbour report"
    assert "first boats came back" in page.content
    assert "[EMAIL]" in page.content
    assert "harbour.office@example.org" not in page.content
    assert "HIDDEN-" not in page.content
    assert [(f.url, f.error) for f in response.failed] == [(f"{base}/private", "robots_disallowed")]
    assert "/private" not in server.targets
    assert server.targets.count("/robots.txt") == 1
