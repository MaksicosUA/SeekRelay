# Adding a provider

A provider is a subclass of `SearchProvider` that translates `SearchQuery` into one API
call and maps the answer to `SearchResponse`. The base class already handles the HTTP
client, timeouts, the cap on requests in flight (`max_concurrency`), transport errors and
common status codes. Pass `**kwargs` on to `super().__init__()` so these settings reach it.

## Checklist

1. Create `src/seekrelay/providers/<name>.py`.
2. Set the class attributes `name` (unique, lower-case) and `supports_extract`.
3. Validate configuration in `__init__` and raise `ConfigurationError` for missing keys,
   before calling `super().__init__()` so that no HTTP client is left open. Check a base
   URL that a key is sent to with `require_https(base_url, "Name")`. Send every request
   through `self._send()`: it applies the timeout, the size limit and the concurrency cap.
4. Implement `search()`; implement `extract()` if the API can fetch page content.
5. Map every `SearchQuery` field the API supports. For fields it cannot express:
   apply them client-side (`query.allows_url(url)` for domain filters) or log at DEBUG
   and skip. Never silently widen a filter.
6. Override `_raise_for_status()` only for non-standard status codes, then call
   `super()._raise_for_status(response)`.
7. Export it in `providers/__init__.py` and `seekrelay/__init__.py`; add env support
   in `config.py` if needed (and to `DEFAULT_PROVIDER_ORDER`).
8. Set the price list (below) if the default of one unit per request is wrong.
9. Add tests with `httpx.MockTransport` (see `tests/test_exa.py`): request mapping,
   response mapping, each error code, empty results.
10. Document parameter mapping, status codes and cost in `docs/PROVIDERS.md`.

## A small real example

[`providers/exa.py`](../src/seekrelay/providers/exa.py) is about 150 lines and shows the
whole pattern: key and base URL checked before the HTTP client exists, a `build_payload()`
that tests can call directly, native filters plus `query.allows_url()`, and nothing but
the base class for status codes.

## Price list

The relay adds up what successful calls cost, for `stats()` and for monthly quotas. Three
methods tell it the price, in the provider's own units (credits, requests):

| Method | Default | Override when |
|---|---|---|
| `search_credits(query)` | `1.0` per request | the price depends on the query (Tavily: `advanced` costs 2) or the provider is free (SearXNG: 0) |
| `extract_credits(response, advanced=...)` | `1.0` per call | the price depends on the pages returned |
| `fetch_usage()` | `None` | the API can report the used credits of the key; return a `ProviderUsage(used, limit)` and `sync_quotas()` raises the count to it |

A price list that raises is logged and counted as 0; it never fails a call.

Prices may be fractions. The relay counts in whole millionths of a credit, so sums and the
quota check are exact: ten calls at `0.1` use up a quota of `1` on the tenth call. A price
with more than six decimals is rounded up to the next millionth (`8/7` counts as
`1.142858`), so the count never falls short of what was spent. A price that is negative or
not a number counts as 0.

## Extract-only providers

The package itself gets no new extraction providers: `extract` is frozen (see
[PROVIDERS.md](PROVIDERS.md#page-extraction)). In your own code, Jina Reader, Firecrawl or a
self-hosted Crawl4AI can be added as providers that only implement `extract()`. Give them a `search()` that raises `UnsupportedOperationError`;
the relay then uses them for `extract` and falls through them for `search`.

When fetching pages yourself (Crawl4AI, Playwright), validate the target before the
request: resolve the host and reject loopback, private, link-local and cloud metadata
addresses, and limit response size and redirects. See SECURITY.md (T10).

If one `extract()` call sends several requests at once, as Tavily's batches do, check
`self._time_left()` (seconds left in the relay call's `time_budget`, `None` without one)
and return the finished part shortly before it runs out. The relay cancels the call at the
deadline, and work finished by then would be lost although it is paid for. Put the error of
the failed part into `ExtractResponse.batch_error`, so that an exhausted quota still pauses
the provider.

## Design rules

* Keep the result contract small: put nothing provider-specific into `SearchResult`
  without adding it to the model and all docs.
* Raise the most specific exception: the relay's retry, fallback and cooldown
  behaviour depends on it.
* No new runtime dependencies without a strong reason; `httpx` is enough for REST APIs.
