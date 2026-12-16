"""Personal data in what the relay returns: masked by default, as it is with allow_pii."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from seekrelay import (
    ExtractedPage,
    ExtractResponse,
    SearchQuery,
    SearchResponse,
    SearchResult,
    SeekRelay,
)
from seekrelay.config import build_relay_from_env

from .conftest import FakeProvider

PII = "Write to info@example.com or call +380 44 123 4567. Card 4111 1111 1111 1111."
MASKED = "Write to [EMAIL] or call [PHONE]. Card [CARD]."


class PIIProvider(FakeProvider):
    """Answers with personal data in every text field."""

    def __init__(self, content: str = PII) -> None:
        super().__init__("pii", extract=True)
        self.content = content

    async def search(self, query: SearchQuery) -> SearchResponse:
        self.calls += 1
        result = SearchResult(
            title=f"Title {PII}",
            url="https://x.example/",
            snippet=PII,
            provider=self.name,
            raw_content=PII,
        )
        return SearchResponse(query=query, provider=self.name, results=[result], answer=PII)

    async def extract(
        self, urls: Sequence[str], *, advanced: bool = False, format: str = "markdown"
    ) -> ExtractResponse:
        self.calls += 1
        pages = [
            ExtractedPage(
                url=url,
                content=self.content,
                provider=self.name,
                title=PII,
                description=PII,
                outline=((1, PII), (2, "Plain heading")),
            )
            for url in urls
        ]
        return ExtractResponse(provider=self.name, pages=pages)


async def test_search_is_masked_by_default() -> None:
    async with SeekRelay([PIIProvider()]) as relay:
        response = await relay.search("q")
    result = response.results[0]
    assert (result.title, result.snippet, result.raw_content) == (f"Title {MASKED}", MASKED, MASKED)
    assert response.answer == MASKED
    assert "info@example.com" not in response.to_llm_context(use_raw_content=True)


async def test_extract_is_masked_by_default() -> None:
    async with SeekRelay([PIIProvider()]) as relay:
        response = await relay.extract("https://x.example/")
    page = response.pages[0]
    assert (page.content, page.title, page.description) == (MASKED, MASKED, MASKED)
    assert page.outline == ((1, MASKED), (2, "Plain heading"))
    assert "4111" not in json.dumps(response.to_dict())


async def test_allow_pii_returns_the_text_as_it_is() -> None:
    async with SeekRelay([PIIProvider()], allow_pii=True) as relay:
        searched = await relay.search("q")
        extracted = await relay.extract("https://x.example/")
    assert searched.results[0].snippet == PII and searched.answer == PII
    assert extracted.pages[0].content == PII


async def test_a_large_page_is_masked_in_a_thread() -> None:
    content = (PII + "\n") * 2000  # well over what is masked on the event loop
    async with SeekRelay([PIIProvider(content)]) as relay:
        response = await relay.extract("https://x.example/")
    assert response.pages[0].content == (MASKED + "\n") * 2000


async def test_many_small_pages_are_masked_in_a_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    # Each page alone is small; together they would hold the event loop.
    threads: list[int] = []
    original = asyncio.to_thread

    async def counting(func, /, *args, **kwargs):  # type: ignore[no-untyped-def]
        threads.append(1)
        return await original(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", counting)
    urls = [f"https://x.example/{i}" for i in range(100)]
    content = (PII + "\n") * 40  # about 3,000 characters a page
    async with SeekRelay([PIIProvider(content)]) as relay:
        response = await relay.extract(urls)
    assert len(response.pages) == 100
    assert all(page.content == (MASKED + "\n") * 40 for page in response.pages)
    assert threads == [1]  # one thread for all pages


async def test_credits_are_counted_before_masking() -> None:
    class Broken:
        def redact(self, text: str) -> str:
            raise RuntimeError("masking failed")

    async with SeekRelay([PIIProvider()]) as relay:
        relay._redactor = Broken()  # type: ignore[assignment]
        with pytest.raises(RuntimeError):
            await relay.search("q")
        assert relay.stats().providers["pii"].credits_used == 1


async def test_memory_cache_keeps_the_masked_text() -> None:
    provider = PIIProvider()
    async with SeekRelay([provider]) as relay:
        await relay.search("q")
        hit = await relay.search("q")
    assert provider.calls == 1 and hit.from_cache
    assert hit.results[0].snippet == MASKED


async def test_unmasked_entry_in_a_shared_cache_file_is_masked(tmp_path: Path) -> None:
    path = tmp_path / "cache.sqlite"
    async with SeekRelay([PIIProvider()], allow_pii=True, cache_path=path) as writer:
        assert (await writer.search("q")).results[0].snippet == PII
    reader_provider = PIIProvider()
    async with SeekRelay([reader_provider], cache_path=path) as reader:
        hit = await reader.search("q")
    assert reader_provider.calls == 0 and hit.from_cache
    assert hit.results[0].snippet == MASKED and hit.answer == MASKED


@pytest.mark.parametrize(("value", "masked"), [(None, True), ("false", True), ("true", False)])
async def test_allow_pii_from_env(value: str | None, masked: bool) -> None:
    env = {"TAVILY_API_KEY": "t"}
    if value is not None:
        env["SEEKRELAY_ALLOW_PII"] = value
    relay = build_relay_from_env(env)
    assert (relay._redactor is not None) is masked
    await relay.aclose()
