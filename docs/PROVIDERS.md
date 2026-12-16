# Providers

How each provider maps the common `SearchQuery`, what it returns and where it falls
short. Pricing notes reflect the providers' public pages in October and November 2026 and
change often; check the official pages before budgeting.

Every base URL that an API key is sent to must use `https`; plain `http` is accepted only for
`localhost`, `127.x.x.x` and `::1` (a local proxy or a test server). The relay counts what each
successful call costs in the provider's own units, for `stats()` and for monthly quotas
([MONITORING.md](MONITORING.md#credits-and-monthly-quotas)); the prices it uses are listed
under each provider.

## Common model

| `SearchQuery` field | Meaning |
|---|---|
| `text` | 1-400 characters, whitespace normalised |
| `max_results` | 1-20 |
| `depth` | `basic` / `advanced` (only Tavily distinguishes them) |
| `topic` | `general` / `news` |
| `time_range` | `day` / `week` / `month` / `year` |
| `include_domains`, `exclude_domains` | Bare domains; subdomains match (`dou.ua` matches `jobs.dou.ua`). Internationalised domains are stored as punycode (`работа.рф` -> `xn--80aac6chp.xn--p1ai`) and match result URLs in either spelling |
| `language` | ISO 639-1 (`en`, `uk`, `ru`, ...) |
| `country` | ISO 3166-1 alpha-2 (`ua`, `kz`, `de`, ...) |
| `include_raw_content` | Full page text in results (Tavily only; the others ignore it) |

---

## Tavily

* Endpoints: `POST https://api.tavily.com/search`, `POST https://api.tavily.com/extract`,
  `GET https://api.tavily.com/usage` (only for `sync_quotas()`)
* Auth: `Authorization: Bearer tvly-...`
* Docs: <https://docs.tavily.com/documentation/api-reference>

### Parameter mapping

| SearchQuery | Tavily `/search` body |
|---|---|
| `text` | `query` |
| `depth` | `search_depth` (`basic` = 1 credit, `advanced` = 2 credits) |
| `max_results` | `max_results`. An upper bound: in the live check Tavily returned 2-5 results for 5 and 11 for 20, and the number varied between identical requests |
| `topic` | `topic` (`general` / `news`) |
| `time_range` | `time_range` |
| `include_domains` / `exclude_domains` | same names (native, up to 300 / 150 domains) |
| `language` | `language` |
| `country` | `country` as a lower-case English name via `TAVILY_COUNTRY_NAMES` (`ua` -> `ukraine`); only sent with `topic=general`; unknown codes are skipped |
| `include_raw_content` | `include_raw_content: "markdown"` |
| (always) | `include_published_date: true` (a beta parameter), because Tavily otherwise sends dates only for news; `published_at` stays empty when Tavily has no date |
| provider option `include_answer=True` | `include_answer: "basic"` |

`/extract`: URLs are de-duplicated, at most 100 per call, and sent in batches of 20 (the
documented maximum), concurrently; `extract_depth` is `basic` or `advanced`
(`advanced=True`), format `markdown`. Successful pages and `failed_results` are merged. If
some batches fail, the successful ones are kept and the URLs of failed batches are reported
in `failed` (so a retry never pays for the same pages twice); the error of the failed
batches is in `batch_error`, and an exhausted quota there still pauses the provider. Only
when every batch fails is the error raised for the relay to retry or fall back. With a time
budget, batches still running 50 ms before it runs out are cancelled and reported in
`failed`, so the finished ones are not lost with the call.

### Status codes

| Code | Meaning | Exception |
|---|---|---|
| 400 | invalid request (may also be a query refused on purpose) | `InvalidRequestError` |
| 401 | missing / invalid key | `AuthenticationError` |
| 422 | validation error (`detail` list) | `InvalidRequestError` |
| 429 | rate limit, `Retry-After` header | `RateLimitError` |
| 432 | key or plan limit exceeded | `QuotaExceededError` |
| 433 | pay-as-you-go limit exceeded | `QuotaExceededError` |
| 434 | live-fetch capacity temporarily exceeded | `ProviderUnavailableError` |
| 5xx | server error | `ProviderUnavailableError` |

### Cost notes (October 2026)

* Free tier: 1,000 credits per month, no card; requests stop when credits run out
  (reset on the 1st of the month).
* Pay-as-you-go: $0.008 per credit. Basic search 1 credit, advanced 2; extract
  1 credit per 5 successful URLs (advanced 2); the Research endpoint (not used here)
  costs up to 250 credits per call.
* Owned by Nebius since 2026; the brand and API continue.
* Counted by the relay: search 1 credit (`advanced` 2); `extract` 1 credit per 5 pages
  returned (`advanced` 2), rounded up over the whole call, so a call split into batches may be
  counted a credit lower than billed. `GET /usage` reports the number for the key's billing
  period (the plan's numbers when the key has no limit of its own), but with a delay of at
  least minutes: `relay.sync_quotas()` uses it only to raise the relay's count.

### Strengths / limits

+ Search and extraction in one API, LLM-ready snippets, native domain filters.
- Most expensive per search of the three at volume. Extraction can struggle with
  JavaScript-heavy pages; content behind logins is not reachable.

---

## Brave Search

* Endpoints: `GET https://api.search.brave.com/res/v1/web/search`,
  `GET https://api.search.brave.com/res/v1/news/search`
* Auth: `X-Subscription-Token: <key>`
* Docs: <https://api-dashboard.search.brave.com/documentation>

### Parameter mapping

| SearchQuery | Brave query parameter |
|---|---|
| `text` | `q` (max 400 characters / 50 words including operators; longer -> `UnsupportedOperationError`, so the relay falls back) |
| `max_results` | `count` (20 when a domain filter is active, see below) |
| `topic=news` | `news/search` endpoint instead of `web/search` |
| `time_range` | `freshness`: `pd` / `pw` / `pm` / `py` |
| `country` | `country` (upper-case), only for codes in `BRAVE_COUNTRIES`; others (e.g. `ua`, `kz`) are skipped with a DEBUG log because Brave answers them with 422 |
| `language` | `search_lang`, only for Brave's own codes in `BRAVE_LANGUAGES`; aliases `ja`->`jp`, `zh`->`zh-hans`, `pt`->`pt-pt`, `no`->`nb`; others skipped |
| `include_domains` | `site:domain` appended to `q`; several are joined with `OR` |
| `exclude_domains` | `-site:domain` appended to `q` |
| provider option `safesearch` | `safesearch` (`off` / `moderate` / `strict`) |
| provider option `extra_snippets` | `extra_snippets=true`, joined into the snippet with ` … ` |
| (always, web) | `text_decorations=false`; remaining `<strong>` tags and entities are stripped anyway |

**Domain filtering.** Brave has no domain filter parameter, so `site:` operators do the
narrowing: `python site:a.com OR site:b.com`. If several include domains would exceed the
query limits, the operators are left out instead of failing the search. In every case
results are filtered strictly on the client side and the provider requests 20 results so
that enough survive. A filtered search can return fewer than `max_results`.

Brave documents `site:` and `OR` separately. The combination is confirmed on its web
search through SearXNG (28 of 28 results on the requested domains, see
[LIVE_CHECK.md](LIVE_CHECK.md)), but has not yet been tried on the Search API.

### Status codes

| Code | Exception |
|---|---|
| 401, 403 | `AuthenticationError` |
| 402 | `QuotaExceededError` |
| 422, 400 | `InvalidRequestError` |
| 429 with `error.code = QUOTA_LIMITED`, or the last window of `X-RateLimit-Remaining` at `0` | `QuotaExceededError` (plan exhausted -> cooldown) |
| other 429 | `RateLimitError` (`retry_after` from `Retry-After`, else the first value of `X-RateLimit-Reset`) |
| 5xx | `ProviderUnavailableError` |

### Cost notes (October 2026)

* $5 per 1,000 requests with $5 of free credit per month (the old perpetual free tier
  was retired in February 2026).
* Counted by the relay: 1 per request.
* Independent index (not derived from Google/Bing), SOC 2 Type II.

### Strengths / limits

+ Fast, own index, strong results in independent agentic-search benchmarks.
- No page extraction; snippets only. `extra_snippets` availability depends on plan.

---

## Exa

* Endpoint: `POST https://api.exa.ai/search`
* Auth: `x-api-key: <key>` (`EXA_API_KEY`)
* Docs: <https://exa.ai/docs/reference/search>

Exa searches its own index by meaning rather than by matching words, so it finds pages a
keyword engine misses ("companies that make X", "posts like this one"). SeekRelay uses it
for search only.

### Parameter mapping

| SearchQuery | Exa `/search` body |
|---|---|
| `text` | `query` |
| `max_results` | `numResults` |
| `include_domains` / `exclude_domains` | `includeDomains` / `excludeDomains`, each domain also as `*.domain` so that subdomains match as everywhere in SeekRelay; then the client-side filter |
| `topic=news` | `category: "news"` |
| `time_range` | `startPublishedDate`: now minus 1, 7, 30 or 365 days, UTC |
| `depth` | not sent: the `deep` search types cost about twice as much |
| `language`, `country`, `include_raw_content` | not sent (DEBUG log) |
| provider option `search_type` | `type`: `auto` (default), `fast`, `instant` or `lite` |
| provider option `highlights=True` | `contents.highlights` with `maxCharacters: 600`; the passages are joined into the snippet with ` … ` (a summary, when present, is used if there are none). The limit applies per passage: snippets of 240-1,280 characters came back in the live check |

The snippet is made of highlights, the short passages that match the query. Full page text
(`contents.text`, the `/contents` endpoint) is never requested: SeekRelay is a search layer.
`publishedDate` is Exa's estimate of the creation date.

### Status codes

| Code | Exception |
|---|---|
| 401, 403 | `AuthenticationError` |
| 402 | `QuotaExceededError` (credits or a spending budget used up) |
| 400, 422 | `InvalidRequestError` (e.g. a filter the category does not support) |
| 429 | `RateLimitError` (`Retry-After`) |
| 5xx | `ProviderUnavailableError` |

### Cost notes (December 2026)

Prices from Exa's pricing page, checked on 2026-12-03:

| `search_type` | Up to 10 results | 20 results |
|---|---|---|
| `auto` (default), `fast` | $0.007 | $0.017 |
| `lite`, `instant` | $0.004 | $0.014 |

* Each result above 10 costs $0.001. Highlights are included in the search price.
* Free tier: $10 of credits on sign-up and $10 again on the 1st of every month.
* The relay counts **1 per request**, whatever the type and `max_results`, so
  `SEEKRELAY_QUOTA_EXA` is a number of requests, not dollars. With `auto` and up to 10
  results, $10 lasts about 1,400 requests (`SEEKRELAY_QUOTA_EXA=1400`). Asking for more
  results costs more per request, so lower the quota: at 20 results $10 lasts about 588.
* Measured on 2026-12-03 through the `costDollars` field of Exa's answer, with highlights
  (the default): $0.007 for 10 results and $0.017 for 20. That field is Exa's estimate, not
  a record of the charge; the dashboard shows what was billed.

### Strengths / limits

+ Finds by meaning; strong for research, companies and "more like this".
- No language or country filter. Results for exact phrases, codes and fresh news can be
  weaker than a keyword engine's.

---

## SearXNG (self-hosted)

* Endpoint: `GET {base_url}/search?format=json`
* Auth: none by default; optional custom headers (`SEARXNG_AUTH_HEADER`) for a reverse
  proxy
* Docs: <https://docs.searxng.org/dev/search_api.html>
* Deployment: [DEPLOY_SEARXNG.md](DEPLOY_SEARXNG.md)

### Parameter mapping

| SearchQuery | SearXNG parameter |
|---|---|
| `text` | `q` |
| `include_domains` | `site:a OR site:b` appended to `q` (honoured by most engines) + client-side filter |
| `exclude_domains` | client-side filter only |
| `topic` | `categories=general` / `categories=news`; with pinned engines, web search sends only `engines` (see below) |
| `time_range` | `time_range` (only engines that support it apply it) |
| `language` (+ `country`) | `language=uk` or `language=uk-UA`. SearXNG accepts only `xx` / `xx-YY` (anything else is HTTP 400), so a two-letter region in `language` wins over `country` (`en-gb` -> `en-GB`) and other subtags are dropped (`zh-hans` -> `zh`) |
| `max_results` | client-side slice of page 1 |
| provider option `engines` | `engines=duckduckgo,brave,...` for web search, sent without `categories`: SearXNG adds every engine of a requested category to an explicit engine list, so the pin would not restrict anything. News searches keep `categories=news` and the instance's news engines |
| provider option `safesearch` | `safesearch=0/1/2` |

Results keep `source_engines` (which upstream engines returned the URL) and SearXNG's
`score`.

### Behaviour worth knowing

* **JSON must be enabled.** Without `json` in `search.formats` the instance answers
  403; the provider raises `AuthenticationError` with a hint.
* **Upstream blocking.** Google and others rate-limit or CAPTCHA metasearch servers, and
  SearXNG then suspends those engines for 180 s ("too many requests", "access denied") up
  to 3600 s (CAPTCHA). If a search returns nothing *and* `unresponsive_engines` is
  non-empty, the provider raises an error so the relay falls back instead of returning a
  misleading empty list:
  * every unresponsive engine is suspended, rate-limited or behind a CAPTCHA (crashed
    engines next to them count too): `RateLimitError` with `retry_after=180`. The relay
    does not retry and skips the instance for 180 s, instead of losing 1.7-2.9 s on every
    call during the suspension (measured in [LIVE_CHECK.md](LIVE_CHECK.md));
  * otherwise (timeouts, other errors): `ProviderUnavailableError`, retried as usual.

  Choosing engines that tolerate automated use (`SEARXNG_ENGINES`) helps.
* **Terms of use.** SearXNG queries third-party engines; heavy automated commercial use
  can conflict with their terms. Keep it for internal tools.

### Cost

Only the server. A small VPS is enough for personal agents and scheduled jobs. The relay
counts SearXNG as free (0 credits).

---

## Choosing an order

| Workload | Suggested `SEEKRELAY_PROVIDERS` |
|---|---|
| Interactive agent, quality first | `tavily,brave,exa,searxng` |
| Research, "find things like this" | `exa,tavily,searxng` |
| Scheduled jobs, cost first | `searxng,brave,exa,tavily` |
| Free tiers only, used to the end | any order, with `SEEKRELAY_QUOTA_<NAME>` set for each paid provider |
| No paid keys | `searxng` |

## Page extraction

Two providers can extract pages: `local` (in your process, no key, extra `extract`) and
Tavily. With the extra installed `local` comes first and hands the URLs it could not deliver
to Tavily for the reasons you allow. What `local` returns, what it removes for safety, its
settings, robots.txt and failure codes are in [EXTRACTION.md](EXTRACTION.md).

`local` runs no JavaScript and reads one page per URL. For JavaScript-heavy pages, whole sites
or structured data by a schema use a dedicated extraction tool next to SeekRelay, for example a
self-hosted Firecrawl or Crawl4AI: search finds the links, the extractor reads them.
