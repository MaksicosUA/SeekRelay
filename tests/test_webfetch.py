from __future__ import annotations

import asyncio
import gzip
import ipaddress
import ssl
import tracemalloc
import zlib
from collections.abc import Iterable

import httpcore
import pytest

from seekrelay._webfetch import MAX_REDIRECTS, FetchError, PageFetcher

PAGE = b"<html><head><title>T</title></head><body><p>Hello</p></body></html>"
HOSTS = {
    "a.example": ["93.184.215.14"],
    "b.example": ["93.184.215.15"],
    "c.example": ["93.184.215.16"],
    "rebind.example": ["10.0.0.7"],
    "meta.example": ["169.254.169.254"],
}


def http(status: int, headers: Iterable[tuple[str, str]] = (), body: bytes = b"") -> list[bytes]:
    lines = [f"HTTP/1.1 {status} Status"]
    names = set()
    for name, value in headers:
        lines.append(f"{name}: {value}")
        names.add(name.lower())
    if "content-length" not in names:
        lines.append(f"Content-Length: {len(body)}")
    lines.append("Connection: close")
    head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
    # Split the body so the reader sees several chunks.
    return [head] + [body[i : i + 1000] for i in range(0, len(body), 1000)]


def html(body: bytes = PAGE, *extra: tuple[str, str]) -> list[bytes]:
    return http(200, [("Content-Type", "text/html; charset=utf-8"), *extra], body)


def moved(location: str, status: int = 302) -> list[bytes]:
    return http(status, [("Location", location)])


class Stream(httpcore.AsyncMockStream):
    def __init__(self, chunks: list[bytes], sent: list[bytes], hang: bool = False) -> None:
        super().__init__(list(chunks))
        self.sent = sent
        self.hang = hang

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self.sent.append(buffer)

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if self.hang:
            await asyncio.sleep(3600)
        return await super().read(max_bytes, timeout)


class Web(httpcore.AsyncNetworkBackend):
    """Scripted servers by IP: one response per connection."""

    def __init__(self, sites: dict[str, list[bytes]], hang: Iterable[str] = ()) -> None:
        self.sites = sites
        self.hang = set(hang)
        self.connects: list[tuple[str, int]] = []
        self.sent: list[bytes] = []

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.connects.append((host, port))
        if host not in self.sites:
            raise httpcore.ConnectError("refused")
        return Stream(self.sites[host], self.sent, hang=host in self.hang)

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise AssertionError("never used")

    async def sleep(self, seconds):
        await asyncio.sleep(seconds)


async def resolver(host: str, port: int) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    if host not in HOSTS:
        raise OSError("Name or service not known")
    return [ipaddress.ip_address(a) for a in HOSTS[host]]


def fetcher(web: Web, **options) -> PageFetcher:
    return PageFetcher(resolver=resolver, network_backend=web, **options)


async def failure(web: Web, url: str, **options) -> FetchError:
    pages = fetcher(web, **options)
    try:
        with pytest.raises(FetchError) as info:
            await pages.fetch(url)
    finally:
        await pages.aclose()
    error = info.value
    # Only the code: no URL, host or address in the message.
    assert str(error) == error.reason
    return error


async def test_a_page_is_fetched() -> None:
    web = Web({"93.184.215.14": html()})
    pages = fetcher(web)
    page = await pages.fetch("https://a.example/path?q=1")
    await pages.aclose()
    assert page.body == PAGE
    assert page.final_url == "https://a.example/path?q=1"
    assert page.media_type == "text/html"
    assert page.charset == "utf-8"
    assert page.header("Content-Type") == "text/html; charset=utf-8"
    assert web.connects == [("93.184.215.14", 443)]


async def test_the_request_carries_no_cookies_or_credentials() -> None:
    web = Web(
        {
            "93.184.215.14": http(302, [("Location", "https://b.example/"), ("Set-Cookie", "s=1")]),
            "93.184.215.15": html(),
        }
    )
    pages = fetcher(web)
    await pages.fetch("https://a.example/")
    await pages.aclose()
    sent = b"".join(web.sent).lower()
    assert b"cookie" not in sent
    assert b"authorization" not in sent
    assert b"user-agent: seekrelay/" in sent
    assert b"accept-encoding: gzip, deflate" in sent


