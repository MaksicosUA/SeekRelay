from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

pytest.importorskip("trafilatura")

from seekrelay._extract import ExtractionError, PageText
from seekrelay._webfetch import FetchedPage, FetchError
from seekrelay.errors import InvalidRequestError, UnsupportedOperationError
from seekrelay.models import MAX_EXTRACT_URLS, ExtractResponse, SearchQuery
from seekrelay.providers.local import LocalProvider


def fixed_clock() -> datetime:
    return datetime(2026, 12, 14, 10, 30, tzinfo=timezone.utc)


def fetched(url: str, final_url: str | None = None) -> FetchedPage:
    return FetchedPage(
        url=url,
        final_url=final_url or url,
        status_code=200,
        media_type="text/html",
        charset="utf-8",
        headers=(),
        body=b"<html></html>",
    )


class FakeFetcher:
    """Serves scripted pages (or raises a scripted error) and counts what ran at once."""

    def __init__(self, pages: dict[str, FetchedPage | FetchError], delay: float = 0.0) -> None:
        self._pages = pages
        self._delay = delay
        self.calls: list[str] = []
        self.active = 0
        self.max_active = 0
        self.closed = False

    async def fetch(
        self, url: str, *, max_bytes: int | None = None, accept: object = None
    ) -> FetchedPage:
        self.calls.append(url)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(self._delay)
            outcome = self._pages[url]
        finally:
            self.active -= 1
        if isinstance(outcome, FetchError):
            raise outcome
        return outcome

    async def aclose(self) -> None:
        self.closed = True


class FakeExtractor:
    """Returns scripted text per final URL, or raises a scripted error."""

    def __init__(self, texts: dict[str, PageText | ExtractionError]) -> None:
        self._texts = texts
        self.calls: list[tuple[str, str]] = []

    async def extract(self, page: FetchedPage, *, format: str = "markdown") -> PageText:
        self.calls.append((page.final_url, format))
        outcome = self._texts[page.final_url]
        if isinstance(outcome, ExtractionError):
            raise outcome
        return outcome


async def test_a_redirected_page_keeps_both_urls() -> None:
    url = "https://example.com/start"
    final = "https://example.com/end"
    provider = LocalProvider(
        fetcher=FakeFetcher({url: fetched(url, final)}),
        extractor=FakeExtractor(
            {final: PageText(content="Main text", title="A title", published_at="2026-12-01")}
        ),
        clock=fixed_clock,
    )

    response = await provider.extract([url])

    assert response.provider == "local"
    assert response.failed == []
    assert len(response.pages) == 1
    page = response.pages[0]
    assert page.url == url
    assert page.final_url == final
    assert page.provider == "local"
    assert page.content == "Main text"
    assert page.title == "A title"
    assert page.published_at == "2026-12-01"
    assert page.fetched_at == "2026-12-14T10:30:00+00:00"
    assert page.truncated is False


async def test_mixed_outcomes_keep_the_input_order() -> None:
    ok = "https://example.com/ok"
    blocked = "https://example.com/blocked"
    challenge = "https://example.com/challenge"
    provider = LocalProvider(
        fetcher=FakeFetcher(
            {
                ok: fetched(ok),
                blocked: FetchError("blocked_address"),
                challenge: fetched(challenge),
            }
        ),
        extractor=FakeExtractor(
            {ok: PageText(content="Fine"), challenge: ExtractionError("interstitial")}
        ),
        clock=fixed_clock,
    )

    response = await provider.extract([ok, blocked, challenge])

    assert response.provider == "local"
    assert [page.url for page in response.pages] == [ok]
    assert [failure.url for failure in response.failed] == [blocked, challenge]
    assert [failure.error for failure in response.failed] == ["blocked_address", "interstitial"]


async def test_when_every_url_fails_the_call_still_returns() -> None:
    first = "https://example.com/a"
    second = "https://example.com/b"
    provider = LocalProvider(
        fetcher=FakeFetcher({first: FetchError("blocked_address"), second: FetchError("timeout")}),
        extractor=FakeExtractor({}),
        clock=fixed_clock,
    )

    response = await provider.extract([first, second])

    assert response.pages == []
    assert len(response.failed) == 2


