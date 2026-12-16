# Configuration

There are two ways to configure the relay: environment variables (via
`SeekRelay.from_env()` or the CLI) and constructor arguments. Constructor arguments
and `from_env(**overrides)` win over the environment.

## Environment variables

| Variable | Default | Description |
|---|---|---|
| `SEEKRELAY_PROVIDERS` | `local,tavily,brave,exa,searxng` | Priority order, comma-separated. Providers without credentials are skipped and logged ([Logging](#logging)). `local` needs no key but the `extract` extra; it only extracts pages |
| `SEEKRELAY_FETCH_MAX_MB` | `4` | `local`: largest page in MiB after unpacking; any positive number. Up to 8 pages are held at once, so memory is about 8 times this |
| `SEEKRELAY_FETCH_PORTS` | `80,443` | `local`: ports it may connect to, comma-separated |
| `SEEKRELAY_FETCH_RETRY_429` | `5` | `local`: longest `Retry-After` in seconds (at most 60) waited out once after a 429 answer; `0` turns the retry off |
| `SEEKRELAY_EXTRACT_FALLBACK` | see [EXTRACTION.md](EXTRACTION.md#fallback-to-tavily) | `local`: failure codes for which a URL goes on to Tavily; `none` turns it off, `default,<code>` extends the list. `blocked_*` and `robots_*` are refused |
| `SEEKRELAY_RESPECT_ROBOTS` | `true` | `local`: obey each site's robots.txt (RFC 9309); `false` fetches without reading it |
| `SEEKRELAY_EXTRACT_OUTLINE` | `true` | `local`: start the markdown with the title, the description and a table of contents |
| `SEEKRELAY_EXTRACT_OUTLINE_DEPTH` | `auto` | `local`: deepest heading level in that table of contents, `1`-`6`, or `auto` for every level |
| `SEEKRELAY_EXTRACT_LINKS` | `false` | `local`: `true` keeps links as `[text](url)` in markdown; otherwise a link keeps its text |
| `SEEKRELAY_EXTRACT_IMAGES` | `false` | `local`: `true` keeps images as `![alt](src)` in markdown; otherwise they are left out |
| `SEEKRELAY_EXTRACT_UNSAFE_URLS` | `false` | `local`: `true` keeps links and images with `javascript:`, `data:`, `file:` and other non-web addresses (dangerous to render) |
| `SEEKRELAY_LLM_IMAGES` | `false` | `to_llm_context()` and `--format llm`: `true` keeps markdown images as `![alt](src)`; by default they become `[image: alt]` ([EXTRACTION.md](EXTRACTION.md#text-for-a-model-to_llm_context)) |
| `SEEKRELAY_LLM_LINKS` | `rewrite` | `to_llm_context()` and `--format llm`: `rewrite` turns links into `text (url)`, `text` keeps the text only (and the address of `mailto:`/`tel:` links), `keep` leaves `[text](url)` |
| `SEEKRELAY_REDACT_PII` | `false` | `true` masks e-mail addresses, cards, IBANs, secrets and tax numbers in the pages and results the library returns (`[EMAIL]`, `[CARD]`, ...), for every provider ([EXTRACTION.md](EXTRACTION.md#masking-personal-data)) |
| `SEEKRELAY_REDACT_PHONES` | `false` | `true` masks phone numbers too (`[PHONE]`); only with `SEEKRELAY_REDACT_PII=true` |
| `TAVILY_API_KEY` | - | Enables Tavily |
| `TAVILY_INCLUDE_ANSWER` | `false` | Ask Tavily for a short generated answer (`response.answer`) |
| `BRAVE_API_KEY` | - | Enables Brave. `BRAVE_SEARCH_API_KEY` is accepted as an alias |
| `EXA_API_KEY` | - | Enables Exa |
| `SEARXNG_BASE_URL` | - | Enables SearXNG, e.g. `http://127.0.0.1:8888` |
| `SEARXNG_ENGINES` | instance default | Comma-separated engine names for web search; they replace the instance's default engines. News searches use the instance's news engines |
| `SEARXNG_AUTH_HEADER` | - | Full `Authorization` header value for a protected instance (e.g. `Basic dXNlcjpwYXNz`) |
| `SEEKRELAY_TIMEOUT` | `20` | Limit for one request in seconds, from sending it to the last byte of the response. A request that runs out of time is not retried: the relay moves on to the next provider |
| `SEEKRELAY_MAX_ATTEMPTS` | `2` | Attempts per provider for retryable errors (1 = no retries) |
| `SEEKRELAY_CACHE_TTL` | `600` | Seconds to cache identical queries; `0` disables the cache |
| `SEEKRELAY_CACHE_MAX_MB` | `64` | Size limit of the cache in MiB (an estimate of the stored text); `0` limits the number of entries only |
| `SEEKRELAY_COOLDOWN` | `300` | Seconds to skip a provider after an auth or quota error |
| `SEEKRELAY_TIME_BUDGET` | `30` | Max seconds for one `search`/`extract` call across all providers, retries and back-off; `0` means no limit |
| `SEEKRELAY_MAX_CONCURRENCY` | `8` | Requests in flight to each provider; more wait for a free slot. `0` means no cap |
| `SEEKRELAY_MAX_REQUESTS_PER_MINUTE` | no limit | Calls per minute that may reach the providers (cache hits are free); `0` or empty means no limit |
| `SEEKRELAY_PII_GUARD` | `true` | `false` disables the PII guard |
| `SEEKRELAY_FALLBACK_ON_EMPTY` | `false` | `true` tries the next provider after an answer with no results; if all are empty, the first empty answer is returned |
| `SEEKRELAY_CACHE_PATH` | - | A SQLite file for the cache and the quota counts, shared by processes and kept across restarts (created with permissions `0600`). Use an absolute path: a relative one counts from the current directory, so the same `.env` used from two directories makes two files with two separate quota counts. Empty: both stay in memory |
| `SEEKRELAY_QUOTA_TAVILY`, `_BRAVE`, `_EXA`, `_SEARXNG` | no quota | Credits per month for that provider, in its own units (Tavily credits, Brave and Exa requests; an Exa request over 10 results costs more, see [PROVIDERS.md](PROVIDERS.md#exa)). At most 10^12. A quota for a provider without credentials is ignored |
| `SEEKRELAY_QUOTA_RESET_DAY` | `1` | Day of the month (1-28, 00:00 UTC) the quotas start over; set it to the day your plan renews |
| `SEEKRELAY_QUOTA_STOP` | `true` | `false` only warns when a quota is used up, instead of skipping the provider until the next period |

Boolean values accept `true/false`, `1/0`, `yes/no`, `on/off`. An empty value means
"use the default" (so `SEEKRELAY_PII_GUARD=` keeps the guard on). Numbers must be
finite and non-negative. Invalid values raise `ConfigurationError` at start-up rather
than being silently ignored. Provider names are case-insensitive.

### `.env` files

No file is read unless you name it. `./.env` in the current directory is ignored, because
it may belong to a repository you have just cloned, and it could send your queries elsewhere
or switch the PII guard off. If no provider is configured and `./.env` exists, the CLI says
so. Name the file before the command:

```bash
seekrelay --env-file .env search "python asyncio taskgroup"
```

In code, use an absolute path. A relative one resolves against the working directory, and
an agent process often inherits the directory of the repository it works in:

```python
from pathlib import Path

from seekrelay import SeekRelay

relay = SeekRelay.from_env(env_file=Path(__file__).with_name(".env"))  # real environment wins
```

`from_env()` without `env_file` reads only the process environment. In both cases a
variable that is already set in the environment wins over the file, even when it is
empty (`TAVILY_API_KEY= seekrelay search ...` skips Tavily for one call). The two Brave
names count as one setting.

`read_env_file` supports `KEY=VALUE`, `export KEY=VALUE`, single or double quotes
(text after the closing quote is treated as a comment, and `#` inside quotes is kept)
and ` #` comments after unquoted values, so `KEY= # note` is empty. It reads a file the way
the shell does: lines end at LF or CRLF, only spaces and tabs are blanks, and a carriage return
inside a line is an error. A UTF-8 BOM is skipped, and a file over 1 MiB is refused. Pipes work
(`--env-file <(sops -d secrets.env)`). Use python-dotenv if you need variable interpolation.

A file that parses badly raises `ConfigurationError`. A file that cannot be read raises
Python's own exception, not a `SeekRelayError`: `FileNotFoundError`, `PermissionError`,
`IsADirectoryError`, or `UnicodeDecodeError` for a file that is not UTF-8. Catch `OSError`
and `ValueError` as well if your code reports them; the CLI turns all of them into exit
code `2`, as it does `--env-file ""`.

## Constructor options

### `SeekRelay`

| Argument | Default | Description |
|---|---|---|
| `providers` | required | Providers in priority order; names must be unique |
| `retry` | `RetryPolicy()` | See below |
| `cache_ttl` | `600.0` | `None`/`0` disables caching |
| `cache_size` | `256` | Max cached queries (LRU) |
| `cache_max_bytes` | `64 MiB` | Max estimated size of the cache; least recently used entries go first, and a response larger than the limit is not cached. `None` limits entries only |
| `pii_guard` | `PIIGuard()` | `None` disables |
| `fallback_on_invalid_request` | `False` | Fall back on 400/422 too (see ARCHITECTURE.md for why it is off) |
| `fallback_on_empty` | `False` | Try the next provider when one returns zero results |
| `cooldown_seconds` | `300.0` | Cooldown after auth/quota errors; `0` disables |
| `time_budget` | `30.0` | Max seconds for one call across all providers; when it runs out the running request is cancelled, the rest are skipped and the call raises `AllProvidersFailedError`. `None` means no limit. `search(..., time_budget=5)` and `extract(..., time_budget=5)` set it for one call, `time_budget=None` lifts it for one call. It covers the providers' part of the call: the quota read before each one, the requests, retries and back-off. It does not cover the checks before it (the PII guard of `search`, the memory cache and the cache file) or what follows an answer: counting its credits and writing it to the cache file (each up to 2 s while another process holds the file) and the `on_event` handlers. That part is never cut short, so credits already spent are always counted. Handlers called during the retries (`retry`, `cooldown`) are not cut short either: a slow one makes the call longer. With `fallback_on_empty`, an empty answer that came before the budget ran out is returned, with the attempts, instead of the error |
| `max_requests_per_minute` | `None` | Calls per minute that may reach the providers; over it a call raises `LimitExceededError` at once (with `retry_after`) and sends nothing. Cache hits are free. `None` means no limit |
| `on_event` | `None` | A plain function that receives a `RelayEvent` at each step; see [MONITORING.md](MONITORING.md) |
| `cache_path` | `None` | A SQLite file for the search cache and the quota counts. The file cache follows `cache_ttl` and `cache_max_bytes` (oldest entries go first, by the exact size of the stored JSON) and is checked after the memory cache; an entry is served only within the reading relay's own `cache_ttl`, whoever wrote it. Quota counts are kept even without `cache_ttl`. A file that cannot be used is reported once and the relay goes on without it. Processes that share the file must run on one machine: SQLite's WAL mode, which it uses, does not work over a network file system. With `quotas`, the constructor reads the counts from the file on the calling thread: usually in well under a millisecond, but up to 2 s while another process is creating the file, so build the relay once at start-up, not per request |
| `quotas` | `None` | Credits per month by provider name, e.g. `{"tavily": 1000, "exa": 1400}`; see [MONITORING.md](MONITORING.md#credits-and-monthly-quotas) |
| `quota_reset_day` | `1` | Day of the month (1-28, 00:00 UTC) the quotas start over. Processes sharing `cache_path` need the same day; with different days each one starts the count over whenever another one writes (a `WARNING` says so once) |
| `llm_images` | `False` | Default for `to_llm_context(images=)` of the responses this relay returns: `True` keeps markdown images, `False` turns them into `[image: alt]` (`SEEKRELAY_LLM_IMAGES`) |
| `llm_links` | `"rewrite"` | Default for `to_llm_context(links=)`: `"rewrite"`, `"text"` or `"keep"` (`SEEKRELAY_LLM_LINKS`) |
| `redact_pii` | `False` | Mask personal data and secrets in the pages and results this relay returns (`SEEKRELAY_REDACT_PII`) |
| `redact_phones` | `False` | With `redact_pii`, mask phone numbers too (`SEEKRELAY_REDACT_PHONES`) |
| `quota_stop` | `True` | Skip a provider whose quota is used up until the next period; `False` only counts and warns |

### `RetryPolicy`

| Field | Default | Description |
|---|---|---|
| `max_attempts` | `2` | Attempts per provider, including the first |
| `base_delay` | `0.5` | First back-off delay; doubles each retry |
| `max_delay` | `8.0` | Cap per delay; longer `Retry-After` values trigger fallback instead of waiting |
| `jitter` | `0.2` | Random +/- fraction applied to computed delays |

### Providers

All providers accept `timeout` (seconds), `client` (an `httpx.AsyncClient` to reuse;
not closed by the provider), `user_agent` and `max_concurrency` (requests in flight to this
provider, default 8, `None` for no cap; a request waiting for a slot is not yet timed).

| Provider | Extra arguments |
|---|---|
| `LocalProvider(...)` | `max_bytes`, `fetch_timeout`, `extract_timeout`, `ports`, `max_parallel`, `fallback_on`, `retry_429_wait`, `respect_robots`, `outline`, `outline_depth` (`None` = every level), `links`, `images`, `unsafe_urls`; needs `seekrelay[extract]`. It takes none of the common arguments above: it uses no `httpx` client |
| `TavilyProvider(api_key, ...)` | `base_url`, `include_answer` |
| `BraveProvider(api_key, ...)` | `base_url`, `safesearch` (`off`/`moderate`/`strict`), `extra_snippets` |
| `ExaProvider(api_key, ...)` | `base_url`, `search_type` (`auto`/`fast`/`instant`/`lite`), `highlights` |
| `SearXNGProvider(base_url, ...)` | `engines`, `safesearch` (0/1/2), `headers` |

### `PIIGuard`

| Field | Default |
|---|---|
| `detect_emails` | `True` |
| `detect_cards` | `True` |
| `detect_ibans` | `True` |
| `detect_phones` | `False` (noisy) |
| `detect_tax_ids` | `True` |
| `detect_secrets` | `True` |

Rules and known gaps: [SECURITY.md](SECURITY.md#pii-guard-details).

A `base_url` that carries an API key (Tavily, Brave, Exa) must use `https`; plain `http` is
accepted only for `localhost`, `127.x.x.x` and `::1`. SearXNG may use plain `http`, but an
`Authorization` header sent that way to another host is reported at `WARNING`.

## Logging

The library logs to the `seekrelay` logger and is silent unless the application
configures logging:

```python
import logging

logging.basicConfig(level=logging.INFO)  # fallbacks and retries
logging.getLogger("seekrelay").setLevel(logging.DEBUG)  # cache hits, skipped params
```

Levels: `WARNING` for provider failures (the provider, error class and status), for a
provider you named in `SEEKRELAY_PROVIDERS` or `order` that is skipped for lack of
credentials (with the variable it needs, never a value), and, once per relay, for an
`on_event` handler that raised or took longer than 10 ms; `INFO` for retries,
served-after-fallback and a provider of the default order that is skipped; `DEBUG` for the
provider's own error text, tracebacks of unexpected errors and of cache file errors (which
can show the file's path), cache hits and parameters a provider cannot express. `seekrelay providers` prints skipped providers as `skipped:` lines
instead of logging them. The text is cleaned and kept on one line; the raw message stays in `response.attempts`. Keys and query PII are
never logged. For data your code can act on, use events and counters
([MONITORING.md](MONITORING.md)) rather than parsing log lines.

## Recipes

**Cheapest first for a scheduled job**

```bash
SEEKRELAY_PROVIDERS=searxng,brave,tavily
SEEKRELAY_CACHE_TTL=3600
```

**Interactive agent, fail fast**

```python
SeekRelay.from_env(
    retry=RetryPolicy(max_attempts=1),
    fallback_on_empty=True,
    time_budget=15,  # live runs: enough for one fallback
    max_requests_per_minute=30,  # an agent in a loop cannot burn the credits
)
```

**Free tiers used to the end, across restarts**

```bash
SEEKRELAY_PROVIDERS=tavily,exa,searxng
SEEKRELAY_QUOTA_TAVILY=1000
SEEKRELAY_QUOTA_EXA=1400
SEEKRELAY_CACHE_PATH=/var/lib/myagent/seekrelay.sqlite
```

Tavily answers until its 1,000 credits are counted, then Exa, then your SearXNG; on the 1st
everything starts over. Repeated queries come from the file and cost nothing.

**Tests in your own project**: inject a provider whose client uses
`httpx.MockTransport`, exactly as this project's `tests/` do.
