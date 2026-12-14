"""Provider ``local``: pages fetched and extracted in this process, no key, no third party.

Needs ``pip install seekrelay[extract]``. Every URL is downloaded by
:class:`~seekrelay._webfetch.PageFetcher` (public addresses only, checked on connect; redirects
checked hop by hop; size and time limits) and turned into its visible main text by
:class:`~seekrelay._extract.TextExtractor`. A URL that fails is listed in ``failed`` with a
short reason code; the call itself fails only on a bad request.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Collection, Sequence
from datetime import datetime, timezone

from .._extract import DEFAULT_EXTRACT_TIMEOUT, ExtractionError, TextExtractor
from .._netguard import DEFAULT_PORTS
from .._webfetch import DEFAULT_FETCH_TIMEOUT, DEFAULT_MAX_BYTES, FetchError, PageFetcher
from ..errors import InvalidRequestError, UnsupportedOperationError
from ..models import (
    MAX_EXTRACT_URLS,
    ExtractedPage,
    ExtractResponse,
    FailedExtraction,
    SearchQuery,
    SearchResponse,
    validate_public_url,
)
from .base import EXTRACT_FORMATS, SearchProvider

__all__ = ["DEFAULT_MAX_PARALLEL_FETCHES", "LocalProvider"]

DEFAULT_MAX_PARALLEL_FETCHES = 8
_BUDGET_MARGIN = 0.05  # seconds: return finished pages before the relay cancels the call


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class LocalProvider(SearchProvider):
    """Fetch and extract pages in this process: no API key, no third party in the path.

    It cannot search, so it is only useful next to a provider that can. Every URL is fetched on
    its own: one that fails is reported in ``failed`` and the others still come back, so the call
    fails only on a bad request.

    Args:
        max_bytes: Largest page body kept in memory, after unpacking.
        fetch_timeout: Seconds for one download, its redirects included.
        extract_timeout: Seconds for one page's text extraction.
        ports: Ports the fetcher may connect to.
        max_parallel: Downloads in flight at once; also the size of the connection pool.
        fetcher, extractor: Injection points for tests.
        clock: Returns the timestamp written into ``fetched_at``.
    """

    name = "local"
    supports_search = False
    supports_extract = True

    def __init__(
        self,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        fetch_timeout: float = DEFAULT_FETCH_TIMEOUT,
        extract_timeout: float = DEFAULT_EXTRACT_TIMEOUT,
        ports: Collection[int] = DEFAULT_PORTS,
        max_parallel: int = DEFAULT_MAX_PARALLEL_FETCHES,
        fetcher: PageFetcher | None = None,
        extractor: TextExtractor | None = None,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        # No super().__init__(): the base class would build an httpx.AsyncClient that reads the
        # proxy variables, and this provider never sends a request through it.
        if max_parallel < 1:
            raise ValueError("max_parallel must be at least 1")
        self._timeout = fetch_timeout
        self._slots = None
        self._owns_client = False
        self._owns_fetcher = fetcher is None
        self._fetcher = fetcher or PageFetcher(
            max_bytes=max_bytes,
            timeout=fetch_timeout,
            ports=ports,
            max_connections=max_parallel,
        )
        self._extractor = extractor or TextExtractor(timeout=extract_timeout)
        self._fetch_slots = asyncio.Semaphore(max_parallel)
        self._clock = clock

    # ------------------------------------------------------------------ public API

    async def search(self, query: SearchQuery) -> SearchResponse:
        raise UnsupportedOperationError(self.name, "search is not supported by this provider")

    def extract_credits(self, response: ExtractResponse, *, advanced: bool = False) -> float:
        """Pages fetched here cost nothing."""
        return 0.0

    async def aclose(self) -> None:
        if self._owns_fetcher:
            await self._fetcher.aclose()

    async def extract(
        self, urls: Sequence[str], *, advanced: bool = False, format: str = "markdown"
    ) -> ExtractResponse:
        """Fetch and extract every URL. ``advanced`` is accepted and ignored.

        A URL that cannot be fetched or parsed is a result, not a failure of the call: it lands
        in ``failed`` with a short reason code and the rest of the pages still come back.
        """
        if format not in EXTRACT_FORMATS:
            raise InvalidRequestError(self.name, "format must be 'markdown' or 'text'")
        try:
            unique = list(dict.fromkeys(validate_public_url(u) for u in urls))
        except ValueError as exc:
            raise InvalidRequestError(self.name, str(exc)) from exc
        if not unique:
            raise InvalidRequestError(self.name, "no URLs to extract")
        if len(unique) > MAX_EXTRACT_URLS:
            raise InvalidRequestError(self.name, f"at most {MAX_EXTRACT_URLS} URLs per call")

        started = time.perf_counter()
        time_left = self._time_left()
        timeout = None if time_left is None else max(time_left - _BUDGET_MARGIN, 0.0)
        tasks = [asyncio.ensure_future(self._one(url, format)) for url in unique]
        try:
            await asyncio.wait(tasks, timeout=timeout)
        finally:
            for task in tasks:
                task.cancel()  # only unfinished ones: out of time, or this call was cancelled
            outcomes = await asyncio.gather(*tasks, return_exceptions=True)

        pages: list[ExtractedPage] = []
        failed: list[FailedExtraction] = []
        for url, outcome in zip(unique, outcomes, strict=True):
            if isinstance(outcome, ExtractedPage):
                pages.append(outcome)
            elif isinstance(outcome, FailedExtraction):
                failed.append(outcome)
            elif isinstance(outcome, asyncio.CancelledError):
                failed.append(FailedExtraction(url=url, error="timeout"))
            else:
                raise outcome  # a bug, not a page failure
        return ExtractResponse(
            provider=self.name,
            pages=pages,
            failed=failed,
            latency_ms=self._elapsed_ms(started),
        )

    # ------------------------------------------------------------------ internals

    async def _one(self, url: str, format: str) -> ExtractedPage | FailedExtraction:
        try:
            async with self._fetch_slots:
                fetched = await self._fetcher.fetch(url)
            fetched_at = self._clock().isoformat(timespec="seconds")
            text = await self._extractor.extract(fetched, format=format)
        except (FetchError, ExtractionError) as exc:
            return FailedExtraction(url=url, error=exc.reason)
        return ExtractedPage(
            url=url,
            content=text.content,
            provider=self.name,
            final_url=fetched.final_url,
            title=text.title,
            published_at=text.published_at,
            fetched_at=fetched_at,
        )
