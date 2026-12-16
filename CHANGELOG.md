# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.5.0] - 2026-12-17

The own page extractor, complete. Coming from 0.4.1, read this entry together with
[0.5.0a1](#050a1---2026-12-14): everything listed there under "Not yet in this pre-release"
is done here. `pip install "seekrelay[extract]"` installs provider `local`; without the extra
the package behaves as 0.4.1 did, apart from the masking and the `to_llm_context()` changes
below.

### Changed
- Personal data in returned pages and search results is masked by default, for every
  provider: e-mail addresses, card numbers, IBANs, secrets, Ukrainian tax numbers and phone
  numbers become `[EMAIL]`, `[CARD]`, `[IBAN]`, `[SECRET]`, `[TAX_ID]`, `[PHONE]` in pages
  (`content`, `title`, `description`, `outline`) and results (`title`, `snippet`,
  `raw_content`, `answer`). `SEEKRELAY_ALLOW_PII=true` (`SeekRelay(allow_pii=True)`) returns
  the text as it is, as 0.4.1 did. `PIIGuard.redact(text)` masks any text the same way.
  Numbers that only look like a phone or a card stay: inside web addresses, ISBNs and ISSNs,
  lists of short groups, cards in groups shorter than four digits (the query guard still
  reads those as cards).

### Added
- `to_llm_context()` rewrites markdown images and links, for pages from any provider and for
  search results: an image becomes `[image: alt]` (its address goes), and a link becomes
  `text (url)` with the URL percent-encoded.
  Markdown left after that is broken up (`![` -> `! [`, `](` -> `] (`). `SEEKRELAY_LLM_IMAGES`
  (`false`) and `SEEKRELAY_LLM_LINKS` (`rewrite`, `text`, `keep`), also
  `SeekRelay(llm_images=, llm_links=)`, `to_llm_context(images=, links=)` and the CLI flags
  `--llm-images` and `--llm-links`. With `text`, `mailto:` and `tel:` links keep their address.
- robots.txt for provider `local`, on by default (`SEEKRELAY_RESPECT_ROBOTS`,
  `LocalProvider(respect_robots=)`), as RFC 9309 describes: the file is fetched through the
  same guarded fetcher as the pages (at most 500 KiB), the group for `seekrelay` or else `*`
  applies, the longest rule wins and `Allow` wins a tie, `*` and a final `$` work. Every
  redirect of a page is checked against its own site's file. A 4xx answer means no file;
  429, 5xx, a timeout, a network or TLS error or redirect trouble refuse the URL with
  `robots_unreachable`. Answers are kept per site for an hour (a failure for 60 seconds), for
  at most 256 sites. Refused URLs never go to Tavily.
- Page header for `local` (`SEEKRELAY_EXTRACT_OUTLINE`, on by default): the markdown starts
  with the title, the page's description and a table of contents of the main text's headings,
  then `---` and the text. `SEEKRELAY_EXTRACT_OUTLINE_DEPTH` sets the deepest level (`1`-`6`,
  default `auto`: every level the page has).
- Links and images on request for `local`: `SEEKRELAY_EXTRACT_LINKS=true` keeps links as
  `[text](url)`, `SEEKRELAY_EXTRACT_IMAGES=true` keeps images as `![alt](src)`, with absolute
  addresses. Off by default: a page is its text. Links to `javascript:`, `data:`, `file:` and
  other non-web addresses keep only their text, and such images are left out, unless
  `SEEKRELAY_EXTRACT_UNSAFE_URLS=true`.
- `ExtractedPage.description`, `ExtractedPage.outline` (every heading as `(level, text)`) and
  `ExtractedPage.signals`: what the site says about the use of the page, as stated
  (`robots.txt` result, `X-Robots-Tag`, `<meta name="robots">`, TDMRep header and tags).
- `docs/EXTRACTION.md`: what a page contains, what is removed for safety and why, every
  setting, robots.txt, safe fetching, failure codes and the fallback to Tavily. `docs/` and the
  README now describe provider `local`.
- Tests for hostile servers and hostile robots.txt files, and tests over real sockets on the
  loopback interface: the address guard, the TLS name check, redirects, size and time limits,
  and provider `local` from download to masked text.
- `docs/LIVE_CHECK.md`: `local` and Tavily compared on 20 public pages.

### Fixed
- The phone rule of `PIIGuard(detect_phones=True)` found no number followed by a full stop
  (`call +380 44 123 4567.`); a dot with more after it (a version) still ends the match.

## [0.5.0a1] - 2026-12-14

A pre-release of the own page extractor. `pip install seekrelay` keeps installing 0.4.1;
this version needs `pip install --pre "seekrelay[extract]"`.

### Not yet in this pre-release
- robots.txt is not read yet: provider `local` fetches a page whatever the site's
  robots.txt says. Planned for 0.5.0, respected by default.
- The documentation in `docs/` and the README still describe 0.4.1; this entry and
  `.env.example` describe the new settings.
- Images and links in page text are not cleaned up for prompts yet.

### Added
- Provider `local`: fetches and extracts pages in this process, with no key, no cost and
  no third party. It needs the new optional extra `extract` (trafilatura); without the
  extra it is skipped like a provider without a key. It cannot search.
  - Every connection is checked where the socket is opened: public addresses and allowed
    ports only, so a DNS answer that changes between check and connect cannot reach a
    private address. Redirects are followed one by one (at most 5), and every hop passes
    the same checks.
  - No proxies from the environment, no cookies, no credentials. Only gzip and deflate are
    accepted and unpacked with a hard size limit. One time limit covers the download with
    its redirects.
  - Elements hidden from readers (`hidden`, `aria-hidden`, inline `display:none` and
    `visibility:hidden`, closed dialogs, `noscript`, `template`, scripts, styles) are
    removed before extraction. The body is decoded strictly or fails with `bad_encoding`.
    Parsing runs in a separate thread under a time limit.
  - A URL that fails is listed in `failed` with a short code (`http_403`, `timeout`,
    `not_html`, `blocked_address`, `interstitial`, `empty` and others); the call itself
    fails only on a bad request. Messages carry the code, never the URL.
  - A 429 answer with a `Retry-After` of at most 5 seconds is waited out once.
- Per-URL fallback in `extract`: a URL that `local` could not fetch goes on to the next
  provider that can extract (Tavily) for the codes in `SEEKRELAY_EXTRACT_FALLBACK`. Default:
  `http_401`, `http_403`, `http_429`, `http_5xx`, `timeout`, `not_html`, `too_large`,
  `bad_encoding`, `bad_redirect`, `empty`, `interstitial`, `extract_timeout`,
  `extract_error`. `none` turns it off, `default,tls_error` extends the list. `blocked_*` and
  `robots_*` are never handed on; naming them is a configuration error. The answers come
  back as one response in the order of the URLs, and credits are counted only for the URLs
  each provider was sent.
- Settings for `local`: `SEEKRELAY_FETCH_MAX_MB` (default 4), `SEEKRELAY_FETCH_PORTS`
  (default `80,443`), `SEEKRELAY_FETCH_RETRY_429` (default 5 seconds, `0` turns the retry
  off, at most 60) and `SEEKRELAY_EXTRACT_FALLBACK`. The download time limit is
  `SEEKRELAY_TIMEOUT`, and the downloads in flight are `SEEKRELAY_MAX_CONCURRENCY`.
- `extract(..., format="markdown" | "text")` and the same for `extract_sync` and Tavily.
- `ExtractedPage`: `final_url`, `title`, `published_at`, `fetched_at`, `truncated` (always
  false for now) and `content_sha256`. `ExtractResponse.providers` lists every provider
  that returned pages; `provider` is the first of them.
- `SearchProvider.supports_search` and `SearchProvider.forwards()`.
- CLI: `seekrelay extract` names each page's provider when the answer is mixed.

### Changed
- The default order is `local,tavily,brave,exa,searxng`. With the extra installed, `local`
  is tried first for `extract`; `search` passes over providers that cannot search. A relay
  with no provider that can search raises `ConfigurationError` from `search`.
- `.env.example` lists `local` first and documents its settings.
- `ExtractResponse.to_llm_context()` adds its backup note also when the pages come from
  more than one provider.

## [0.4.1] - 2026-12-03

A release of fixes: no setting changes its meaning.

### Fixed
- Quotas with fractional prices are exact. Prices and quotas are counted in whole millionths
  of a credit, so ten calls at `0.1` use up a quota of `1` on the tenth call; 0.4.0 let an
  eleventh through, and after a restart it could read the count back as just under the
  quota. A price with more than six decimals is rounded up, whatever `decimal` context the
  application sets. The built-in prices are whole numbers and were not affected.
- CLI: output that cannot be written (a closed pipe, a full disk, a closed standard output)
  ends with the new exit code `4`. Before, it ended with "Exception ignored" and code 120,
  as a usage error with code 2, or with code 0 for `--help` and `--version`. A reader that
  goes away, as `| head` does, gets no message.
- CLI: with standard error closed, error messages no longer end up in standard output.
- A proxy variable that httpx cannot use (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, in
  either case) raises `ConfigurationError`, also a `ValueError`, whose message names the
  variables but not the proxy URL. The CLI exits with code 2. Before: a traceback with
  code 1, or a message with the proxy's user name and host.
- CLI: `--raw --format llm` shows the page text, up to 1500 characters a result, instead of
  the snippet.
- CLI: text without a space near the limit (Chinese, Japanese, a long URL) is cut at a
  character and ends with `[...]`, instead of turning into `[...]` alone.
- `SearchQuery(include_domains=[None])` and `SearchQuery(language=5)` raised
  `AttributeError`; they raise `QueryTypeError` now. Code that caught `AttributeError` there
  must catch `TypeError` or `SeekRelayError` instead.
- A false value of the wrong type (`language=0`, `country=[]`, `language=False`) raises
  `QueryTypeError` instead of being read as "not given"; `time_range=0` raises
  `InvalidQueryError`. `None` and `""` still mean "not given".
- The errors of `SearchQuery` no longer repeat the refused value (a bad language, country,
  topic, depth, time range or domain, also one that `urlsplit` refuses; domains both included
  and excluded are counted, not named),
  and neither they nor the proxy error keep Python's own error, which repeats it, as
  `__context__`. A wrong value may be personal data, and the message ends up in logs.
- The errors for a bad setting (a number such as `SEEKRELAY_COOLDOWN`, a switch such as
  `SEEKRELAY_PII_GUARD` or `TAVILY_INCLUDE_ANSWER`) no longer repeat its value, and the
  number errors no longer keep Python's own error, which repeats it, as `__cause__`: a key
  typed into the wrong variable ended up in logs. They name the variable and what it takes;
  a whole number that is too large for a float now says so instead of "must be a number".
  `SEEKRELAY_CACHE_MAX_MB` too large to count in bytes is a `ConfigurationError` (exit code
  2) instead of an `OverflowError` with a traceback.
- CLI: the errors for `--depth`, `--topic`, `--time-range` and `-n`, and for the words of a
  query left without quotes, leave the words out; for the latter the error says to put the
  query in quotes. `--help` lists the same choices.
- CLI: when standard error cannot be written either (a full disk for both streams), the
  exit code stays `4`, or the command's own code when only standard error fails, instead of
  120 from Python's flush at exit.
- A process that has been running while another one sharing the cache file used a quota up
  now stops too: the relay reads the count from the file before each call to a provider
  with a quota, within the call's `time_budget`. Before, it made one more call and learned of
  it on its own next write.
- A call whose credits were written just after a new quota period began no longer puts the
  old period back in the file, which dropped what the new period had counted so far, and no
  longer adds its credits to the new period's count.
- `sync_quotas()` no longer takes a number that arrives after a new quota period began as
  the new period's count: it may be the old period's. It is still returned.
- `aclose()` closes the cache file for good. Before, a read or write still running in a
  thread when it was called (a cancelled call, or the read of a quota that the time budget
  gave up on) opened the file again. `clear_cache()` still empties the file after `aclose()`.
- Processes that open a new cache file at the same moment all use it. Switching the file to
  WAL mode does not wait for the lock in SQLite, so about half of 16 such processes went on
  without the cache and with their quota counted in memory only; the switch is now tried
  again for up to 2 seconds.

### Added
- `InvalidQueryError` (a `SeekRelayError` and a `ValueError`) and `QueryTypeError` (a
  `SeekRelayError` and a `TypeError`) for the arguments `SearchQuery` refuses, so one
  `except SeekRelayError` covers them. Existing `except ValueError` and `except TypeError`
  still catch them.
- `seekrelay providers` prints a `skipped: <name> (<VARIABLE> is not set)` line for each
  provider left out for lack of credentials, never a value. When every provider named in
  `SEEKRELAY_PROVIDERS` or `--providers` is skipped, the error lists them with the variables
  they need.
- A `WARNING` when processes sharing the cache file count a quota from different days
  (`quota_reset_day`). That is not supported: each one starts the count over whenever the
  other writes, as in 0.4.0.

### Changed
- A provider named in `SEEKRELAY_PROVIDERS` or `order` that is skipped for lack of
  credentials is logged at `WARNING` with the variable it needs; one from the default order
  stays at `INFO`.
- `--env-file ""` is a usage error (exit code 2) instead of reading nothing.
- A quota above 10^12 credits (`MAX_QUOTA`) is refused: `SeekRelay(quotas=...)` raises
  `ValueError`, and `SEEKRELAY_QUOTA_*` a `ConfigurationError` that names the variable (CLI
  exit code 2).
- The SQLite file gets a `used_micro` column the first time 0.4.1 opens it. 0.4.0 can
  still use the same file, and neither loses what the other counted. What 0.4.0 adds keeps
  the precision of its float count, which at billions of credits no longer holds every
  millionth.
- `deploy/searxng`: the image is pinned by version and digest, the settings folder is
  mounted read-only, and the container runs without Linux capabilities and with
  `no-new-privileges`. An empty settings folder is not supported.
- Docs: what `time_budget` covers (the providers' part of a call, not the cache lookup or the
  counting of credits after an answer) and what it does not stop (`on_event` handlers; an
  empty answer kept by `fallback_on_empty` is returned instead of the error).
- Docs: Exa prices by search type and number of results, with the advice to lower
  `SEEKRELAY_QUOTA_EXA` above 10 results (it counts requests); a relative
  `SEEKRELAY_CACHE_PATH` counts from the current directory; the exceptions of reading an
  `env_file`; calling a provider object directly skips the PII guard.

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
