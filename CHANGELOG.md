# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.4.0] - 2026-11-15

SeekRelay stays a search layer: this release adds a provider, counts credits and keeps the
cache across restarts. `extract` is frozen as it is (Tavily only).

### Added
- `ExaProvider` (`EXA_API_KEY`): search by meaning over Exa's own index. Snippets come from
  Exa's highlights, which the search price includes; full page text is never requested.
  Domain filters are native (subdomains included) and checked again on the client side.
- Monthly quotas: `SeekRelay(quotas={"tavily": 1000})` or `SEEKRELAY_QUOTA_<NAME>`. The relay
  counts what each successful call costs in the provider's units (Tavily: 1 or 2 credits per
  search, 1 per 5 extracted pages; Brave and Exa: 1 per request; SearXNG: free). At 80% it
  sends the new `quota_low` event (warning) once per period; at 100% it skips the provider
  until the period ends (`quota_stop=False` only warns). `quota_reset_day` /
  `SEEKRELAY_QUOTA_RESET_DAY` sets the day the periods start (00:00 UTC).
- `await relay.sync_quotas()` raises the count to what providers that report usage say was
  spent (Tavily, `GET /usage`); a lower number is ignored because Tavily's lags behind.
  `SearchProvider.fetch_usage()`,
  `search_credits()` and `extract_credits()` let custom providers do the same.
- `cache_path` / `SEEKRELAY_CACHE_PATH`: a SQLite file (standard library, no new dependency)
  for the search cache and the quota counts, shared by processes and kept across restarts.
  It is created with permissions `0600`, used from a worker thread, and a file that cannot be
  used is reported once while the relay goes on without it.
- `ProviderStats.credits_used`; `ProviderStatus.quota`, `quota_used`, `quota_left` and
  `quota_resets_at`; `RelayEvent.credits` and `quota`. `seekrelay providers` shows the quota.
- `SearchResponse.from_dict()`, `SearchResult.from_dict()` and `ProviderAttempt.from_dict()`.
- `SEEKRELAY_FALLBACK_ON_EMPTY` for the existing `fallback_on_empty`.

### Changed
- The default provider order is `tavily,brave,exa,searxng`; Exa takes part only with a key.
- A base URL that carries an API key (Tavily, Brave, Exa) must use `https`; plain `http` is
  accepted only for `localhost`, `127.x.x.x` and `::1`. A SearXNG `Authorization` header sent
  over plain `http` to another host is logged at `WARNING`.

### Fixed
- `from_env()` checks every setting before it opens an HTTP client, and closes the providers
  it built if the relay cannot be created.
- `RetryPolicy` with thousands of attempts no longer ends in `OverflowError`.

## [0.3.0] - 2026-11-10

### Added
- `SeekRelay(on_event=...)`: a plain function receives a `RelayEvent` at each step of a call
  (`served`, `retry`, `failure`, `cooldown`, `fallback`, `all_failed`, `blocked`,
  `limit_exceeded`, `provider_down`, `provider_up`) with a `severity` of `info`, `warning`
  or `alert`. Events hold no query, URLs, keys or provider text, and the relay keeps none of
  them. `provider_down` comes once per outage, after a cooldown or 3 failed calls in a row.
  See `docs/MONITORING.md`.
- `relay.stats()` (counters since the start) and `relay.status()` (each provider `up` or
  `down` right now). Their size does not depend on traffic: 100,000 searches left memory
  where it was.
- `max_requests_per_minute` / `SEEKRELAY_MAX_REQUESTS_PER_MINUTE`: over the limit a call
  raises the new `LimitExceededError` (with `retry_after`) at once and sends nothing. Off by
  default; cache hits are free.
- `max_concurrency` on every provider / `SEEKRELAY_MAX_CONCURRENCY`: at most 8 requests in
  flight to one provider by default; the rest wait for a slot.
- `cache_max_bytes` / `SEEKRELAY_CACHE_MAX_MB`: the cache is also limited by estimated size,
  64 MiB by default. `TTLCache` takes `max_bytes` and `sizeof`.
- `search(..., time_budget=...)` and `extract(..., time_budget=...)` set the budget for one
  call; `None` lifts it for that call.
- `ProviderTimeoutError` and `TimeBudgetExceededError`, both `ProviderUnavailableError`
  subclasses, and `ExtractResponse.batch_error`.
- Examples: `telegram_alerts.py`, `hourly_summary.py`, `events_to_jsonl.py`.

### Changed
- `time_budget` / `SEEKRELAY_TIME_BUDGET` default to 30 seconds instead of no limit. Pass
  `time_budget=None` or set `SEEKRELAY_TIME_BUDGET=0` for the old behaviour. An empty
  `SEEKRELAY_TIME_BUDGET=`, as in the old `.env.example`, now means the default too.
- A request that runs out of `timeout` is no longer retried: the relay goes to the next
  provider at once (`ProviderTimeoutError`). With a 20 s timeout, two attempts used up the
  whole budget before the backup could answer.