async def test_redirects_are_followed_and_every_hop_is_connected_to_its_own_address() -> None:
    web = Web(
        {
            "93.184.215.14": moved("https://b.example/two", 301),
            "93.184.215.15": moved("/three", 307),  # relative
            "93.184.215.16": html(),
        }
    )
    web.sites["93.184.215.15"] = moved("https://c.example/three", 307)
    pages = fetcher(web)
    page = await pages.fetch("https://a.example/one")
    await pages.aclose()
    assert page.url == "https://a.example/one"
    assert page.final_url == "https://c.example/three"
    assert web.connects == [
        ("93.184.215.14", 443),
        ("93.184.215.15", 443),
        ("93.184.215.16", 443),
    ]


async def test_a_relative_location_is_joined_to_the_current_url() -> None:
    # Every connection gets the same script, so the redirect repeats until the limit.
    web = Web({"93.184.215.14": moved("/next#frag")})
    assert (await failure(web, "https://a.example/start/")).reason == "too_many_redirects"
    requests = [b for b in web.sent if b.startswith(b"GET ")]
    assert requests[0].startswith(b"GET /start/ HTTP/1.1")
    assert requests[1].startswith(b"GET /next HTTP/1.1")  # joined, without the fragment


async def test_a_redirect_to_a_private_address_is_refused_before_connecting() -> None:
    web = Web({"93.184.215.14": moved("https://rebind.example/")})
    error = await failure(web, "https://a.example/")
    assert error.reason == "blocked_address"
    assert web.connects == [("93.184.215.14", 443)]


async def test_a_redirect_to_cloud_metadata_is_refused() -> None:
    web = Web({"93.184.215.14": moved("http://meta.example/latest/meta-data/")})
    assert (await failure(web, "https://a.example/")).reason == "blocked_address"


@pytest.mark.parametrize(
    "location",
    [
        "http://localhost/",
        "http://127.0.0.1/",
        "http://[::1]/",
        "http://2130706433/",
        "http://user:pass@b.example/",
        "file:///etc/passwd",
        "ftp://b.example/",
        "gopher://b.example/",
        "http://evil.example\\@b.example/",
    ],
)
async def test_a_redirect_to_a_forbidden_url_is_refused(location: str) -> None:
    web = Web({"93.184.215.14": moved(location)})
    assert (await failure(web, "https://a.example/")).reason == "blocked_url"
    assert web.connects == [("93.184.215.14", 443)]


async def test_a_redirect_to_another_port_is_refused() -> None:
    web = Web({"93.184.215.14": moved("http://b.example:6379/")})
    assert (await failure(web, "https://a.example/")).reason == "blocked_port"


async def test_the_first_url_is_checked_too() -> None:
    web = Web({})
    assert (await failure(web, "https://rebind.example/")).reason == "blocked_address"
    assert (await failure(web, "http://localhost/")).reason == "blocked_url"
    assert (await failure(web, "https://a.example:8443/")).reason == "blocked_port"
    assert web.connects == []


async def test_more_than_five_redirects_are_refused() -> None:
    hosts = ["93.184.215.14", "93.184.215.15", "93.184.215.16"]
    names = ["a.example", "b.example", "c.example"]
    # A loop a → b → c → a …: each connection gets a fresh copy of its script.
    web = Web({ip: moved(f"https://{names[(i + 1) % 3]}/") for i, ip in enumerate(hosts)})
    assert (await failure(web, "https://a.example/")).reason == "too_many_redirects"
    assert len(web.connects) == MAX_REDIRECTS + 1


async def test_a_redirect_without_location_is_refused() -> None:
    web = Web({"93.184.215.14": http(302)})
    error = await failure(web, "https://a.example/")
    assert (error.reason, error.status_code) == ("bad_redirect", 302)


async def test_an_http_error_is_reported_by_status() -> None:
    web = Web({"93.184.215.14": http(404, [("Content-Type", "text/html")], b"gone")})
    error = await failure(web, "https://a.example/")
    assert (error.reason, error.status_code) == ("http_404", 404)


@pytest.mark.parametrize("content_type", ["application/pdf", "image/png", "application/json", ""])
async def test_only_html_and_text_are_accepted(content_type: str) -> None:
    headers = [("Content-Type", content_type)] if content_type else []
    web = Web({"93.184.215.14": http(200, headers, b"%PDF-1.7")})
    assert (await failure(web, "https://a.example/")).reason == "not_html"


async def test_a_declared_size_over_the_limit_is_refused_before_reading() -> None:
    web = Web({"93.184.215.14": html(PAGE, ("Content-Length", str(10**9)))})
    assert (await failure(web, "https://a.example/", max_bytes=1000)).reason == "too_large"


async def test_a_body_over_the_limit_is_refused() -> None:
    body = b"<p>" + b"x" * 5000 + b"</p>"
    web = Web({"93.184.215.14": http(200, [("Content-Type", "text/html")], body)})
    assert (await failure(web, "https://a.example/", max_bytes=4000)).reason == "too_large"


