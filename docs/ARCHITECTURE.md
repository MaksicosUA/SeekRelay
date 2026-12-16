# Architecture

## Goals

1. **Provider independence.** Application and agent code depend on one small model
   (`SearchQuery` -> `SearchResponse`), not on vendor SDKs or payloads.
2. **Graceful degradation.** A provider that is out of credits, rate-limited or down
   costs a fallback, not an outage.
3. **Safe by default for LLM use.** Web text is treated as untrusted data; obvious
   personal data never leaves the process.
4. **Small and auditable.** One runtime dependency (`httpx`), no global state, strict
   typing, every network path testable with a mock transport.

Non-goals for now: crawling whole sites, a shared/distributed cache, ranking fusion
across providers (results come from the first provider that succeeds).

## Components

```mermaid
flowchart LR
    App["Agent / app code"] -->|search / extract| SR[SeekRelay]
    SR --> PII[PIIGuard]
    SR --> Cache[TTLCache]
    SR --> RP[RetryPolicy]
    SR --> Mon["Monitor<br/>stats() / status()"]
    SR --> Quota["QuotaBook<br/>credits per month"]
    Cache -.-> Store
    Quota -.-> Store[("DiskStore<br/>SQLite file, optional")]
    SR -.->|on_event| App
    SR --> PL["LocalProvider<br/>extract only"]
    PL --> WF["PageFetcher + RobotsChecker<br/>checked on connect"]
    WF -->|HTTP/HTTPS| Web[(web pages)]
    SR --> P1[TavilyProvider]
    SR --> P2[BraveProvider]
    SR --> P4[ExaProvider]
    SR --> P3[SearXNGProvider]
    P1 & P2 & P4 & P3 --> Base["SearchProvider (base)<br/>httpx + error mapping"]
    Base -->|HTTPS| Tavily[(api.tavily.com)]
    Base -->|HTTPS| Brave[(api.search.brave.com)]
    Base -->|HTTPS| Exa[(api.exa.ai)]
    Base -->|HTTP on localhost| SX[(SearXNG)]
```

| Module | Responsibility |
|---|---|
| `models.py` | Immutable, validated `SearchQuery` (also the cache key); result and response types; URL helpers; prompt-safe rendering |
| `errors.py` | Exception hierarchy; `retryable` and `fallback` flags drive the relay |
| `providers/base.py` | Owns the `httpx.AsyncClient`, sends requests, maps transport errors and HTTP status codes to exceptions |
| `providers/*.py` | Translate `SearchQuery` to one API and the answer back; provider-specific status codes |
| `providers/local.py` | Provider `local`: fetches and extracts pages in this process (`extract` only, extra `extract`); decides which failed URLs go on |
| `_netguard.py` | Public-address check and the network backend that applies it where the socket is opened |
| `_webfetch.py` | `PageFetcher`: one guarded download with redirects checked hop by hop, size and time limits, no proxies or cookies |
| `_robots.py` | robots.txt (RFC 9309): fetched through `PageFetcher`, own matcher, bounded cache per site |
| `_extract.py` | Hidden-element removal, trafilatura in a daemon thread, links/images/outline options, strict decoding |
| `_fallback.py` | Which failure codes of `local` may go on to the next provider; `blocked_*`/`robots_*` never |
| `relay.py` | Ordering, retries, fallback, cooldown, cache, de-duplication, time budget, rate limit, sync wrapper |
| `events.py` | `RelayEvent` for `on_event`, the counters and up/down state behind `stats()` and `status()` |
| `pii.py` | Detects e-mails, Luhn-valid card numbers, mod-97-valid IBANs, Ukrainian tax numbers and secrets (phones optional) |
| `_text.py` | The characters that must not reach a terminal or a model; used by rendering, the CLI, logging and the guard |
| `cache.py` | In-memory TTL + LRU cache, limited by entries and by estimated size |
| `store.py` | Optional SQLite file (`cache_path`): the search cache on disk and the quota counts, shared by processes; used through `asyncio.to_thread` |
| `quota.py` | Credits per provider in the current month and the periods they reset in |
| `config.py` | Build providers/relay from environment variables; minimal `.env` reader |
| `cli.py` | `seekrelay` command |

