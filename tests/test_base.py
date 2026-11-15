from __future__ import annotations

import asyncio
import gzip
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from seekrelay import ProviderTimeoutError, SearchQuery, SearXNGProvider, SeekRelay
from seekrelay.errors import ResponseFormatError
from seekrelay.providers import base

from .conftest import FakeProvider, Recorder

BODY = json.dumps({"results": [{"url": "https://a.example/", "title": "t", "content": "c"}]})
QUERY = SearchQuery("q")


def provider(response: httpx.Response, **kwargs: Any) -> SearXNGProvider:
    return SearXNGProvider("https://s.example", client=Recorder(response).client(), **kwargs)


def gzipped(data: bytes) -> httpx.Response:
    return httpx.Response(
        200, headers={"Content-Encoding": "gzip"}, stream=httpx.ByteStream(gzip.compress(data))
    )


class _Drip(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        while True:
            yield b" "
            await asyncio.sleep(0.001)


async def test_gzip_body_is_unpacked_once() -> None:
    response = await provider(gzipped(BODY.encode())).search(QUERY)
    assert [result.url for result in response.results] == ["https://a.example/"]


async def test_limit_counts_unpacked_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(base, "MAX_RESPONSE_BYTES", 2000)
    assert len(gzip.compress(b" " * 1_000_000)) < 2000
    with pytest.raises(ResponseFormatError, match="larger than 2000 bytes"):
        await provider(gzipped(b" " * 1_000_000)).search(QUERY)


async def test_oversized_body_moves_on_to_the_next_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(base, "MAX_RESPONSE_BYTES", 10)
    oversized = provider(httpx.Response(200, content=BODY))
    relay = SeekRelay([oversized, FakeProvider("backup", ["https://b.example/"])], cache_ttl=None)
    response = await relay.search("q")
    assert response.provider == "backup"
    assert response.attempts[0].error == "ResponseFormatError"


async def test_body_sent_slowly_cannot_outlive_the_timeout() -> None:
    with pytest.raises(ProviderTimeoutError, match=r"timed out after 0\.05s"):
        await provider(httpx.Response(200, stream=_Drip()), timeout=0.05).search(QUERY)


@pytest.mark.parametrize(("cap", "peak"), [(2, 2), (None, 6)])
async def test_requests_over_max_concurrency_wait_for_a_slot(cap: int | None, peak: int) -> None:
    in_flight = highest = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, highest
        in_flight += 1
        highest = max(highest, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return httpx.Response(200, content=BODY)

    searx = SearXNGProvider(
        "https://s.example", client=Recorder(handler).client(), max_concurrency=cap
    )
    await asyncio.gather(*(searx.search(SearchQuery(f"q{i}")) for i in range(6)))
    assert highest == peak


def test_max_concurrency_must_be_positive() -> None:
    with pytest.raises(ValueError, match="max_concurrency"):
        SearXNGProvider("https://s.example", max_concurrency=0)


# --------------------------------------------------------------------------- 0.4.0: https


@pytest.mark.parametrize(
    "url",
    [
        "https://api.example.com",
        "https://api.example.com/v1/",
        "http://localhost:8080",
        "http://127.0.0.1:9000/",
        "http://127.1.2.3",
        "http://[::1]:8080",
        "http://proxy.localhost",
    ],
)
def test_require_https_accepts(url: str) -> None:
    from seekrelay.providers.base import require_https

    assert require_https(url, "X") == url.rstrip("/")


@pytest.mark.parametrize(
    "url",
    [
        "http://api.example.com",
        "http://10.0.0.5:8080",
        "http://localhost.evil.example",
        "HTTP://api.example.com",
    ],
)
def test_require_https_refuses_plain_http_to_another_host(url: str) -> None:
    from seekrelay import ConfigurationError
    from seekrelay.providers.base import require_https

    with pytest.raises(ConfigurationError, match="must use https"):
        require_https(url, "X")


@pytest.mark.parametrize("url", ["api.example.com", "ftp://x.example", "", "https://"])
def test_require_https_refuses_non_urls_without_echoing_them(url: str) -> None:
    from seekrelay import ConfigurationError
    from seekrelay.providers.base import require_https

    with pytest.raises(ConfigurationError, match="not an absolute") as info:
        require_https(url, "X")
    assert not url or url not in str(info.value)


@pytest.mark.parametrize("provider", ["tavily", "brave"])
def test_keyed_providers_refuse_plain_http(provider: str) -> None:
    from seekrelay import BraveProvider, ConfigurationError, TavilyProvider

    cls = TavilyProvider if provider == "tavily" else BraveProvider
    with pytest.raises(ConfigurationError, match="https"):
        cls("key", base_url="http://api.example.com")
    cls("key", base_url="http://127.0.0.1:9999")


def test_searxng_warns_about_a_password_over_plain_http(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    from seekrelay import SearXNGProvider

    with caplog.at_level(logging.WARNING, logger="seekrelay"):
        SearXNGProvider("http://127.0.0.1:8888", headers={"Authorization": "Basic x"})
        SearXNGProvider("https://search.example.com", headers={"Authorization": "Basic x"})
        SearXNGProvider("http://search.example.com")
    assert "plain http" not in caplog.text
    with caplog.at_level(logging.WARNING, logger="seekrelay"):
        SearXNGProvider("http://search.example.com", headers={"authorization": "Basic x"})
    assert "plain http" in caplog.text
    assert "Basic x" not in caplog.text


def test_retry_delay_does_not_overflow_on_many_attempts() -> None:
    from seekrelay import RetryPolicy

    policy = RetryPolicy(max_attempts=5000, base_delay=0.5, max_delay=8, jitter=0)
    assert policy.delay(2000) == 8
    assert policy.delay(5000) == 8


@pytest.mark.parametrize(
    "url",
    ["http://127.evil.example/", "http://127.0.0.1.nip.io/", "http://localhost@evil.example/"],
)
def test_names_that_look_local_are_not(url: str) -> None:
    from seekrelay import ConfigurationError
    from seekrelay.providers.base import is_loopback_url, require_https

    assert not is_loopback_url(url)
    with pytest.raises(ConfigurationError):
        require_https(url, "X")