async def test_the_limit_can_be_raised_per_fetcher() -> None:
    body = b"<p>" + b"x" * 5000 + b"</p>"
    web = Web({"93.184.215.14": http(200, [("Content-Type", "text/html")], body)})
    pages = fetcher(web, max_bytes=10_000)
    assert (await pages.fetch("https://a.example/")).body == body
    await pages.aclose()


async def test_gzip_and_deflate_are_unpacked() -> None:
    raw_deflate = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    raw = raw_deflate.compress(PAGE) + raw_deflate.flush()
    for coding, packed in (
        ("gzip", gzip.compress(PAGE)),
        ("x-gzip", gzip.compress(PAGE)),
        ("deflate", zlib.compress(PAGE)),
        ("deflate", raw),
    ):
        web = Web({"93.184.215.14": html(packed, ("Content-Encoding", coding))})
        pages = fetcher(web)
        assert (await pages.fetch("https://a.example/")).body == PAGE, coding
        await pages.aclose()


async def test_a_gzip_bomb_stops_at_the_limit_without_filling_memory() -> None:
    bomb = gzip.compress(b"\0" * (64 * 1024 * 1024), compresslevel=9)  # ~64 KB packed
    assert len(bomb) < 200_000
    web = Web({"93.184.215.14": html(bomb, ("Content-Encoding", "gzip"))})
    tracemalloc.start()
    try:
        error = await failure(web, "https://a.example/", max_bytes=1024 * 1024)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert error.reason == "too_large"
    assert peak < 16 * 1024 * 1024


@pytest.mark.parametrize("coding", ["br", "zstd", "compress", "gzip, gzip"])
async def test_codings_that_were_not_asked_for_are_refused(coding: str) -> None:
    web = Web({"93.184.215.14": html(PAGE, ("Content-Encoding", coding))})
    assert (await failure(web, "https://a.example/")).reason == "bad_encoding"


async def test_broken_or_cut_gzip_is_refused() -> None:
    packed = gzip.compress(PAGE)
    for body in (b"not gzip at all", packed[: len(packed) // 2]):
        web = Web({"93.184.215.14": html(body, ("Content-Encoding", "gzip"))})
        assert (await failure(web, "https://a.example/")).reason == "bad_encoding"


async def test_a_server_that_never_answers_runs_into_the_time_limit() -> None:
    web = Web({"93.184.215.14": html()}, hang=["93.184.215.14"])
    assert (await failure(web, "https://a.example/", timeout=0.2)).reason == "timeout"


async def test_a_refused_connection_is_a_network_error() -> None:
    web = Web({})
    assert (await failure(web, "https://a.example/")).reason == "network_error"


async def test_a_name_that_does_not_resolve_is_a_network_error() -> None:
    web = Web({})
    assert (await failure(web, "https://unknown.example/")).reason == "network_error"


async def test_a_certificate_failure_is_a_tls_error() -> None:
    class BadTLS(Web):
        async def connect_tcp(self, host, port, **kwargs):
            try:
                raise ssl.SSLCertVerificationError("certificate verify failed: a.example")
            except ssl.SSLError as exc:
                raise httpcore.ConnectError(str(exc)) from exc

    assert (await failure(BadTLS({}), "https://a.example/")).reason == "tls_error"


async def test_proxy_variables_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(name, "http://proxy.example:3128")
    web = Web({"93.184.215.14": html()})
    pages = fetcher(web)
    await pages.fetch("https://a.example/")
    await pages.aclose()
    assert web.connects == [("93.184.215.14", 443)]


def test_settings_are_checked() -> None:
    with pytest.raises(ValueError):
        PageFetcher(max_bytes=0)
    with pytest.raises(ValueError):
        PageFetcher(timeout=0)


async def test_a_429_carries_its_retry_after() -> None:
    web = Web({"93.184.215.14": http(429, [("Retry-After", "3")])})
    error = await failure(web, "https://a.example/")
    assert (error.reason, error.status_code, error.retry_after) == ("http_429", 429, 3.0)


@pytest.mark.parametrize(
    ("status", "headers"),
    [(429, []), (429, [("Retry-After", "soon")]), (503, [("Retry-After", "3")])],
)
async def test_retry_after_is_only_read_from_a_429(
    status: int, headers: list[tuple[str, str]]
) -> None:
    web = Web({"93.184.215.14": http(status, headers)})
    assert (await failure(web, "https://a.example/")).retry_after is None