## Request flow

```mermaid
sequenceDiagram
    participant C as Caller
    participant G as SeekRelay
    participant P as Provider i
    C->>G: search("query", **options)
    G->>G: SearchQuery(...) validates and normalises
    G->>G: PIIGuard.check(text and domain filters)
    alt personal data found
        G-->>C: QueryRejectedError (nothing was sent)
    end
    G->>G: cache lookup (memory, then the cache file)
    alt cache hit
        G-->>C: SearchResponse(from_cache=True)
    end
    alt max_requests_per_minute used up
        G-->>C: LimitExceededError (nothing was sent)
    end
    loop providers in priority order
        alt provider in cooldown, or its monthly quota used up
            G->>G: record attempt "Cooldown", skip
        else
            G->>P: search(query)  [up to max_attempts for retryable errors]
            alt success
                G->>G: count credits (quota_low at 80%, pause at 100%)
                G->>G: de-duplicate, cache if non-empty
                G-->>C: SearchResponse(attempts = earlier failures)
            else auth / quota error
                G->>G: cooldown provider, record attempt, next provider
            else retryable error, attempts exhausted
                G->>G: record attempt, next provider
            else invalid request (400/422)
                G-->>C: InvalidRequestError (no fallback by default)
            end
        end
    end
    G-->>C: AllProvidersFailedError(attempts)
```

`extract()` follows the same loop, restricted to providers with
`supports_extract = True`, for at most 100 URLs per call. It hands on per URL: a URL the
answering provider failed on goes to the next one only if `provider.forwards(failure)` says
so (`local`: the codes in `SEEKRELAY_EXTRACT_FALLBACK`; other providers: never), and the
answers are merged in the order of the URLs ([EXTRACTION.md](EXTRACTION.md)). Each step is counted and, with
`on_event`, reported as an event ([MONITORING.md](MONITORING.md)).

## Error model

Every provider failure is a `ProviderError` subclass. Two class attributes decide what
the relay does with it:

| Exception | Typical cause | `retryable` | `fallback` | Cooldown |
|---|---|:-:|:-:|:-:|
| `ProviderUnavailableError` | connection or other HTTP-client error, HTTP 408/5xx, Tavily 434, SearXNG with no results while upstream engines time out or fail | yes | yes | no |
| `ProviderTimeoutError` (a `ProviderUnavailableError`) | one request took longer than `timeout` | **no** | yes | no |
| `TimeBudgetExceededError` (a `ProviderUnavailableError`) | the call's `time_budget` ran out while this provider was working; does not count against its health | no | yes | no |
| `RateLimitError` | HTTP 429 (`retry_after` parsed from `Retry-After` / `X-RateLimit-Reset`); SearXNG with no results while its upstream engines are suspended or behind a CAPTCHA (`retry_after` 180 s) | yes | yes | for `retry_after` seconds, if longer than `max_delay` |
| `QuotaExceededError` | Tavily 432/433, HTTP 402, Brave 429 with an exhausted plan (`QUOTA_LIMITED`) | no | yes | yes |
| `AuthenticationError` | HTTP 401/403, SearXNG JSON disabled | no | yes | yes |
| `ResponseFormatError` | 2xx with an unexpected payload, undecodable body | no | yes | no |
| `ProviderError` (base) | other HTTP errors, unexpected redirect, any unexpected exception inside a provider (logged with traceback) | no | yes | no |
| `InvalidRequestError` | HTTP 400/413/414/422 | no | **no** | no |
| `UnsupportedOperationError` | `extract` on a provider without it, or a request the provider cannot express (query too long for Brave once `-site:` operators are added) | no | yes | no |

