"""Exa (https://exa.ai) - search by meaning over its own web index.

API reference: https://exa.ai/docs/reference/search
"""

from __future__ import annotations

import logging
import math
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from ..errors import ConfigurationError, ResponseFormatError
from ..models import (
    SearchQuery,
    SearchResponse,
    SearchResult,
    TimeRange,
    Topic,
    is_http_url,
    optional_str,
)
from .base import SearchProvider, require_https

__all__ = ["EXA_BASE_URL", "EXA_SEARCH_TYPES", "ExaProvider"]

logger = logging.getLogger("seekrelay")

EXA_BASE_URL = "https://api.exa.ai"

EXA_SEARCH_TYPES = ("auto", "fast", "instant", "lite")
"""Search types this provider sends. The ``deep`` types cost about twice as much and take
seconds longer, so they are left out."""

_DAYS = {TimeRange.DAY: 1, TimeRange.WEEK: 7, TimeRange.MONTH: 30, TimeRange.YEAR: 365}
_HIGHLIGHT_CHARS = 600  # per passage; a result came with 240-1,280 characters in the live check


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


class ExaProvider(SearchProvider):
    """Exa web and news search.

    Exa looks for pages by meaning rather than by matching words, so it often finds what a
    keyword engine misses ("companies that make X", "posts like this one"). The provider only
    searches: each result's snippet is made of Exa's highlights, the short passages that
    match the query, which the search price includes (March 2026 pricing: first 10 results).
    Full page text is not requested, so ``include_raw_content`` is ignored here.

    Domain filters are sent natively, each domain also as ``*.domain`` so that subdomains
    match as they do everywhere in SeekRelay, and then applied strictly on the client side.
    ``language`` and ``country`` have no Exa counterpart and are skipped.

    Args:
        api_key: Key from https://dashboard.exa.ai.
        base_url: API root. Must be ``https`` (plain ``http`` only for localhost).
        search_type: One of :data:`EXA_SEARCH_TYPES`. ``auto`` lets Exa choose.
        highlights: Ask for highlights to build snippets. Without them results carry
            only a title and a URL.
        **kwargs: ``timeout``, ``client``, ``user_agent``, ``max_concurrency``.

    One successful search counts as one credit, i.e. one request (see
    :meth:`~seekrelay.providers.base.SearchProvider.search_credits`).
    """

    name = "exa"

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = EXA_BASE_URL,
        search_type: str = "auto",
        highlights: bool = True,
        **kwargs: Any,
    ) -> None:
        if not api_key or not api_key.strip():
            raise ConfigurationError("Exa API key is empty")
        if search_type not in EXA_SEARCH_TYPES:
            raise ConfigurationError(f"search_type must be one of {', '.join(EXA_SEARCH_TYPES)}")
        self._base_url = require_https(base_url, "Exa")
        super().__init__(**kwargs)
        self._api_key = api_key.strip()
        self._search_type = search_type
        self._highlights = highlights

    # ------------------------------------------------------------------ request

    def build_payload(self, query: SearchQuery, *, now: datetime | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "query": query.text,
            "type": self._search_type,
            "numResults": query.max_results,
        }
        if query.include_domains:
            payload["includeDomains"] = _with_subdomains(query.include_domains)
        if query.exclude_domains:
            payload["excludeDomains"] = _with_subdomains(query.exclude_domains)
        if query.topic is Topic.NEWS:
            payload["category"] = "news"
        if query.time_range is not None:
            start = (now or datetime.now(timezone.utc)) - timedelta(days=_DAYS[query.time_range])
            payload["startPublishedDate"] = start.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        if self._highlights:
            payload["contents"] = {"highlights": {"maxCharacters": _HIGHLIGHT_CHARS}}
        if query.language or query.country:
            logger.debug("exa: language and country are not supported, parameters skipped")
        if query.include_raw_content:
            logger.debug("exa: full page text is not requested, include_raw_content skipped")
        return payload

    # ------------------------------------------------------------------ search

    async def search(self, query: SearchQuery) -> SearchResponse:
        started = time.perf_counter()
        response = await self._send(
            "POST",
            f"{self._base_url}/search",
            json=self.build_payload(query),
            headers={"x-api-key": self._api_key, "Accept": "application/json"},
        )
        data = self._json(response)
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise ResponseFormatError(self.name, "'results' list missing in search response")

        results: list[SearchResult] = []
        for item in data["results"]:
            if not isinstance(item, dict) or not is_http_url(str(item.get("url") or "")):
                continue
            url = str(item["url"]).strip()
            # The filters are native here, but a filter must hold whatever the provider sends.
            if not query.allows_url(url):
                continue
            results.append(
                SearchResult(
                    title=optional_str(item.get("title")) or "",
                    url=url,
                    snippet=_snippet(item),
                    provider=self.name,
                    score=_as_float(item.get("score")),
                    published_at=optional_str(item.get("publishedDate")),
                )
            )
            if len(results) >= query.max_results:
                break

        return SearchResponse(
            query=query,
            provider=self.name,
            results=results,
            latency_ms=self._elapsed_ms(started),
            request_id=optional_str(data.get("requestId"))
            or optional_str(response.headers.get("x-request-id")),
        )


def _with_subdomains(domains: tuple[str, ...]) -> list[str]:
    return [entry for domain in domains for entry in (domain, f"*.{domain}")]


def _snippet(item: dict[str, Any]) -> str:
    highlights = item.get("highlights")
    if isinstance(highlights, list):
        parts = [" ".join(h.split()) for h in highlights if isinstance(h, str) and h.strip()]
        if parts:
            return " … ".join(parts)
    return " ".join((optional_str(item.get("summary")) or "").split())
