"""The relay: one entry point over an ordered list of providers.

Request flow (see docs/ARCHITECTURE.md):

1. Build and validate a :class:`SearchQuery`.
2. PII guard: reject queries containing personal data before any network call.
3. Cache lookup (identical query within the TTL): memory first, then the cache file if one
   is set.
4. Rate limit, if one is set: refuse the call without sending anything.
5. Try providers in order. Each provider gets ``RetryPolicy.max_attempts`` attempts for
   retryable errors (5xx, 429, connection errors; not timeouts). Quota/auth failures put the
   provider into cooldown and the relay falls back to the next provider; so does a monthly
   quota set with ``quotas`` once it is used up. This step stays within ``time_budget``.
6. Count the credits the answer cost, de-duplicate results, store in cache, return the
   response together with the list of failed attempts (so callers can see that a fallback
   happened).

Along the way the relay counts what happened (:meth:`SeekRelay.stats`, :meth:`SeekRelay.status`)
and, with ``on_event``, reports each step as a :class:`~seekrelay.events.RelayEvent`.
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import functools
import hashlib
import json
import logging
import os
import random
import sys
import time
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from types import TracebackType
from typing import Any, TypeVar

from ._text import one_line
from .cache import TTLCache
from .errors import (
    AllProvidersFailedError,
    AuthenticationError,
    ConfigurationError,
    InvalidRequestError,
    LimitExceededError,
    ProviderError,
    QueryRejectedError,
    QuotaExceededError,
    RateLimitError,
    TimeBudgetExceededError,
    UnsupportedOperationError,
)
from .events import (
    SEVERITY,
    EventHandler,
    EventKind,
    Monitor,
    Operation,
    ProviderStatus,
    RelayEvent,
    RelayStats,
)
from .models import (
    MAX_EXTRACT_URLS,
    ExtractedPage,
    ExtractResponse,
    FailedExtraction,
    LLMOptions,
    ProviderAttempt,
    SearchQuery,
    SearchResponse,
    SearchResult,
    canonical_url,
    validate_public_url,
)
from .pii import PIIGuard
from .providers.base import CALL_DEADLINE, EXTRACT_FORMATS, ProviderUsage, SearchProvider
from .quota import QuotaBook
from .store import DiskStore

__all__ = [
    "DEFAULT_CACHE_MAX_BYTES",
    "DEFAULT_TIME_BUDGET",
    "RetryPolicy",
    "SeekRelay",
    "dedupe_results",
]

logger = logging.getLogger("seekrelay")

T = TypeVar("T")

MAX_RETRY_AFTER_COOLDOWN = 3600.0
DEFAULT_TIME_BUDGET = 30.0
# Text up to this size is masked on the event loop (a few milliseconds); more goes to a thread.
_MASK_ON_LOOP_CHARS = 20_000
DEFAULT_CACHE_MAX_BYTES = 64 * 1024 * 1024
SLOW_HANDLER_SECONDS = 0.01

# Errors that say nothing about the provider's health: they never take it down.
_NOT_HEALTH = (InvalidRequestError, UnsupportedOperationError, TimeBudgetExceededError)

DEFAULT_PII_GUARD = PIIGuard()
"""Shared default guard (PIIGuard is immutable, so sharing is safe)."""


class _Unset(enum.Enum):
    """Marks an argument that was not passed, where ``None`` has a meaning of its own."""

    TOKEN = 0


_UNSET = _Unset.TOKEN


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Per-provider retry settings for retryable errors (5xx, 429, connection errors).

    Attributes:
        max_attempts: Attempts per provider, including the first one (1 = no retries).
        base_delay: First back-off delay in seconds; doubles on each retry.
        max_delay: Upper bound for a single delay. If a provider asks us to wait longer
            (``Retry-After``), the relay does not wait and falls back instead.
        jitter: Random +/- fraction applied to computed delays.
    """

    max_attempts: int = 2
    base_delay: float = 0.5
    max_delay: float = 8.0
    jitter: float = 0.2

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        if self.base_delay < 0 or self.max_delay < 0:
            raise ValueError("delays must not be negative")
        if not 0 <= self.jitter <= 1:
            raise ValueError("jitter must be between 0 and 1")

    def delay(self, attempt: int, retry_after: float | None = None) -> float:
        """Seconds to wait after the ``attempt``-th failed attempt (1-based)."""
        if retry_after is not None:
            return min(max(retry_after, 0.0), self.max_delay)
        # The exponent is capped: 2.0 ** 1024 overflows, and max_delay caps the result anyway.
        delay = self.base_delay * 2.0 ** min(attempt - 1, 64)
        if self.jitter:
            delay *= 1 + random.uniform(-self.jitter, self.jitter)
        return min(max(delay, 0.0), self.max_delay)


def dedupe_results(results: Iterable[SearchResult]) -> list[SearchResult]:
    """Drop results whose canonical URL was already seen (first occurrence wins)."""
    seen: set[str] = set()
    unique: list[SearchResult] = []
    for result in results:
        key = canonical_url(result.url)
        if key in seen:
            continue
        seen.add(key)
        unique.append(result)
    return unique


def _response_size(response: SearchResponse) -> int:
    """A rough size of a cached response in bytes: its strings plus a fixed part per result."""
    size = 1000 + sys.getsizeof(response.answer or "")
    for result in response.results:
        size += 400 + sys.getsizeof(result.title) + sys.getsizeof(result.url)
        size += sys.getsizeof(result.snippet) + sys.getsizeof(result.raw_content or "")
    return size


class _RateLimiter:
    """A token bucket: ``per_minute`` calls, refilled evenly. Two numbers of state."""

    __slots__ = ("_capacity", "_clock", "_rate", "_tokens", "_updated")

    def __init__(self, per_minute: int, clock: Callable[[], float]) -> None:
        self._capacity = float(per_minute)
        self._rate = per_minute / 60.0
        self._tokens = self._capacity
        self._clock = clock
        self._updated = clock()

    def take(self) -> float:
        """Take one call. Returns 0, or the seconds to wait when the bucket is empty."""
        now = self._clock()
        self._tokens = min(self._capacity, self._tokens + (now - self._updated) * self._rate)
        self._updated = now
        if self._tokens >= 1:
            self._tokens -= 1
            return 0.0
        return (1 - self._tokens) / self._rate