Malformed items inside a successful response (a result without a valid http(s) URL, a
number where a string is expected) do not fail the call: invalid URLs are skipped and
fields are coerced to strings.

Errors outside the provider hierarchy:

| Exception | Raised when |
|---|---|
| `QueryRejectedError` | PII guard blocked the query or URL; carries `findings` (kinds only, never values) |
| `LimitExceededError` | `max_requests_per_minute` is used up; carries `retry_after`; nothing was sent |
| `ConfigurationError` | empty key, invalid base URL, unknown provider name, invalid setting |
| `NoProviderConfiguredError` | a `ConfigurationError`: no provider has credentials |
| `AllProvidersFailedError` | every provider failed or was skipped; carries `attempts` |
| `InvalidQueryError` | a `SeekRelayError` and a `ValueError`: an invalid `SearchQuery` value (empty or too long text, `max_results` outside 1-20, a bad domain, language or country code). Also any `depth`, `topic` or `time_range` that is not one of its choices, whatever its type (`depth=0`, `topic=[]`), as before 0.4.1 |
| `QueryTypeError` | a `SeekRelayError` and a `TypeError`: a `SearchQuery` argument of the wrong type (`max_results=1.5`, a string or `None` among domains, `language=5`, also `language=0` or `country=[]`). `text` goes through `str()` and `include_raw_content` through `bool()`, as before, so `text=0` searches for "0" |
| `ValueError` | an invalid or local `extract` URL, more than 100 URLs |

### Why invalid requests do not fall back

A 400 usually means the request itself is wrong, so the next provider would fail the
same way. More importantly, a provider may reject a query *on purpose*, for example when
it detects personal data, and falling back would send exactly that query to another third
party. Do not count on such a rejection: in the [live check](LIVE_CHECK.md) Tavily accepted
a query with an e-mail address, so `PIIGuard` is the layer that stops it.
`fallback_on_invalid_request=True` exists for setups where this trade-off is acceptable.

### Retries versus fallback

* Retries are per provider and only for `retryable` errors, with exponential back-off
  (`base_delay * 2^(n-1)`, capped by `max_delay`, +/- jitter).
* A request that runs out of `timeout` is not retried. A provider that hung once usually
  hangs again, and a second wait of 20 s would use up the budget the next provider needs.
* A `Retry-After` shorter than `max_delay` is honoured exactly. A longer one is not
  waited for; the relay falls back immediately, because an agent waiting a minute is
  worse than an answer from the next provider, and skips that provider for `retry_after`
  seconds, at most an hour (unless `cooldown_seconds=0`), because asking earlier only costs a
  round trip.
* Auth and quota errors are never retried and put the provider into cooldown
  (`cooldown_seconds`, default 300 s), so a month of exhausted credits does not cost a
  failed round trip on every request.
* `time_budget` (30 s by default) caps the providers' part of a call: the request running
  when it expires is cancelled and recorded as `TimeBudgetExceededError`, providers not tried
  yet are recorded as `TimeBudget`, and the call raises `AllProvidersFailedError`. The cache
  lookup before it and the counting of credits and the cache-file write after an answer are
  outside the budget and never cut short, so credits already spent are always counted.
  Neither are `on_event` handlers, also those called during retries. With
  `fallback_on_empty`, an empty answer received before the budget ran out is returned, with
  the attempts, instead of the error. With a hung first
  provider the timeout ends its turn after 20 s and the next one still has 10 s. Tavily
  returns the batches of an `extract` that finished just before the deadline, because they
  are paid for; the rest are reported in `failed`.

## Design decisions

