from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest

from seekrelay import (
    AuthenticationError,
    ConfigurationError,
    ExaProvider,
    InvalidRequestError,
    ProviderUnavailableError,
    QuotaExceededError,
    RateLimitError,
    ResponseFormatError,
    SearchQuery,
)

from .conftest import Recorder

SEARCH_OK = {
    "requestId": "req-1",
    "results": [
        {
            "title": "Asyncio timeouts",
            "url": "https://docs.python.org/3/library/asyncio-task.html",
            "publishedDate": "2026-10-01T00:00:00.000Z",
            "author": None,
            "id": "x1",
            "highlights": ["  asyncio.timeout()  is a context\nmanager ", "", "Use it."],
        },
        {"title": "No highlights", "url": "https://blog.example.com/p", "summary": "A summary."},
        {"title": "Bare", "url": "https://bare.example.org/"},
        {"title": "not http", "url": "ftp://x.example.com/"},
        "not a dict",
    ],
    "costDollars": {"total": 0.007},
}


def provider(recorder: Recorder, **kwargs: object) -> ExaProvider:
    return ExaProvider("exa-key", client=recorder.client(), **kwargs)  # type: ignore[arg-type]


async def test_search_maps_the_request_and_the_answer() -> None:
    rec = Recorder(httpx.Response(200, json=SEARCH_OK))
    response = await provider(rec).search(SearchQuery("python asyncio timeout", max_results=5))

    assert rec.last.method == "POST"
    assert str(rec.last.url) == "https://api.exa.ai/search"
    assert rec.last.headers["x-api-key"] == "exa-key"
    assert rec.last_json() == {
        "query": "python asyncio timeout",
        "type": "auto",
        "numResults": 5,
        "contents": {"highlights": {"maxCharacters": 600}},
    }
    assert response.provider == "exa"
    assert response.request_id == "req-1"
    assert [r.url for r in response.results] == [
        "https://docs.python.org/3/library/asyncio-task.html",
        "https://blog.example.com/p",
        "https://bare.example.org/",
    ]
    first, second, third = response.results
    assert first.snippet == "asyncio.timeout() is a context manager … Use it."
    assert first.published_at == "2026-10-01T00:00:00.000Z"
    assert first.raw_content is None
    assert second.snippet == "A summary."
    assert third.snippet == ""
    assert all(r.provider == "exa" for r in response.results)


async def test_domain_filters_are_native_with_subdomains_and_still_checked_locally() -> None:
    answer = {
        "results": [
            {"title": "ok", "url": "https://docs.python.org/a"},
            {"title": "sub", "url": "https://www.python.org/b"},
            {"title": "leak", "url": "https://elsewhere.example/c"},
            {"title": "excluded", "url": "https://bad.python.org/d"},
        ]
    }
    rec = Recorder(httpx.Response(200, json=answer))
    query = SearchQuery("q", include_domains=["python.org"], exclude_domains=["bad.python.org"])
    response = await provider(rec).search(query)

    body = rec.last_json()
    assert body["includeDomains"] == ["python.org", "*.python.org"]
    assert body["excludeDomains"] == ["bad.python.org", "*.bad.python.org"]
    assert [r.url for r in response.results] == [
        "https://docs.python.org/a",
        "https://www.python.org/b",
    ]


def test_news_and_time_range() -> None:
    exa = ExaProvider("k")
    now = datetime(2026, 11, 15, 12, 30, tzinfo=timezone.utc)
    payload = exa.build_payload(SearchQuery("q", topic="news", time_range="week"), now=now)
    assert payload["category"] == "news"
    assert payload["startPublishedDate"] == "2026-11-08T12:30:00.000Z"
    assert "category" not in exa.build_payload(SearchQuery("q"), now=now)


def test_unsupported_options_are_skipped_not_sent() -> None:
    query = SearchQuery("q", language="uk", country="ua", include_raw_content=True)
    payload = ExaProvider("k").build_payload(query)
    assert set(payload) == {"query", "type", "numResults", "contents"}
    assert payload["contents"] == {"highlights": {"maxCharacters": 600}}


def test_options() -> None:
    payload = ExaProvider("k", search_type="fast", highlights=False).build_payload(SearchQuery("q"))
    assert payload["type"] == "fast"
    assert "contents" not in payload


async def test_stops_at_max_results() -> None:
    answer = {"results": [{"title": str(i), "url": f"https://e{i}.example/"} for i in range(5)]}
    rec = Recorder(httpx.Response(200, json=answer))
    response = await provider(rec).search(SearchQuery("q", max_results=2))
    assert len(response.results) == 2


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (401, AuthenticationError),
        (403, AuthenticationError),
        (402, QuotaExceededError),
        (429, RateLimitError),
        (400, InvalidRequestError),
        (503, ProviderUnavailableError),
    ],
)
async def test_errors(status: int, error: type[Exception]) -> None:
    body = {"requestId": "r", "error": "something", "tag": "SOME_TAG"}
    rec = Recorder(httpx.Response(status, json=body, headers={"Retry-After": "7"}))
    with pytest.raises(error) as info:
        await provider(rec).search(SearchQuery("q"))
    assert "something" in str(info.value)
    if isinstance(info.value, RateLimitError):
        assert info.value.retry_after == 7


@pytest.mark.parametrize("body", [{}, {"results": "nope"}, [], "text"])
async def test_unexpected_shape(body: object) -> None:
    rec = Recorder(httpx.Response(200, json=body))
    with pytest.raises(ResponseFormatError):
        await provider(rec).search(SearchQuery("q"))


def test_configuration_errors() -> None:
    with pytest.raises(ConfigurationError, match="empty"):
        ExaProvider("  ")
    with pytest.raises(ConfigurationError, match="search_type"):
        ExaProvider("k", search_type="deep")
    with pytest.raises(ConfigurationError, match="https"):
        ExaProvider("k", base_url="http://api.exa.ai")
    ExaProvider("k", base_url="http://127.0.0.1:9000/")  # a local proxy may use plain http


def test_repr_hides_the_key() -> None:
    assert "exa-key" not in repr(ExaProvider("exa-key"))


def test_one_search_is_one_credit() -> None:
    assert ExaProvider("k").search_credits(SearchQuery("q", depth="advanced")) == 1.0