- A provider cancelled because the time budget ran out is recorded as
  `TimeBudgetExceededError` instead of `ProviderUnavailableError`.
- `extract` takes at most 100 URLs per call (`ValueError` in the relay,
  `InvalidRequestError` from `TavilyProvider`).
- `to_llm_context()` says when the answer comes from a backup provider.
- `examples/agent_tool.py` no longer passes the provider's error text to the model.

### Fixed
- An exhausted quota in some batches of an `extract` did not pause Tavily, so each later call
  paid for a failed round trip.
- When the time budget ran out during an `extract`, batches already finished, and paid for,
  were lost with the call. Tavily now returns them just before the deadline.

## [0.2.1] - 2026-10-31

### Changed
- `timeout` and `SEEKRELAY_TIMEOUT` limit one request from sending it to the last byte of the
  response, not each network read.
- `extract` refuses URLs with a user name or password, and URLs whose host is local, private or
  read differently by different parsers.
- `-v` no longer shows log lines from `httpx` and `httpcore`.
- A response from the cache has `latency_ms=0` instead of repeating the first call.

### Security
- A provider response is limited to 32 MiB after decompression. A gzip body of 467 KB took
  970 MiB of memory in 0.2.0 and 159 MiB now; the relay moves on to the next provider.
- A body sent a byte at a time can no longer outlive the timeout.
- A `Retry-After` longer than an hour keeps a provider out for an hour at most. The value `10^9`
  switched it off for 32 years.
- With `-v`, search queries and a password in a SearXNG URL no longer reach stderr.
- Errors about a bad URL or domain filter no longer repeat the value, which may hold a token.

## [0.2.0] - 2026-10-31

### Added
- `SeekRelay(time_budget=...)` / `SEEKRELAY_TIME_BUDGET`: an upper bound for one
  `search` or `extract` call across all providers, retries and back-off. Without it a call
  could take about two minutes with the default settings when every provider is slow.
- `docs/LIVE_CHECK.md`: results of live runs against a self-hosted SearXNG and Tavily,
  compared with the assumptions in the code.
- `PIIGuard` detects Ukrainian tax numbers (`detect_tax_ids`) and secrets (`detect_secrets`).
  Both are on by default, and a guard built to switch off the older detectors keeps them on.
- `NoProviderConfiguredError`, a `ConfigurationError` for "no provider has credentials".
- Release workflow: a version tag builds the package, tests the wheel and publishes to PyPI
  through Trusted Publishing.
- `.env.example` in the source distribution.

### Changed
- `./.env` is no longer read automatically: name the file with `--env-file .env` or
  `env_file=...`. If you kept queries on a self-hosted SearXNG through `./.env` and export
  another provider's key, queries now go to that provider until you name the file.
- `PIIGuard.scan()` and `check()` undo percent-encoding as `scan_url()` does.
- Library log records at `WARNING` name the provider and the error class. The provider's
  text moved to `DEBUG`; it is still in `attempts`.
- `to_llm_context()`: URLs are percent-encoded with internationalised hosts in punycode,
  attributes are limited to 1000 characters, and the provider answer sits on its own lines.
- `is_http_url()` applies `MAX_URL_LENGTH`, so longer URLs from providers are dropped.
- The README installs from PyPI, and its links are absolute so they work on the PyPI page.
- Tracebacks of unexpected provider errors moved from `ERROR` to `DEBUG`.
- Text format: page content from `extract` is indented by three spaces.
- Tavily: every search now sends `include_published_date`, because Tavily otherwise returns
  dates only for news and `published_at` stayed empty for web results.
- The docs no longer say that Tavily blocks queries with personal data: it accepted a query
  with an e-mail address in the live check.
- `docs/DEPLOY_SEARXNG.md` and `.env.example` recommend
  `SEARXNG_ENGINES=brave,bing,duckduckgo,yahoo`, which answered a burst of 12 searches in
  the live check, and explain how to check engines from your own server.
- A `RateLimitError` whose `retry_after` is longer than `RetryPolicy.max_delay` now also
  puts the provider into cooldown for `retry_after` seconds (it already fell back without
  waiting), so later calls do not hit a provider that asked to be left alone.
- Project renamed to SeekRelay: distribution, import package and CLI are now `seekrelay`,
  environment variables use the `SEEKRELAY_` prefix (was `SEARCH_GATEWAY_`), the library
  logger is `seekrelay` and the default User-Agent is `seekrelay/<version>`.
- `SearchGateway` is now `SeekRelay`, `SearchGatewayError` is `SeekRelayError`,
  `build_gateway_from_env` is `build_relay_from_env`, and the `gateway` module is
  `relay`.

### Fixed
- Tavily: `TAVILY_COUNTRY_NAMES` covered 47 of the 166 countries the API accepts, so
  `country="ru"`, `"br"`, `"cn"` and most others were silently skipped. The table is now
  complete.
- Brave: with several `include_domains` the query carried no `site:` operator, so 20 general
  results were filtered locally and often almost nothing survived. Domains are now sent as
  `site:a OR site:b`. If they exceed Brave's query limits, the operators are left out
  rather than failing the search. Not yet tried on the Search API itself.