| Decision | Reason |
|---|---|
| Async core, thin sync wrapper | Agents and web services are async; the wrapper keeps one private loop so the connection pool stays valid between calls |
| `SearchQuery` is frozen and hashable | It doubles as the cache key; validation happens once, at construction |
| Normalised fields only (`title`, `url`, `snippet`, `score`, `published_at`, `raw_content`, `source_engines`) | Enough for ranking and prompting; provider-specific extras stay out of the contract |
| First successful provider wins, no result fusion | Predictable cost: one paid call per search. Fusion is a possible later feature |
| Search only; `extract` frozen | Finding links and reading pages are different jobs. Extraction needs browsers, crawling and often a model, and dedicated tools do it better; `extract` stays as it is for compatibility |
| Quotas counted by the relay, not read from each provider | Few APIs report usage, and asking before every call would double the requests. The estimate is per process and per file; `sync_quotas()` raises it where the provider reports more (never lowers it: Tavily's numbers lag) |
| A used-up quota is a cooldown until the period ends | The same skip, events and `status()` as any other pause, with a known end; no second mechanism |
| The disk cache is SQLite from the standard library | No dependency, one file, safe for several processes (WAL, `BEGIN IMMEDIATE`); a Redis client would be a dependency for everyone |
| Domain filters enforced client-side for Brave/SearXNG | Their operators are best effort; the client-side filter guarantees correctness. The provider over-fetches 20 results so enough survive |
| SearXNG "0 results + unresponsive engines" is an error | Returning an empty list would stop the fallback chain although the real cause is upstream CAPTCHAs/timeouts |
| Only non-empty responses are cached | An empty answer is often transient |
| The cache stores and returns copies | Callers may mutate the response they get; cache hits report `attempts=()` instead of replaying an old fallback history |
| `follow_redirects=False` | A redirect from an API usually means a wrong base URL or a login page; it is reported, not followed |
| `PIIGuard` favours precision | Card numbers need a valid Luhn checksum and a known prefix, IBANs a valid mod-97 checksum, tax numbers a control digit and a keyword, secrets a known prefix or a keyword and a value that reads neither as prose nor as code; phones are opt-in |
| Rendering has an exact table instead of Unicode normalisation | NFKC changes what a page says (`10⁶` becomes `106`) and can hide a bracket from the escaper. The guard does use NFKC, because it only scans a copy |
| No `.env` is read unless named | A working directory can be a stranger's repository, and a file there could redirect queries or switch the guard off |
| No logging of secrets or PII | `repr()` of providers omits keys; `QueryRejectedError` lists kinds of data only |
| Events instead of built-in notifiers | Every service has its own API and its own key; the package hands over data and the application decides where it goes. Events are not stored, so memory does not grow with traffic |
| Concurrency capped per provider | The cap protects each API from bursts; one relay-wide cap would let a slow provider hold the slots of the others |
| A rate limit refuses instead of waiting | Waiting would turn a looping agent into a slow one without telling anyone; an error and a `limit_exceeded` event are visible at once |
| Library logger has a `NullHandler` | The application decides where logs go (`logging.getLogger("seekrelay")`) |

## Concurrency

`SeekRelay.search` is safe to call concurrently from one event loop
(`asyncio.gather`). Each provider shares one `httpx.AsyncClient` connection pool and lets
`max_concurrency` requests (8) run at once; the rest wait for a slot. The cache, cooldown
state and counters are plain dictionaries mutated without awaits in between, so no
locking is needed within one loop. The cache file and the quota counts are the exception:
they are read and written in a worker thread (`asyncio.to_thread`) under one lock, and
SQLite transactions keep several processes that share the file apart. Do not share one
relay between threads or event loops; create one per loop.

## Extension points

* New provider: subclass `SearchProvider` - see [EXTENDING.md](EXTENDING.md).
* Custom HTTP setup (proxy, mTLS, shared pool): pass `client=httpx.AsyncClient(...)`
  to a provider; injected clients are not closed by the provider.
* Custom PII rules: pass a configured `PIIGuard`, or `pii_guard=None` and check
  upstream.
* Shared cache: `cache_path` gives processes on one machine a common cache file. Across
  machines the relay would need another store; a Redis-backed variant is a possible later
  addition.
* Prices: `search_credits()`, `extract_credits()` and `fetch_usage()` on a provider (see
  [EXTENDING.md](EXTENDING.md#price-list)).
