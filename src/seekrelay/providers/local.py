"""Provider ``local``: pages fetched and extracted in this process, no key, no third party.

Needs ``pip install seekrelay[extract]``. Every URL is downloaded by
:class:`~seekrelay._webfetch.PageFetcher` (public addresses only, checked on connect; redirects
checked hop by hop; size and time limits) and turned into its visible main text by
:class:`~seekrelay._extract.TextExtractor`. A URL that fails is listed in ``failed`` with a
short reason code; the call itself fails only on a bad request.

The site's robots.txt is obeyed unless ``respect_robots=False`` (see :mod:`seekrelay._robots`):
every hop of a download is checked against the robots.txt of its own site, and a refused URL
fails with ``robots_disallowed`` or ``robots_unreachable``, which never go to another provider.

A 429 answer with a short ``Retry-After`` gets one more try here. Failed URLs whose reason is in
``fallback_on`` go on to the next provider that can extract (see :mod:`seekrelay._fallback`).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Collection, Sequence
from datetime import datetime, timezone

from .._extract import (
    DEFAULT_EXTRACT_TIMEOUT,
    MAX_SIGNAL_CHARS,
    ExtractionError,
    PageText,
    TextExtractor,
)
from .._fallback import DEFAULT_FALLBACK_REASONS, check_fallback_reasons, may_forward
from .._netguard import DEFAULT_PORTS
from .._robots import RobotsChecker
from .._text import one_line
from .._webfetch import (
    DEFAULT_FETCH_TIMEOUT,
    DEFAULT_MAX_BYTES,
    FetchedPage,
    FetchError,
    PageFetcher,
)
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

__all__ = ["DEFAULT_MAX_PARALLEL_FETCHES", "DEFAULT_RETRY_429_WAIT", "LocalProvider"]

DEFAULT_MAX_PARALLEL_FETCHES = 8
DEFAULT_RETRY_429_WAIT = 5.0  # seconds: the longest Retry-After worth one more try here
_BUDGET_MARGIN = 0.05  # seconds: return finished pages before the relay cancels the call
SIGNAL_HEADERS = ("x-robots-tag", "tdm-reservation", "tdm-policy")
"""Response headers whose values go into a page's signals, as sent."""
ROBOTS_NOT_CHECKED = "not_checked"  # signal robots.txt with respect_robots=False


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
        fallback_on: Failure codes for which a URL goes on to the next provider that can
            extract; ``None`` means :data:`~seekrelay._fallback.DEFAULT_FALLBACK_REASONS`, an
            empty collection turns it off. ``blocked_*`` and ``robots_*`` raise ``ValueError``.
        links: In markdown, keep links as ``[text](url)``; by default a link keeps its text.
        images: In markdown, keep images as ``![alt](src)``; by default they are left out.
        outline: In markdown, start with the title, the description and a table of contents
            of the headings; ``description`` and ``outline`` are page fields either way.
        outline_depth: Deepest heading level in that table of contents (1-6); ``None`` takes
            every level the page has.
        unsafe_urls: Keep links and images whose address is no place on the web
            (``javascript:``, ``data:``, ``file:`` ...); markdown holding them is dangerous to
            render.
        respect_robots: Obey the robots.txt of every site a download touches; ``False``
            skips it.
        retry_429_wait: The longest ``Retry-After`` (seconds) of a 429 answer that is waited
            out for one more try here; ``0`` turns the retry off.
        fetcher, extractor, robots: Injection points for tests. Without ``robots`` a
            :class:`~seekrelay._robots.RobotsChecker` over the fetcher is made.
        clock: Returns the timestamp written into ``fetched_at``.
        sleep: Waits before the retry after a 429; an injection point for tests.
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
        fallback_on: Collection[str] | None = None,
        retry_429_wait: float = DEFAULT_RETRY_429_WAIT,
        links: bool = False,
        images: bool = False,
        unsafe_urls: bool = False,
        outline: bool = True,
        outline_depth: int | None = None,
        respect_robots: bool = True,
        fetcher: PageFetcher | None = None,
        extractor: TextExtractor | None = None,
        robots: RobotsChecker | None = None,
        clock: Callable[[], datetime] = _utc_now,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    ) -> None:
        # No super().__init__(): the base class would build an httpx.AsyncClient that reads the
        # proxy variables, and this provider never sends a request through it.
        if max_parallel < 1:
            raise ValueError("max_parallel must be at least 1")
        if not 0 <= retry_429_wait < float("inf"):
            raise ValueError("retry_429_wait must be a finite number, 0 or more")
        if isinstance(fallback_on, str):
            raise ValueError("fallback_on must be a collection of reason codes, not a string")
        self._fallback_on = (
            DEFAULT_FALLBACK_REASONS if fallback_on is None else check_fallback_reasons(fallback_on)
        )
        self._retry_429_wait = float(retry_429_wait)
        self._sleep = sleep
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
        self._extractor = extractor or TextExtractor(
            timeout=extract_timeout,
            links=links,
            images=images,
            unsafe_urls=unsafe_urls,
            outline=outline,
            outline_depth=outline_depth,
        )
        self._robots: RobotsChecker | None = None
        if respect_robots:
            self._robots = robots or RobotsChecker(self._fetcher)
        self._fetch_slots = asyncio.Semaphore(max_parallel)
        self._clock = clock

    # ------------------------------------------------------------------ public API

    async def search(self, query: SearchQuery) -> SearchResponse:
        raise UnsupportedOperationError(self.name, "search is not supported by this provider")

    def extract_credits(self, response: ExtractResponse, *, advanced: bool = False) -> float:
        """Pages fetched here cost nothing."""
        return 0.0

    @property
    def respect_robots(self) -> bool:
        """Whether the robots.txt of every site a download touches is obeyed."""
        return self._robots is not None

    @property
    def fallback_on(self) -> frozenset[str]:
        """Failure codes for which a URL goes on to the next provider that can extract."""
        return self._fallback_on

    def forwards(self, failure: FailedExtraction) -> bool:
        """True for a failure in ``fallback_on``; never for ``blocked_*`` or ``robots_*``."""
        return may_forward(failure.error, self._fallback_on)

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
            fetched, robots = await self._download(url)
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
            signals=_signals(fetched, text, robots),
            description=text.description,
            outline=text.outline,
        )

    async def _download(self, url: str) -> tuple[FetchedPage, str | None]:
        """Download ``url``; after a 429 with a short ``Retry-After``, wait and try once more.

        The download slot is given back while waiting. With robots.txt on, every hop is
        checked against its site's robots.txt before it is requested. Also returns what the
        robots.txt of the last hop said (``None`` if nothing was checked).
        """
        if self._robots is None:
            check = None
            said = [ROBOTS_NOT_CHECKED]
        else:
            robots = self._robots
            said = []

            async def check(hop: str) -> None:
                said.append(await robots.check(hop))

        async with self._fetch_slots:
            try:
                return await self._fetcher.fetch(url, check=check), (said[-1] if said else None)
            except FetchError as exc:
                wait = self._wait_before_retry(exc)
                if wait is None:
                    raise
        await self._sleep(wait)
        async with self._fetch_slots:
            return await self._fetcher.fetch(url, check=check), (said[-1] if said else None)

    def _wait_before_retry(self, exc: FetchError) -> float | None:
        """Seconds to wait before one more try, or ``None`` when it is not worth it."""
        wait = exc.retry_after
        if not self._retry_429_wait or exc.status_code != 429 or wait is None:
            return None
        if wait > self._retry_429_wait:
            return None
        time_left = self._time_left()
        if time_left is not None and wait >= time_left - _BUDGET_MARGIN:
            return None  # the call ends before the wait does
        return wait


def _signals(
    fetched: FetchedPage, text: PageText, robots: str | None
) -> tuple[tuple[str, str], ...]:
    """What the site says about the use of the page, as stated, never interpreted.

    ``robots.txt`` (``allowed``, ``no_file`` or ``not_checked``), the headers in
    :data:`SIGNAL_HEADERS` (``header:<name>``, repeats joined by ``", "``) and the ``<meta>``
    tags the extractor found (``meta:<name>``). Values are on one line and cut to a fixed length.
    """
    signals: list[tuple[str, str]] = []
    if robots is not None:
        signals.append(("robots.txt", robots))
    for name in SIGNAL_HEADERS:
        values = [one_line(value) for key, value in fetched.headers if key == name]
        if values:
            signals.append((f"header:{name}", ", ".join(values)[:MAX_SIGNAL_CHARS]))
    signals.extend((f"meta:{name}", value) for name, value in text.meta)
    return tuple(signals)