- SearXNG: `engines` / `SEARXNG_ENGINES` did not restrict the engines, because the
  provider also sent `categories=general` and SearXNG adds every engine of a requested
  category to an explicit engine list. Web searches with pinned engines now send only
  `engines`; news searches keep `categories=news`.
- SearXNG: when a search returned nothing because the upstream engines were suspended or
  behind a CAPTCHA (SearXNG keeps them out for 3 to 60 minutes), the provider raised a
  retryable `ProviderUnavailableError`. Every search during the suspension lost 1.7-2.9 s
  before falling back (measured live). It now raises `RateLimitError(retry_after=180)`:
  no retry, and the relay skips the instance for 180 s.
- SearXNG: `language` values with a region or script subtag (`en-us`, `pt-br` with a
  country, `zh-hans`) were sent as codes SearXNG rejects with HTTP 400, which stopped the
  search without falling back. The provider now always sends `xx` or `xx-YY`.
- The README setup (`cp .env.example .env`) did not work as written: nothing read `.env`.
  `SeekRelay.from_env(env_file=...)` reads a file in code. `--env-file` does the same on the
  command line, and `read_env_file` now also handles a UTF-8 BOM and `KEY= # note`.
- Internationalised domains (`работа.рф`) in `include_domains` / `exclude_domains` raised
  `ValueError`. They are now converted to punycode, and domain filters and URL
  de-duplication treat the Unicode and punycode spellings of a host as the same host.
- `SEEKRELAY_MAX_ATTEMPTS` with hundreds of digits ended in a traceback instead of a
  configuration error.
- A title outside the stdout encoding lost the results and reported a usage error. Unknown
  characters are now escaped, and `--format json` stays valid.
- `--format json` could print `NaN` and `Infinity`, which are not JSON. Scores that are not
  finite are now `null`.
- The note about `./.env` appeared after errors that have nothing to do with the file.
- `PIIGuard` read date ranges, lists of numbers, IMEI numbers and 14-digit timestamps as payment
  cards: a date range `2024-01-01 2024-12-31` was blocked about one time in five. A card now
  needs a card layout and a prefix that fits its length. `logo@2x.png` and `git@github.com:`
  no longer count as addresses.

### Security
- A `.env` in the working directory could redirect queries or switch the PII guard off in a
  repository you had just cloned. See Changed above. In a named file, a line that `grep` and
  the shell see as a comment can no longer carry settings, names with invisible characters
  have no effect, a file over 1 MiB is refused, and a real variable under either Brave name
  beats the file.
- Hostile input could stall the event loop: a long URL in the PII guard (10 s for 80,000
  characters), a long digit run, `<` in Brave text, and combining marks on Python builds
  without the CVE-2026-3276 fix. URLs are limited to 8000 characters, the guard is linear and
  yields between URLs, and rendering no longer normalises text.
- Control characters from web pages and providers reached the terminal, including through
  argparse errors. Everything the CLI prints is filtered, one result can no longer pose as
  another result, a header or a log line, and `--format json` stays lossless through escapes.
- `to_llm_context()` passed invisible text and lookalike brackets to the model: Unicode tags,
  zero-width and bidi controls, fullwidth brackets. They are now removed or neutralised. The
  rendered URL is the one the domain filters checked, and hidden characters no longer get a
  URL past `exclude_domains`.
- Domain filters could be passed with a percent-encoded host, a backslash, a line break or a
  trailing dot, because URL parsers read such hosts differently. A URL with an ambiguous host
  now passes no filter, and Tavily results are filtered like those of the other providers.
- `PIIGuard` gaps closed: Unicode and bracketed e-mail addresses, cards with dots, slashes or
  underscores and the PROSTIR range, dashed and unusually grouped IBANs, base64, up to three
  rounds of percent-encoding, invisible characters, fullwidth digits, and domain filters.

## [0.1.0] - 2026-10-28

### Added
- `SearchGateway`: one async API over an ordered list of providers with fallback,
  per-provider retries with exponential back-off, `Retry-After` handling, cooldown after
  auth/quota errors, TTL cache, URL de-duplication and a blocking `*_sync` API.
- Providers: `TavilyProvider` (search + extract), `BraveProvider` (web + news search),
  `SearXNGProvider` (self-hosted metasearch).
- Normalised model: `SearchQuery`, `SearchResponse`, `SearchResult`, `ExtractResponse`
  with `to_dict()` and prompt-safe `to_llm_context()`.
- `PIIGuard` that blocks queries and URLs with e-mail addresses, payment card numbers
  (Luhn) and IBANs (mod-97) before they leave the process.
- Exception hierarchy with `retryable` / `fallback` semantics.
- Environment-based configuration and `.env` reader without extra dependencies.
- `search-gateway` CLI (`search`, `extract`, `providers`; text / JSON / LLM output).
- Docker Compose setup for a private SearXNG instance.
- Test suite (no network), CI workflow, technical documentation.