async def test_the_format_reaches_the_extractor() -> None:
    url = "https://example.com/page"
    extractor = FakeExtractor({url: PageText(content="text")})
    provider = LocalProvider(
        fetcher=FakeFetcher({url: fetched(url)}), extractor=extractor, clock=fixed_clock
    )

    await provider.extract([url])
    await provider.extract([url], format="text")

    assert extractor.calls == [(url, "markdown"), (url, "text")]


async def test_duplicate_urls_are_fetched_once() -> None:
    url = "https://example.com/page"
    fetcher = FakeFetcher({url: fetched(url)})
    provider = LocalProvider(
        fetcher=fetcher,
        extractor=FakeExtractor({url: PageText(content="text")}),
        clock=fixed_clock,
    )

    response = await provider.extract([url, url, url])

    assert fetcher.calls == [url]
    assert len(response.pages) == 1


async def test_a_bad_request_fetches_nothing() -> None:
    url = "https://example.com/page"
    fetcher = FakeFetcher({url: fetched(url)})
    provider = LocalProvider(fetcher=fetcher, extractor=FakeExtractor({}), clock=fixed_clock)

    with pytest.raises(InvalidRequestError):
        await provider.extract([url], format="html")
    with pytest.raises(InvalidRequestError):
        await provider.extract([])
    with pytest.raises(InvalidRequestError):
        await provider.extract(["http://localhost/"])
    with pytest.raises(InvalidRequestError):
        await provider.extract([f"https://example.com/{i}" for i in range(MAX_EXTRACT_URLS + 1)])

    assert fetcher.calls == []


async def test_max_parallel_caps_the_fetches_in_flight() -> None:
    urls = [f"https://example.com/{i}" for i in range(10)]
    fetcher = FakeFetcher({url: fetched(url) for url in urls}, delay=0.01)
    provider = LocalProvider(
        fetcher=fetcher,
        extractor=FakeExtractor({url: PageText(content="text") for url in urls}),
        max_parallel=2,
        clock=fixed_clock,
    )

    response = await provider.extract(urls)

    assert fetcher.max_active <= 2
    assert len(response.pages) == 10


async def test_the_time_budget_cuts_the_call_short() -> None:
    from seekrelay.providers.base import CALL_DEADLINE

    urls = ["https://example.com/slow", "https://example.com/slower"]
    provider = LocalProvider(
        fetcher=FakeFetcher({url: fetched(url) for url in urls}, delay=5),
        extractor=FakeExtractor({}),
        clock=fixed_clock,
    )
    loop = asyncio.get_running_loop()
    token = CALL_DEADLINE.set(loop.time() + 0.1)
    try:
        started = loop.time()
        response = await provider.extract(urls)
        elapsed = loop.time() - started
    finally:
        CALL_DEADLINE.reset(token)

    assert elapsed < 1
    assert response.pages == []
    assert [failure.error for failure in response.failed] == ["timeout", "timeout"]


async def test_search_is_not_supported() -> None:
    provider = LocalProvider(fetcher=FakeFetcher({}), extractor=FakeExtractor({}))

    with pytest.raises(UnsupportedOperationError):
        await provider.search(SearchQuery("anything"))


def test_extract_credits_are_zero() -> None:
    provider = LocalProvider(fetcher=FakeFetcher({}), extractor=FakeExtractor({}))

    assert provider.extract_credits(ExtractResponse(provider="local", pages=[])) == 0.0


async def test_aclose_closes_only_a_fetcher_it_created() -> None:
    fake = FakeFetcher({})
    injected = LocalProvider(fetcher=fake, extractor=FakeExtractor({}))
    await injected.aclose()
    assert fake.closed is False

    own = LocalProvider()
    await own.aclose()


def test_max_parallel_must_be_at_least_one() -> None:
    with pytest.raises(ValueError):
        LocalProvider(max_parallel=0)


async def test_a_failure_never_repeats_the_url() -> None:
    url = "https://example.com/page?token=SECRET"
    provider = LocalProvider(
        fetcher=FakeFetcher({url: FetchError("blocked_address")}),
        extractor=FakeExtractor({}),
        clock=fixed_clock,
    )

    response = await provider.extract([url])

    assert len(response.failed) == 1
    assert "SECRET" not in response.failed[0].error