class SeekRelay:
    """Search through an ordered list of providers with fallback.

    Args:
        providers: Providers in priority order. Names must be unique.
        retry: Retry policy applied to each provider. Default: 2 attempts.
        cache_ttl: Seconds to cache non-empty search responses. ``None`` or ``0``
            disables the cache.
        cache_size: Maximum number of cached queries (LRU eviction).
        cache_max_bytes: Maximum estimated size of the cache (default 64 MiB); ``None``
            limits only the number of entries.
        pii_guard: Guard applied to queries, domain filters and URLs before sending.
            ``None`` disables it.
        fallback_on_invalid_request: Also fall back on HTTP 400/422. Off by default: a
            provider may have rejected the query deliberately, and sending it to the
            next provider would defeat that.
        fallback_on_empty: Try the next provider when one returns zero results.
        cooldown_seconds: How long to skip a provider after an auth or quota error. A
            rate limit whose ``retry_after`` exceeds ``retry.max_delay`` skips the provider
            for ``retry_after`` seconds instead, up to an hour. ``0`` disables both.
        time_budget: Upper bound in seconds for one ``search``/``extract`` call across all
            providers, retries and back-off (default 30). When it runs out, the running
            request is cancelled and the remaining providers are skipped, so the call ends
            with :class:`AllProvidersFailedError`. ``None`` means no limit. A call can pass
            its own value. The budget covers the providers' part of the call (the quota read
            before each one, the requests, retries and back-off), not the cache lookup before
            it, nor counting the credits and writing the cache file after an answer: credits
            already spent are always counted. ``on_event`` handlers, also those called
            during retries, are not interrupted either. With ``fallback_on_empty``, an empty
            answer received before the budget ran out is returned instead of the error.
        max_requests_per_minute: Calls per minute that may reach the providers (cache hits
            are free). Over it, a call raises :class:`LimitExceededError` at once and sends
            nothing. ``None`` (default) means no limit.
        on_event: A plain function that receives a :class:`~seekrelay.events.RelayEvent`
            for each step (see docs/MONITORING.md). It runs inside the call, so it must
            return quickly; an error in it is logged once and never breaks the call.
        cache_path: A SQLite file for the search cache and the quota counts, shared by
            processes and kept across restarts. It is created with permissions ``0600``
            because it holds queries and results. ``None`` (default) keeps both in memory.
            The disk cache follows ``cache_ttl`` and ``cache_max_bytes``.
        quotas: Credits per month for each provider, by name, e.g. ``{"tavily": 1000}``,
            in the provider's own units. The relay counts what successful calls cost and
            sends ``quota_low`` at 80%. Providers without an entry are not limited.
        quota_reset_day: Day of the month (1-28, at 00:00 UTC) on which the quotas start
            over. Set it to the day your plan renews.
        quota_stop: Skip a provider whose quota is used up until the next period, so the
            next one answers (default). ``False`` only counts and warns.
        allow_pii: ``False`` (default) masks personal data and secrets in the pages and search
            results this relay returns (``[EMAIL]``, ``[CARD]``, ``[PHONE]``, ...; see
            :meth:`PIIGuard.redact`). ``True`` returns the text as it is.
        llm_images, llm_links: Defaults for ``to_llm_context(images=, links=)`` of the
            responses this relay returns (:class:`LLMOptions`): images become
            ``[image: alt]`` and links ``text (url)`` unless set otherwise.
        sleep, clock, wall_clock: Injection points for tests.

    Use either the async API (``await search(...)``) or the sync API
    (``search_sync(...)``) on one instance, not both.
    """

    def __init__(
        self,
        providers: Sequence[SearchProvider],
        *,
        retry: RetryPolicy | None = None,
        cache_ttl: float | None = 600.0,
        cache_size: int = 256,
        cache_max_bytes: int | None = DEFAULT_CACHE_MAX_BYTES,
        pii_guard: PIIGuard | None = DEFAULT_PII_GUARD,
        fallback_on_invalid_request: bool = False,
        fallback_on_empty: bool = False,
        cooldown_seconds: float = 300.0,
        time_budget: float | None = DEFAULT_TIME_BUDGET,
        max_requests_per_minute: int | None = None,
        on_event: EventHandler | None = None,
        cache_path: str | os.PathLike[str] | None = None,
        quotas: Mapping[str, float] | None = None,
        quota_reset_day: int = 1,
        quota_stop: bool = True,
        llm_images: bool = False,
        llm_links: str = "rewrite",
        allow_pii: bool = False,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        providers = list(providers)
        if not providers:
            raise ConfigurationError("At least one provider is required")
        names = [p.name for p in providers]
        duplicates = sorted({n for n in names if names.count(n) > 1})
        if duplicates:
            raise ConfigurationError(f"Duplicate providers: {', '.join(duplicates)}")
        if cooldown_seconds < 0:
            raise ValueError("cooldown_seconds must not be negative")
        if time_budget is not None and time_budget <= 0:
            raise ValueError("time_budget must be positive (or None for no limit)")
        if max_requests_per_minute is not None and max_requests_per_minute < 1:
            raise ValueError("max_requests_per_minute must be at least 1 (or None for no limit)")
        if cache_max_bytes is not None and cache_max_bytes < 1:
            raise ValueError("cache_max_bytes must be positive (or None for no limit)")
        unknown = sorted(set(quotas or {}) - set(names))
        if unknown:
            raise ConfigurationError(f"Quotas for unknown providers: {', '.join(unknown)}")

        self._llm_options = LLMOptions(images=llm_images, links=llm_links)
        self._redactor = None if allow_pii else PIIGuard(detect_phones=True)
        self._providers = providers
        self._retry = retry or RetryPolicy()
        self._cache: TTLCache[SearchResponse] | None = (
            TTLCache(
                cache_ttl,
                cache_size,
                clock=clock,
                max_bytes=cache_max_bytes,
                sizeof=_response_size,
            )
            if cache_ttl
            else None
        )
        self._pii_guard = pii_guard
        self._fallback_on_invalid_request = fallback_on_invalid_request
        self._fallback_on_empty = fallback_on_empty
        self._cooldown_seconds = cooldown_seconds
        self._time_budget = time_budget
        self._limiter = (
            _RateLimiter(max_requests_per_minute, clock) if max_requests_per_minute else None
        )
        self._max_requests_per_minute = max_requests_per_minute
        self._on_event = on_event
        self._handler_error_logged = False
        self._slow_handler_logged = False
        self._sleep = sleep
        self._clock = clock
        self._cooldown_until: dict[str, float] = {}
        self._monitor = Monitor(names, clock)
        self._wall_clock = wall_clock
        self._cache_ttl = cache_ttl
        self._cache_max_bytes = cache_max_bytes
        self._store = DiskStore(cache_path) if cache_path is not None else None
        self._disk_cache = self._store if self._cache is not None else None
        self._quota = (
            QuotaBook(quotas, reset_day=quota_reset_day, store=self._store, wall_clock=wall_clock)
            if quotas
            else None
        )
        self._quota_stop = quota_stop
        self._quota_paused: set[str] = set()  # providers whose cooldown is a used-up quota
        self._sync_loop: asyncio.AbstractEventLoop | None = None
        self._closed = False

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        env_file: str | os.PathLike[str] | None = None,
        **overrides: Any,
    ) -> SeekRelay:
        """Build a relay from environment variables (see docs/CONFIGURATION.md).

        ``env_file`` names a ``.env`` file to read as well; real environment variables win.
        """
        from .config import build_relay_from_env

        return build_relay_from_env(env, env_file=env_file, **overrides)

    # ------------------------------------------------------------------ introspection

    @property
    def providers(self) -> tuple[SearchProvider, ...]:
        return tuple(self._providers)

    @property
    def provider_names(self) -> list[str]:
        return [p.name for p in self._providers]

    def cooldown_remaining(self, provider_name: str) -> float:
        """Seconds until ``provider_name`` is tried again (0 if it is available)."""
        until = self._cooldown_until.get(provider_name)
        if until is None:
            return 0.0
        remaining = until - self._clock()
        if remaining <= 0:
            del self._cooldown_until[provider_name]
            return 0.0
        return remaining

    def reset_cooldowns(self) -> None:
        self._cooldown_until.clear()

    def clear_cache(self) -> None:
        """Empty the cache, the cache file included (quota counts stay); also after
        :meth:`aclose`."""
        if self._cache is not None:
            self._cache.clear()
        if self._disk_cache is None:
            return
        if not self._closed:
            self._disk_cache.cache_clear()
            return
        # The relay's own connection is closed for good, so that a thread still running
        # cannot open it again; this explicit call empties the file over one of its own.
        once = DiskStore(self._disk_cache.path)
        try:
            once.cache_clear()
        finally:
            once.close()

    def stats(self) -> RelayStats:
        """A snapshot of the counters since the relay was created (see docs/MONITORING.md)."""
        return self._monitor.stats()

    def status(self) -> dict[str, ProviderStatus]:
        """The state of each provider right now, in priority order.

        With ``quotas`` the counts come from memory: another process that shares the cache
        file shows up here after this relay's next call or :meth:`sync_quotas`.
        """
        statuses = {}
        for p in self._providers:
            quota: dict[str, float] = {}
            if self._quota is not None and self._quota.has(p.name):
                quota = {
                    "quota": self._quota.limit(p.name),
                    "quota_used": self._quota.used(p.name),
                    "quota_resets_at": self._quota.resets_at(),
                }
            statuses[p.name] = self._monitor.status(
                p.name, self.cooldown_remaining(p.name), **quota
            )
        return statuses

    async def sync_quotas(self) -> dict[str, ProviderUsage]:
        """Raise the count to what providers that report usage (Tavily) say was spent: credits
        the same key spent elsewhere, or in a run without the cache file.

        A lower number than the relay's own count is ignored: Tavily's ``/usage`` lagged
        behind by minutes in the live check, and taking it would undo credits really spent.
        Only providers with a quota are asked. A provider's own billing period may start on
        another day than ``quota_reset_day``; set that day to match. A provider that fails
        to answer keeps the count (logged at WARNING). A number that arrives after a new
        period began is returned but not counted: it may belong to the old period.

        Returns:
            What each provider that answered reported.
        """
        self._ensure_open()
        reported: dict[str, ProviderUsage] = {}
        if self._quota is None:
            return reported
        for provider in self._providers:
            if not self._quota.has(provider.name):
                continue
            period = self._quota.period()
            try:
                usage = await provider.fetch_usage()
            except ProviderError as exc:
                logger.warning(
                    "provider %s did not report its usage: %s", provider.name, type(exc).__name__
                )
                continue
            if usage is None:
                continue
            reported[provider.name] = usage
            counted = await self._quota.raise_to(provider.name, usage.used, period=period)
            if counted is None:
                # A new period began while the provider answered: the number may be the old
                # period's, and the new count must not start from it.
                logger.info("usage of %s arrived as a new period began; not counted", provider.name)
                continue
            used, warn = counted
            self._quota_reached(provider, "search", used, warn)
        return reported

    def __repr__(self) -> str:
        return f"SeekRelay(providers={self.provider_names!r})"

    # ------------------------------------------------------------------ search

    async def search(
        self,
        query: str | SearchQuery,
        *,
        time_budget: float | _Unset | None = _UNSET,
        **options: Any,
    ) -> SearchResponse:
        """Search the web.

        Args:
            query: Query text, or a ready :class:`SearchQuery`.
            time_budget: This call's own limit in seconds instead of the relay's
                ``time_budget``; ``None`` means no limit.
            **options: :class:`SearchQuery` fields (``max_results``, ``topic``,
                ``time_range``, ``include_domains`` ...) when ``query`` is a string.

        Raises:
            QueryRejectedError: the query or a domain filter contains personal data or
                a secret.
            LimitExceededError: ``max_requests_per_minute`` is used up.
            InvalidRequestError: a provider rejected the request (no fallback by default).
            ConfigurationError: no configured provider can search (``local`` only extracts).
            AllProvidersFailedError: every provider failed or was in cooldown.
        """
        self._ensure_open()
        budget = self._resolve_budget(time_budget)
        if isinstance(query, SearchQuery):
            if options:
                raise TypeError("Pass options inside SearchQuery or as keywords, not both")
            search_query = query
        else:
            search_query = SearchQuery(text=query, **options)
        self._monitor.searches += 1

        if self._pii_guard is not None:
            try:
                self._pii_guard.check(search_query.text)
                for domain in (*search_query.include_domains, *search_query.exclude_domains):
                    self._pii_guard.check(domain, what="domain filter")
            except QueryRejectedError:
                self._blocked("search")
                raise

        if self._cache is not None:
            cached = self._cache.get(search_query)
            if cached is None and self._disk_cache is not None:
                # Not copied into memory: the entry there would live a full TTL longer.
                cached = await self._disk_get(search_query)
                if cached is not None:  # another process may have written it unmasked
                    await self._mask_results(cached)
            if cached is not None:
                logger.debug("cache hit for %r", search_query.text)
                self._monitor.cache_hits += 1
                # A copy, without the original call's fallback history or latency.
                hit = replace(
                    cached,
                    results=list(cached.results),
                    from_cache=True,
                    attempts=(),
                    latency_ms=0.0,
                )
                self._emit(
                    "served",
                    "search",
                    provider=hit.provider,
                    results=len(hit.results),
                    latency_ms=0.0,
                    from_cache=True,
                )
                hit.llm_options = self._llm_options
                return hit

        capable = [p for p in self._providers if p.supports_search]
        if not capable:
            raise ConfigurationError(
                "None of the configured providers supports search "
                f"(configured: {', '.join(self.provider_names)})"
            )

        self._take_rate_limit("search")
        attempts: list[ProviderAttempt] = []
        empty_response: SearchResponse | None = None
        deadline = self._deadline(budget)
        for provider in capable:
            await self._refresh_quota(provider, deadline)
            if self._skip(provider, "search", deadline, budget, attempts):
                continue
            response = await self._call_provider(
                provider,
                "search",
                functools.partial(provider.search, search_query),
                deadline,
                budget,
                attempts,
            )
            if response is None:
                continue

            response.results = dedupe_results(response.results)
            self._succeeded(provider, "search", response.latency_ms, backup=bool(attempts))
            await self._spend(
                provider, "search", functools.partial(provider.search_credits, search_query)
            )
            # After the credits are counted: masking may wait for a thread, and a cancel there
            # must not lose what the provider already charged.
            await self._mask_results(response)
            if not response.results and self._fallback_on_empty:
                attempts.append(
                    ProviderAttempt(provider.name, "EmptyResult", "provider returned no results")
                )
                empty_response = empty_response or response
                continue

            response.attempts = tuple(attempts)
            if self._cache is not None and response.results:
                # Store a private copy: callers may mutate the response they receive.
                stored = replace(response, results=list(response.results), attempts=())
                self._cache.set(search_query, stored)
                if self._disk_cache is not None:
                    await self._disk_set(search_query, stored)
            if attempts:
                logger.info("search served by %s after fallback", provider.name)
                self._emit("fallback", "search", provider=provider.name)
            self._emit(
                "served",
                "search",
                provider=provider.name,
                results=len(response.results),
                latency_ms=response.latency_ms,
            )
            response.llm_options = self._llm_options
            return response

        if empty_response is not None:
            empty_response.attempts = tuple(attempts)
            self._emit(
                "served",
                "search",
                provider=empty_response.provider,
                results=0,
                latency_ms=empty_response.latency_ms,
            )
            empty_response.llm_options = self._llm_options
            return empty_response
        raise self._all_failed("search", attempts)

    # ------------------------------------------------------------------ extract

    async def extract(
        self,
        urls: str | Sequence[str],
        *,
        advanced: bool = False,
        format: str = "markdown",
        time_budget: float | _Unset | None = _UNSET,
    ) -> ExtractResponse:
        """Fetch the clean text of one or more pages, as Markdown or (``format="text"``) plain text.

        Only providers with ``supports_extract`` take part (``local`` and Tavily), in order.
        The first one that answers gets every URL; a URL it failed on goes on to the next one
        only when the provider allows it (:meth:`~seekrelay.providers.base.SearchProvider.forwards`:
        ``local`` for the reasons in its ``fallback_on``, never for ``blocked_*`` or
        ``robots_*``; Tavily never). Pages and failures of all of them come back in one
        response, in the order of ``urls``: ``provider`` is the first that returned pages,
        ``providers`` all of them, and credits are counted per provider for what it was sent.
        If a later provider refuses the URLs handed on, the pages already fetched still come
        back and the refusal is in ``attempts``. ``time_budget`` works as in :meth:`search`.

        Raises:
            ValueError: a URL is not an absolute public http(s) URL or is longer than
                :data:`~seekrelay.models.MAX_URL_LENGTH`, there are more than
                :data:`~seekrelay.models.MAX_EXTRACT_URLS` URLs, or ``format`` is neither
                ``"markdown"`` nor ``"text"``.
            QueryRejectedError: a URL contains personal data or a secret.
            LimitExceededError: ``max_requests_per_minute`` is used up.
            ConfigurationError: no configured provider supports extraction.
            AllProvidersFailedError: every capable provider failed.
        """
        self._ensure_open()
        if format not in EXTRACT_FORMATS:
            raise ValueError("format must be 'markdown' or 'text'")
        budget = self._resolve_budget(time_budget)
        url_list = [urls] if isinstance(urls, str) else list(urls)
        cleaned = list(dict.fromkeys(validate_public_url(u) for u in url_list))
        if not cleaned:
            raise ValueError("At least one URL is required")
        if len(cleaned) > MAX_EXTRACT_URLS:
            raise ValueError(f"At most {MAX_EXTRACT_URLS} URLs per extract call")
        self._monitor.extracts += 1
        deadline = self._deadline(budget)
        if self._pii_guard is not None:
            try:
                for url in cleaned:
                    self._pii_guard.check_url(url)
                    await asyncio.sleep(0)  # a long URL list must not stall the loop in one piece
            except QueryRejectedError:
                self._blocked("extract")
                raise

        capable = [p for p in self._providers if p.supports_extract]
        if not capable:
            raise ConfigurationError(
                "None of the configured providers supports extract "
                f"(configured: {', '.join(self.provider_names)})"
            )

        self._take_rate_limit("extract")
        attempts: list[ProviderAttempt] = []
        pending = cleaned  # URLs the next provider is asked for
        pages: list[ExtractedPage] = []
        failures: dict[str, FailedExtraction] = {}  # the latest failure of each URL
        served: list[str] = []  # providers that returned pages, in order
        answered: str | None = None  # the first provider that answered at all
        latency_ms = 0.0
        batch_error: ProviderError | None = None
        for provider in capable:
            if not pending:
                break
            await self._refresh_quota(provider, deadline)
            if self._skip(provider, "extract", deadline, budget, attempts):
                continue
            try:
                response = await self._call_provider(
                    provider,
                    "extract",
                    functools.partial(provider.extract, pending, advanced=advanced, format=format),
                    deadline,
                    budget,
                    attempts,
                )
            except ProviderError:
                if answered is None:
                    raise
                break  # refused the URLs handed on (in attempts): keep what came back before
            if response is None:
                continue
            backup = bool(attempts) or answered is not None
            self._succeeded(provider, "extract", response.latency_ms, backup=backup)
            await self._spend(
                provider,
                "extract",
                functools.partial(provider.extract_credits, response, advanced=advanced),
            )
            if response.batch_error is not None:
                # Some batches failed; an exhausted quota there must still pause the provider.
                self._batch_failed(provider, response.batch_error)
                batch_error = batch_error or response.batch_error
            if backup:
                self._emit("fallback", "extract", provider=provider.name)
            self._emit(
                "served",
                "extract",
                provider=provider.name,
                results=len(response.pages),
                failed=len(response.failed),
                latency_ms=response.latency_ms,
            )
            answered = answered or provider.name
            latency_ms += response.latency_ms
            if response.pages and provider.name not in served:
                served.append(provider.name)
            pages.extend(response.pages)
            for page in response.pages:
                failures.pop(page.url, None)
            forward: set[str] = set()
            for failure in response.failed:
                failures[failure.url] = failure
                if provider.forwards(failure):
                    forward.add(failure.url)
            # Only the URLs this provider was asked for and failed on for a reason it forwards.
            pending = [url for url in pending if url in forward]
            if pending:
                logger.info("extract: %d URLs go on to the next provider", len(pending))
        if answered is None:
            raise self._all_failed("extract", attempts)
        pages = await self._masked_pages(pages)
        order = {url: index for index, url in enumerate(cleaned)}
        last = len(order)
        return ExtractResponse(
            provider=served[0] if served else answered,
            pages=sorted(pages, key=lambda page: order.get(page.url, last)),
            failed=sorted(failures.values(), key=lambda failure: order.get(failure.url, last)),
            latency_ms=latency_ms,
            attempts=tuple(attempts),
            providers=tuple(served),
            batch_error=batch_error,
            llm_options=self._llm_options,
        )

    # ------------------------------------------------------------------ internals

    async def _off_the_loop(self, work: Callable[[], T], size: int) -> T:
        """Run CPU work on the loop when it is small, else in a thread (masking a big page)."""
        if size <= _MASK_ON_LOOP_CHARS:
            return work()
        return await asyncio.to_thread(work)

    async def _mask_results(self, response: SearchResponse) -> None:
        """Mask personal data in a search response in place, unless ``allow_pii``."""
        redact = self._redactor.redact if self._redactor is not None else None
        if redact is None:
            return

        def mask() -> tuple[list[SearchResult], str | None]:
            results = [
                replace(
                    result,
                    title=redact(result.title),
                    snippet=redact(result.snippet),
                    raw_content=None if result.raw_content is None else redact(result.raw_content),
                )
                for result in response.results
            ]
            return results, None if response.answer is None else redact(response.answer)

        size = len(response.answer or "") + sum(
            len(r.title) + len(r.snippet) + len(r.raw_content or "") for r in response.results
        )
        response.results, response.answer = await self._off_the_loop(mask, size)

    async def _masked_pages(self, pages: list[ExtractedPage]) -> list[ExtractedPage]:
        """The pages with personal data masked, unless ``allow_pii``."""
        redact = self._redactor.redact if self._redactor is not None else None
        if redact is None:
            return pages

        def mask(page: ExtractedPage) -> ExtractedPage:
            return replace(
                page,
                content=redact(page.content),
                title=None if page.title is None else redact(page.title),
                description=None if page.description is None else redact(page.description),
                outline=tuple((level, redact(text)) for level, text in page.outline),
            )

        def mask_all() -> list[ExtractedPage]:
            return [mask(page) for page in pages]

        # One decision for all pages and every masked field: a hundred pages just under the
        # limit would hold the loop as long as one page far over it.
        size = sum(
            len(page.content)
            + len(page.title or "")
            + len(page.description or "")
            + sum(len(text) for _, text in page.outline)
            for page in pages
        )
        return await self._off_the_loop(mask_all, size)

    def _resolve_budget(self, value: float | _Unset | None) -> float | None:
        if isinstance(value, _Unset):
            return self._time_budget
        if value is not None and value <= 0:
            raise ValueError("time_budget must be positive (or None for no limit)")
        return value

    @staticmethod
    def _deadline(budget: float | None) -> float | None:
        """Event-loop time by which the current call must finish (``None``: no budget)."""
        if budget is None:
            return None
        return asyncio.get_running_loop().time() + budget

    def _skip(
        self,
        provider: SearchProvider,
        operation: Operation,
        deadline: float | None,
        budget: float | None,
        attempts: list[ProviderAttempt],
    ) -> bool:
        """True if ``provider`` sits this call out (quota used up, cooldown, no time left)."""
        self._lift_quota_pause(provider)
        if (
            self._quota is not None
            and self._quota_stop
            and self._quota.has(provider.name)
            and self._quota.exhausted(provider.name)
            and self.cooldown_remaining(provider.name) <= 0
        ):
            # Used up before this relay knew: a restart, another process, sync_quotas.
            self._pause_for_quota(provider, operation, self._quota.used(provider.name))
        return self._skip_if_cooling_down(provider, attempts) or self._skip_if_out_of_time(
            provider, deadline, budget, attempts
        )

    async def _refresh_quota(self, provider: SearchProvider, deadline: float | None) -> None:
        """Read the count again before a call: another process sharing the cache file may have
        used the quota up since this one last wrote to it.

        The read counts against the call's time budget: a file held by another process must
        not stretch the call. Out of time, the count stays as it was and ``_skip`` then skips
        the provider for lack of time.
        """
        if self._quota is None or not self._quota_stop or not self._quota.has(provider.name):
            return
        if deadline is None:
            await self._quota.refresh(provider.name)
            return
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._quota.refresh(provider.name), remaining)

    def _lift_quota_pause(self, provider: SearchProvider) -> None:
        """End a quota pause once the quota has room again.

        The pause runs on the monotonic clock, which stops while the machine sleeps, so a new
        period can begin before it ends; ``sync_quotas()`` can also lower the count.
        """
        if (
            provider.name in self._quota_paused
            and self._quota is not None
            and not self._quota.exhausted(provider.name)
        ):
            self._quota_paused.discard(provider.name)
            self._cooldown_until.pop(provider.name, None)

    async def _spend(
        self, provider: SearchProvider, operation: Operation, price: Callable[[], float]
    ) -> None:
        """Count what a successful call cost; warn and pause when a quota runs low or out."""
        try:
            credits = float(price())
        except Exception:
            # A custom provider's price list must not fail a call that already succeeded.
            logger.warning("provider %s could not price a call; counted as 0", provider.name)
            logger.debug("traceback of that error", exc_info=True)
            return
        if not credits > 0:  # also NaN
            return
        self._monitor.spent(provider.name, credits)
        if self._quota is None or not self._quota.has(provider.name):
            return
        used, warn = await self._quota.add(provider.name, credits)
        self._quota_reached(provider, operation, used, warn)

    def _quota_reached(
        self, provider: SearchProvider, operation: Operation, used: float, warn: bool
    ) -> None:
        assert self._quota is not None
        limit = self._quota.limit(provider.name)
        if warn:
            logger.warning(
                "provider %s has used %.0f of %.0f credits this month", provider.name, used, limit
            )
            self._emit("quota_low", operation, provider=provider.name, credits=used, quota=limit)
        if (
            self._quota_stop
            and self._quota.exhausted(provider.name)  # whole millionths, not the float `used`
            # Not again while paused to the end of the period (1 s: two clocks are compared).
            and self.cooldown_remaining(provider.name) < self._quota.seconds_to_reset() - 1.0
        ):
            self._pause_for_quota(provider, operation, used)

    def _pause_for_quota(self, provider: SearchProvider, operation: Operation, used: float) -> None:
        """Skip ``provider`` until its quota period ends: a cooldown with a known end."""
        assert self._quota is not None
        seconds = self._quota.seconds_to_reset()
        limit = self._quota.limit(provider.name)
        self._cooldown_until[provider.name] = self._clock() + seconds
        self._quota_paused.add(provider.name)
        logger.warning(
            "provider %s used its quota (%.0f of %.0f); skipped for %.0fs, until the next period",
            provider.name,
            used,
            limit,
            seconds,
        )
        self._emit(
            "cooldown",
            operation,
            provider=provider.name,
            error="QuotaExceededError",
            seconds=seconds,
            credits=used,
            quota=limit,
        )
        if self._monitor.paused(provider.name):
            self._emit(
                "provider_down",
                operation,
                provider=provider.name,
                error="QuotaExceededError",
                credits=used,
                quota=limit,
            )

    @staticmethod
    def _disk_key(query: SearchQuery) -> str:
        # A hash, so the key column does not hold the query text (the value still does).
        text = json.dumps(query.to_dict(), sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    async def _disk_get(self, query: SearchQuery) -> SearchResponse | None:
        assert self._disk_cache is not None
        try:
            value = await asyncio.to_thread(
                self._disk_cache.cache_get,
                self._disk_key(query),
                self._wall_clock(),
                self._cache_ttl,
            )
            if value is None:
                return None
            # Whatever another process or version wrote: anything wrong in it is a miss.
            response = SearchResponse.from_dict(json.loads(value))
        except Exception:
            logger.debug("unreadable entry in the cache file, ignored", exc_info=True)
            return None
        if response.query != query:  # a hash collision, or an entry written by hand
            return None
        return response

    async def _disk_set(self, query: SearchQuery, response: SearchResponse) -> None:
        assert self._disk_cache is not None and self._cache_ttl
        try:
            data = response.to_dict()
            value = json.dumps(data, ensure_ascii=False)
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                # A lone surrogate (a snippet cut through an emoji) cannot be stored as UTF-8.
                value = json.dumps(data)
            await asyncio.to_thread(
                functools.partial(
                    self._disk_cache.cache_set,
                    self._disk_key(query),
                    value,
                    now=self._wall_clock(),
                    ttl=self._cache_ttl,
                    max_bytes=self._cache_max_bytes,
                )
            )
        except Exception:
            # The answer is already in hand; a cache write must never cost the caller it.
            logger.debug("could not write to the cache file", exc_info=True)

    def _take_rate_limit(self, operation: Operation) -> None:
        if self._limiter is None:
            return
        wait = self._limiter.take()
        if not wait:
            return
        self._monitor.limit_exceeded += 1
        self._emit("limit_exceeded", operation, error="LimitExceededError", seconds=wait)
        raise LimitExceededError(
            f"more than {self._max_requests_per_minute} calls per minute; "
            f"the next one can go in {wait:.1f}s",
            retry_after=wait,
        )

    async def _call_provider(
        self,
        provider: SearchProvider,
        operation: Operation,
        call: Callable[[], Awaitable[T]],
        deadline: float | None,
        budget: float | None,
        attempts: list[ProviderAttempt],
    ) -> T | None:
        """Run one provider. ``None`` means it failed and the next one may try."""
        self._monitor.called(provider.name)
        try:
            return await self._within_budget(provider, operation, call, deadline, budget)
        except ProviderError as exc:
            self._provider_failed(provider, operation, exc, attempts)
            if not exc.fallback and not self._fallback_on_invalid_request:
                raise
            return None

    async def _within_budget(
        self,
        provider: SearchProvider,
        operation: Operation,
        call: Callable[[], Awaitable[T]],
        deadline: float | None,
        budget: float | None,
    ) -> T:
        """Run ``call`` with retries; cancel it when the call's time budget runs out."""
        if deadline is None:
            return await self._with_retry(provider, operation, call)
        # Lets a provider return finished work just before the deadline (Tavily's batches).
        token = CALL_DEADLINE.set(deadline)
        try:
            remaining = deadline - asyncio.get_running_loop().time()
            return await asyncio.wait_for(self._with_retry(provider, operation, call), remaining)
        except asyncio.TimeoutError:
            # _with_retry turns every exception from a provider into ProviderError, so a
            # TimeoutError here can only come from wait_for itself.
            raise TimeBudgetExceededError(
                provider.name, f"cancelled: the {budget:g}s time budget ran out"
            ) from None
        finally:
            CALL_DEADLINE.reset(token)

    def _skip_if_out_of_time(
        self,
        provider: SearchProvider,
        deadline: float | None,
        budget: float | None,
        attempts: list[ProviderAttempt],
    ) -> bool:
        if deadline is None or asyncio.get_running_loop().time() < deadline:
            return False
        attempts.append(
            ProviderAttempt(
                provider.name,
                "TimeBudget",
                f"skipped: the {budget:g}s time budget is used up",
            )
        )
        return True

    async def _with_retry(
        self, provider: SearchProvider, operation: Operation, call: Callable[[], Awaitable[T]]
    ) -> T:
        attempt = 1
        while True:
            try:
                return await call()
            except ProviderError as exc:
                if not exc.retryable or attempt >= self._retry.max_attempts:
                    raise
                retry_after = exc.retry_after if isinstance(exc, RateLimitError) else None
                if retry_after is not None and retry_after > self._retry.max_delay:
                    logger.info(
                        "%s asks to wait %.0fs; falling back instead of waiting",
                        provider.name,
                        retry_after,
                    )
                    raise
                delay = self._retry.delay(attempt, retry_after)
                logger.info(
                    "%s: %s - retry %d/%d in %.2fs",
                    provider.name,
                    one_line(exc.message),
                    attempt + 1,
                    self._retry.max_attempts,
                    delay,
                )
                self._monitor.retried(provider.name)
                self._emit(
                    "retry",
                    operation,
                    provider=provider.name,
                    error=type(exc).__name__,
                    status_code=exc.status_code,
                    attempt=attempt + 1,
                    seconds=delay,
                )
                await self._sleep(delay)
                attempt += 1
            except Exception as exc:
                # A bug or an unexpected payload in one provider must not take the whole
                # search down: log it and let the relay fall back. The traceback holds local
                # paths and whatever the exception quotes, so it stays at DEBUG.
                logger.warning(
                    "provider %s raised an unexpected %s", provider.name, type(exc).__name__
                )
                logger.debug("traceback of that error", exc_info=True)
                raise ProviderError(
                    provider.name, f"unexpected {type(exc).__name__}: {str(exc)[:200]}"
                ) from exc

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("SeekRelay is closed; create a new instance")

    def _skip_if_cooling_down(
        self, provider: SearchProvider, attempts: list[ProviderAttempt]
    ) -> bool:
        remaining = self.cooldown_remaining(provider.name)
        if remaining <= 0:
            return False
        attempts.append(
            ProviderAttempt(
                provider.name,
                "Cooldown",
                f"skipped for another {remaining:.0f}s after an auth, quota or rate-limit error",
            )
        )
        return True

    def _cooldown_for(self, exc: ProviderError) -> float | None:
        """Seconds to skip a provider after ``exc``, or ``None`` for no cooldown."""
        if not self._cooldown_seconds:
            return None
        if isinstance(exc, (AuthenticationError, QuotaExceededError)):
            return self._cooldown_seconds
        if (
            isinstance(exc, RateLimitError)
            and exc.retry_after is not None
            and exc.retry_after > self._retry.max_delay
        ):
            # The provider said when to come back; asking earlier only costs a round
            # trip per call (e.g. SearXNG with all upstream engines suspended).
            # The ceiling is for a value that would switch the provider off for good.
            return min(exc.retry_after, MAX_RETRY_AFTER_COOLDOWN)
        return None

    def _provider_failed(
        self,
        provider: SearchProvider,
        operation: Operation,
        exc: ProviderError,
        attempts: list[ProviderAttempt],
    ) -> None:
        error = type(exc).__name__
        attempts.append(
            ProviderAttempt(
                provider=provider.name,
                error=error,
                message=exc.message,
                status_code=exc.status_code,
            )
        )
        went_down = self._monitor.failed(
            provider.name, error, health=not isinstance(exc, _NOT_HEALTH)
        )
        # Class and status only: the message is the provider's text, which may even fake a
        # closing tag of the LLM block when an agent reads stderr together with stdout.
        status = f" (HTTP {exc.status_code})" if exc.status_code else ""
        logger.warning("provider %s failed: %s%s", provider.name, error, status)
        logger.debug("provider %s said: %s", provider.name, one_line(exc.message))
        self._emit(
            "failure", operation, provider=provider.name, error=error, status_code=exc.status_code
        )
        went_down = self._pause(provider, operation, exc) or went_down
        if went_down:
            self._emit(
                "provider_down",
                operation,
                provider=provider.name,
                error=error,
                status_code=exc.status_code,
            )

    def _batch_failed(self, provider: SearchProvider, exc: ProviderError) -> None:
        """Part of an extract failed while the rest succeeded: not a failed call."""
        error = type(exc).__name__
        self._monitor.error_seen(provider.name, error)
        status = f" (HTTP {exc.status_code})" if exc.status_code else ""
        logger.warning("provider %s failed on some URLs: %s%s", provider.name, error, status)
        self._emit(
            "failure", "extract", provider=provider.name, error=error, status_code=exc.status_code
        )
        if self._pause(provider, "extract", exc):
            self._emit(
                "provider_down",
                "extract",
                provider=provider.name,
                error=error,
                status_code=exc.status_code,
            )

    def _pause(self, provider: SearchProvider, operation: Operation, exc: ProviderError) -> bool:
        """Start a cooldown if ``exc`` calls for one. True if the provider has just gone down."""
        seconds = self._cooldown_for(exc)
        if seconds is None:
            return False
        until = self._clock() + seconds
        if until > self._cooldown_until.get(provider.name, 0.0):
            # Never shorten a longer pause (a used-up quota) with an error of a call in flight.
            self._cooldown_until[provider.name] = until
            self._quota_paused.discard(provider.name)
        self._emit(
            "cooldown", operation, provider=provider.name, error=type(exc).__name__, seconds=seconds
        )
        return self._monitor.paused(provider.name)

    def _succeeded(
        self, provider: SearchProvider, operation: Operation, latency_ms: float, *, backup: bool
    ) -> None:
        outage = self._monitor.succeeded(provider.name, latency_ms, backup=backup)
        if outage is not None:
            self._emit("provider_up", operation, provider=provider.name, seconds=outage)

    def _blocked(self, operation: Operation) -> None:
        self._monitor.blocked += 1
        self._emit("blocked", operation, error="QueryRejectedError")

    def _all_failed(
        self, operation: Operation, attempts: list[ProviderAttempt]
    ) -> AllProvidersFailedError:
        self._monitor.all_failed += 1
        self._emit("all_failed", operation, attempt=len(attempts))
        return AllProvidersFailedError(attempts)

    def _emit(self, kind: EventKind, operation: Operation, **fields: Any) -> None:
        """Hand an event to ``on_event``. Without a handler no event is even created."""
        handler = self._on_event
        if handler is None:
            return
        event = RelayEvent(kind, SEVERITY[kind], operation, at=time.time(), **fields)
        started = time.perf_counter()
        try:
            handler(event)
        except Exception as exc:
            self._monitor.handler_errors += 1
            if not self._handler_error_logged:
                self._handler_error_logged = True
                logger.warning(
                    "on_event handler raised %s; the call goes on (logged once)",
                    type(exc).__name__,
                )
            logger.debug("traceback of that error", exc_info=True)
            return
        elapsed = time.perf_counter() - started
        if elapsed > SLOW_HANDLER_SECONDS and not self._slow_handler_logged:
            self._slow_handler_logged = True
            logger.warning(
                "on_event handler took %.0f ms; it runs inside each call, so hand slow work "
                "to a queue (logged once)",
                elapsed * 1000,
            )

    # ------------------------------------------------------------------ sync API

    def search_sync(
        self,
        query: str | SearchQuery,
        *,
        time_budget: float | _Unset | None = _UNSET,
        **options: Any,
    ) -> SearchResponse:
        """Blocking version of :meth:`search` for scripts and notebooks without asyncio."""
        return self._run_sync(self.search(query, time_budget=time_budget, **options))

    def extract_sync(
        self,
        urls: str | Sequence[str],
        *,
        advanced: bool = False,
        format: str = "markdown",
        time_budget: float | _Unset | None = _UNSET,
    ) -> ExtractResponse:
        """Blocking version of :meth:`extract`."""
        return self._run_sync(
            self.extract(urls, advanced=advanced, format=format, time_budget=time_budget)
        )

    def _run_sync(self, coro: Coroutine[Any, Any, T]) -> T:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            coro.close()
            raise RuntimeError(
                "The sync API cannot run inside an event loop; use 'await relay.search(...)'"
            )
        # One private loop for the whole lifetime of the instance, so the HTTP connection
        # pool (bound to the loop that created it) stays valid between calls.
        if self._sync_loop is None or self._sync_loop.is_closed():
            self._sync_loop = asyncio.new_event_loop()
        return self._sync_loop.run_until_complete(coro)

    # ------------------------------------------------------------------ lifecycle

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await asyncio.gather(*(p.aclose() for p in self._providers), return_exceptions=True)
        if self._store is not None:
            await asyncio.to_thread(self._store.close)

    def close(self) -> None:
        """Close providers when the sync API was used."""
        if self._sync_loop is not None and not self._sync_loop.is_closed():
            try:
                self._sync_loop.run_until_complete(self.aclose())
            finally:
                self._sync_loop.close()
                self._sync_loop = None
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(self.aclose())
        else:
            raise RuntimeError("Inside an event loop use 'await relay.aclose()'")

    async def __aenter__(self) -> SeekRelay:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    def __enter__(self) -> SeekRelay:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()
