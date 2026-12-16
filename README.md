# SeekRelay

[![CI](https://github.com/MaksicosUA/SeekRelay/actions/workflows/ci.yml/badge.svg)](https://github.com/MaksicosUA/SeekRelay/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/seekrelay)](https://pypi.org/project/seekrelay/)
[![Python](https://img.shields.io/pypi/pyversions/seekrelay)](https://pypi.org/project/seekrelay/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](https://github.com/MaksicosUA/SeekRelay/blob/main/LICENSE)

One async Python interface for web search in AI agents and RAG pipelines, with
**Tavily**, **Brave Search**, **Exa** and a self-hosted **SearXNG** behind it.

```python
from seekrelay import SeekRelay

async with SeekRelay.from_env() as relay:
    response = await relay.search("fastapi lifespan events", max_results=3, time_range="year")
    prompt_block = response.to_llm_context()  # escaped, marked as untrusted web content
```

If Tavily runs out of credits, the same call is served by Brave; if Brave is rate-limited,
by Exa or your own SearXNG. Application code never changes. Pages are read in your own
process, with no key and no third party, and Tavily takes over only the pages that could not
be read.

## What sets it apart

Reliable, safe web search for an AI agent in one line: queries with personal data never leave
the process, the budget does not burn out, and the agent keeps working when a provider runs
out of quota.

- **A refused query is not passed on.** When a provider rejects a query (HTTP 400 or 422),
  the call stops instead of moving to the next provider: the query may have been refused for
  what it contains, and sending it on would hand it to another third party. Errors about the
  provider itself (quota, bad key, outage) move the call on.
- **Personal data stays in the process.** The PII guard is on by default and refuses queries,
  domain filters and URLs with e-mails, card numbers, IBANs or secrets before any request.
  The same data in returned pages and results is masked by default (`[EMAIL]`, `[CARD]`, ...).
- **Output that is safe to give a model.** `to_llm_context()` removes invisible characters,
  escapes all web text, turns markdown images into `[image: alt]` and links into
  `text (url)`, and marks it all as untrusted.
- **The agent keeps working.** Retries for passing errors, a paused provider after a used-up
  quota or a bad key, the next provider in your order, and a time budget for the whole call.
- **The budget is under control.** Monthly quotas per provider, a calls-per-minute cap and a
  cache for repeated queries.
- **Pages read safely, for free.** Provider `local` fetches pages itself: every address is
  checked where the connection is opened, redirects hop by hop, robots.txt is obeyed, and text
  hidden from readers is removed before anything reaches your model.

A provider's own SDK talks to that one provider; everything above is what you would otherwise
build around it yourself.

## How it works

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/MaksicosUA/SeekRelay/main/docs/assets/pipeline-dark.svg">
  <img alt="SeekRelay request pipeline: validate, PII guard, cache and rate limit before anything is sent, then providers with retry and fallback within a 30-second budget, events at every step" src="https://raw.githubusercontent.com/MaksicosUA/SeekRelay/main/docs/assets/pipeline-light.svg">
</picture>

Nothing leaves the process until the query has passed the checks in the top row. Providers
are then tried in your order: a passing error is retried, a lasting one sends the call to
the next provider, and every step is reported to your code if you ask for it.

## Why

Search APIs for agents differ in price, quality, latency and failure modes, and any one
of them can change its pricing, run out of quota or go down. Hard-wiring one SDK into an
agent makes all of that your problem. SeekRelay puts a small, typed layer in
between:

| Problem | What SeekRelay does |
|---|---|
| Vendor lock-in, price changes | Providers are interchangeable behind `SearchProvider`; order is configuration |
| Credits run out mid-month (requests just stop) | A monthly quota per provider: `quota_low` at 80%, then the provider is skipped until the next period and the next one answers. A `QuotaExceededError` from the provider itself also pauses it |
| 5xx, 429, timeouts | Retries 5xx and 429 with exponential back-off, honours short `Retry-After`, falls back on long ones and skips that provider until then; a timed-out request goes straight to the next provider |
| An agent stuck waiting while every provider is slow | `time_budget` (30 s by default) caps one call across all providers and retries |
| A fallback hides that a provider is down | `on_event`, `stats()` and `status()` hand your code alerts and counters; nothing is stored and no service is built in |
| An agent in a loop burns the credits | `max_requests_per_minute`, at most 100 URLs per `extract`, at most 8 requests in flight per provider |
| Different response shapes | One normalised `SearchResponse` / `SearchResult` model |
| Prompt injection via web pages | `to_llm_context()` removes invisible characters, escapes all web text and labels it untrusted |
| Agents leaking personal data or keys into queries | `PIIGuard` blocks e-mails, card numbers, IBANs, Ukrainian tax numbers and secrets before any request |
| Paying twice for the same lookup | TTL cache for identical queries; with `cache_path`, a SQLite file shared by processes and kept across restarts |
| Duplicate URLs (`utm_*`, `www.`, trailing `/`) | Canonical-URL de-duplication |

## Providers

| | Tavily | Brave Search | Exa | SearXNG |
|---|---|---|---|---|
| Type | AI-native search API | Independent web index | Search by meaning, own index | Self-hosted metasearch |
| Web search | yes | yes | yes | yes |
| News search | yes | yes | yes (`news` category) | yes (`news` category) |
| Page extraction | yes (`extract`, credits) | no | no | no |
| Domain filter | native | `site:` + client-side | native + client-side | `site:` + client-side |
| Time filter | day/week/month/year | day/week/month/year | day/week/month/year | day/week/month/year* |
| Cost | credits (free tier) | per request | per request (free tier) | your server only |

\* depends on the upstream engines. Details, limits and pricing notes:
[docs/PROVIDERS.md](https://github.com/MaksicosUA/SeekRelay/blob/main/docs/PROVIDERS.md).

Pages are extracted by provider **`local`** in your process (no key, no cost, extra
`extract`), with Tavily as the fallback for pages `local` could not read. By default a page
comes back as its text with a title, a description and a table of contents; links and images
can be switched on. What is removed for safety, every setting and the failure codes:
[docs/EXTRACTION.md](https://github.com/MaksicosUA/SeekRelay/blob/main/docs/EXTRACTION.md). `local` runs no JavaScript: for
JavaScript-heavy pages, whole sites or structured data use a dedicated extraction tool next to
it, such as a self-hosted Firecrawl or Crawl4AI.

## Install

Requires Python 3.10+. The only required dependency is `httpx`.

```bash
pip install "seekrelay[extract]"   # or plain seekrelay: search only, extract through Tavily
export TAVILY_API_KEY=tvly-...   # or BRAVE_API_KEY, or SEARXNG_BASE_URL
seekrelay search "fastapi background tasks" -n 3
seekrelay extract https://docs.python.org/3/library/asyncio.html   # no key needed
```

The extra `extract` adds trafilatura and lxml for provider `local`; without it, the package
depends on `httpx` only.

To keep settings in a file, save
[.env.example](https://github.com/MaksicosUA/SeekRelay/blob/main/.env.example) as `.env` and
fill in what you have. A `.env` file is read only when you name it: `./.env` may belong to a
repository you have just cloned, and it could send your queries elsewhere or switch the PII
guard off. On the command line, put `--env-file .env` before the command, or export the
variables. In code, `SeekRelay.from_env()` reads only the process environment; pass an
absolute path to read a file too, such as `env_file=Path(__file__).with_name(".env")`.
Variables already set in the environment win.

## Usage

### Async

```python
import asyncio
from seekrelay import SeekRelay, AllProvidersFailedError, QueryRejectedError


async def main() -> None:
    async with SeekRelay.from_env() as relay:
        try:
            response = await relay.search(
                "remote python developer vacancy",
                max_results=10,
                time_range="week",
                include_domains=["djinni.co", "jobs.dou.ua"],
                language="uk",
                country="ua",
            )
        except QueryRejectedError as exc:  # personal data or a secret in the query
            print(exc)
            return
        except AllProvidersFailedError as exc:  # every provider failed / in cooldown
            print(exc.attempts)
            return

        print(response.provider, response.latency_ms, response.attempts)
        for result in response.results:
            print(result.title, result.url, result.snippet)

        pages = await relay.extract([r.url for r in response.results[:3]])
        print(pages.to_llm_context())


asyncio.run(main())
```

### Sync (scripts, notebooks without a running loop)

```python
from seekrelay import SeekRelay

with SeekRelay.from_env() as relay:
    response = relay.search_sync("python 3.13 free-threading", max_results=5)
```

### Explicit providers

```python
from seekrelay import (
    BraveProvider,
    RetryPolicy,
    SeekRelay,
    SearXNGProvider,
    TavilyProvider,
)

relay = SeekRelay(
    [
        SearXNGProvider("http://127.0.0.1:8888"),  # free, first
        BraveProvider(api_key="..."),
        TavilyProvider(api_key="tvly-...", include_answer=True),
    ],
    retry=RetryPolicy(max_attempts=3),
    cache_ttl=900,
    fallback_on_empty=True,
)
```

### As an agent tool

[examples/agent_tool.py](https://github.com/MaksicosUA/SeekRelay/blob/main/examples/agent_tool.py) contains a framework-neutral tool
definition (JSON schema) and a handler that returns `to_llm_context()` text and turns
errors into short messages the model can act on.

### Monitoring

```python
def on_event(event):  # a plain function; it runs inside the call, so keep it fast
    if event.severity == "alert":  # a provider went down or came back
        alert_queue.put_nowait(f"{event.provider}: {event.kind} ({event.error})")


relay = SeekRelay.from_env(
    on_event=on_event,
    quotas={"tavily": 1000},  # quota_low at 80%, skipped at 100% until the 1st
    cache_path="seekrelay.sqlite",  # cache and quota counts survive a restart
)
relay.stats().providers["tavily"].served_as_backup  # counters since start
relay.status()["tavily"].state  # "up" or "down"
relay.status()["tavily"].quota_left  # credits left this month
```

Events never hold the query, URLs or keys. [docs/MONITORING.md](https://github.com/MaksicosUA/SeekRelay/blob/main/docs/MONITORING.md)
lists every event; [examples/telegram_alerts.py](https://github.com/MaksicosUA/SeekRelay/blob/main/examples/telegram_alerts.py) sends the
alerts to a Telegram chat.

### CLI

```bash
seekrelay --env-file .env providers
seekrelay --env-file .env search "fastapi background tasks" -n 3
seekrelay search "LLM engineer remote" --time-range week \
    --include-domain djinni.co --include-domain jobs.dou.ua --format json
seekrelay --providers searxng,tavily search "rag evaluation" --format llm
seekrelay extract https://docs.searxng.org/dev/search_api.html
```

`seekrelay providers` lists the providers in order and then a `skipped:` line for each one
left out, with the variable it needs. `--raw` asks for full page text (Tavily); with
`--format llm` each result shows up to 1500 characters of it.

Exit codes: `0` ok, `1` provider failure, `2` usage/configuration error,
`3` blocked by the PII guard, `4` the output could not be written (a closed pipe, a full disk,
a closed standard output). A reader that goes away, as `| head` does, ends the command with
`4` and no message.

## Configuration

Everything can be set via environment variables or a `.env` file you name with `--env-file`;
see [.env.example](https://github.com/MaksicosUA/SeekRelay/blob/main/.env.example) and [docs/CONFIGURATION.md](https://github.com/MaksicosUA/SeekRelay/blob/main/docs/CONFIGURATION.md).
Providers without credentials are skipped, so one `.env` works everywhere.

## Documentation

| Document | Contents |
|---|---|
| [docs/ARCHITECTURE.md](https://github.com/MaksicosUA/SeekRelay/blob/main/docs/ARCHITECTURE.md) | Components, request flow, error model, design decisions |
| [docs/PROVIDERS.md](https://github.com/MaksicosUA/SeekRelay/blob/main/docs/PROVIDERS.md) | Parameter mapping, limits and pricing notes per provider |
| [docs/EXTRACTION.md](https://github.com/MaksicosUA/SeekRelay/blob/main/docs/EXTRACTION.md) | Page extraction by `local`: what a page contains, what is removed for safety, settings, robots.txt, failure codes |
| [docs/CONFIGURATION.md](https://github.com/MaksicosUA/SeekRelay/blob/main/docs/CONFIGURATION.md) | Environment variables and constructor options |
| [docs/MONITORING.md](https://github.com/MaksicosUA/SeekRelay/blob/main/docs/MONITORING.md) | Events, counters and provider state: how to see that search is degrading |
| [docs/SECURITY.md](https://github.com/MaksicosUA/SeekRelay/blob/main/docs/SECURITY.md) | Threat model: prompt injection, data leakage, keys, self-hosting |
| [docs/EXTENDING.md](https://github.com/MaksicosUA/SeekRelay/blob/main/docs/EXTENDING.md) | Adding a provider and its price list |
| [docs/DEPLOY_SEARXNG.md](https://github.com/MaksicosUA/SeekRelay/blob/main/docs/DEPLOY_SEARXNG.md) | Private SearXNG on a VPS with Docker Compose |
| [docs/LIVE_CHECK.md](https://github.com/MaksicosUA/SeekRelay/blob/main/docs/LIVE_CHECK.md) | Results of runs against real services, compared with the code's assumptions |

## Development

```bash
git clone https://github.com/MaksicosUA/SeekRelay.git && cd SeekRelay
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

pytest                  # no network access needed: HTTP is mocked
ruff check . && ruff format --check .
mypy                    # strict
```

Project layout:

```
src/seekrelay/
├── relay.py          # SeekRelay, RetryPolicy, de-duplication
├── events.py         # RelayEvent, stats() and status()
├── models.py         # SearchQuery, SearchResponse, ... + to_llm_context()
├── errors.py         # exception hierarchy (retryable / fallback flags)
├── pii.py            # PIIGuard
├── _text.py          # characters that must not reach a terminal or a model
├── cache.py          # TTL + LRU cache
├── store.py          # optional SQLite file: cache on disk, quota counts
├── quota.py          # credits per provider and month
├── config.py         # env-based construction, .env reader
├── cli.py            # seekrelay command
├── _netguard.py      # public addresses only, checked where the socket is opened
├── _webfetch.py      # guarded page download (redirects, limits, no proxies)
├── _robots.py        # robots.txt (RFC 9309)
├── _extract.py       # hidden elements out, text, outline, links and images
├── _fallback.py      # which failed URLs may go on to Tavily
└── providers/
    ├── base.py       # SearchProvider ABC, HTTP + error mapping
    ├── local.py      # pages fetched and extracted in this process
    ├── tavily.py
    ├── brave.py
    ├── exa.py
    └── searxng.py
```

## Status and limitations

- All providers are covered by tests against mocked HTTP responses built from the
  providers' documentation (October and November 2026). SearXNG, Tavily and Exa have also
  been checked live.
- `local` reads static HTML only (no JavaScript); text hidden by external style sheets stays
  in the text ([docs/EXTRACTION.md](https://github.com/MaksicosUA/SeekRelay/blob/main/docs/EXTRACTION.md#limitations)).
- The counters and the rate limit are per-process and in-memory. The cache and the quota
  counts are too, unless `cache_path` names a file; quota counts are the relay's own
  estimate (`sync_quotas()` raises it to Tavily's number when that is higher).
- `PIIGuard` is a seatbelt for obvious identifiers, not a DLP system. It prefers letting an
  unusual spelling through to blocking ordinary queries; the known gaps are listed in
  [docs/SECURITY.md](https://github.com/MaksicosUA/SeekRelay/blob/main/docs/SECURITY.md#pii-guard-details).
- In `--format llm` and `to_llm_context()`, URLs are percent-encoded, so a Cyrillic path shows
  as `%D0%...` and a Cyrillic host in punycode. Zero-width joiners and variation selectors are
  removed, which also affects Persian text and emoji sequences.

### Live check

**SearXNG** (October 2026). About 100 real requests against the private instance from `deploy/searxng`. Every
assumption the SearXNG provider makes held: response fields and types, HTTP 400 for
invalid language codes (which the language fix avoids), `site:a OR site:b` filters
(28 of 28 results on the requested domains) and punycode filters for internationalised
domains (30 of 30). Measured on one machine:

| | |
|---|---|
| Search latency through SeekRelay | 0.45-2.3 s, median about 1.0 s |
| Cache hit | 0.05 ms |
| Default engines under a burst | one run stopped answering after about 7 searches in 10 s; in another `brave` dropped out at search 12 and only `duckduckgo` was left |
| Burst of 12 searches with `SEARXNG_ENGINES=brave,bing,duckduckgo,yahoo` | 12 of 12 answered, median 0.8 s |
| Pace that kept working with the default engines | one search every 15-20 s |
| Engines that answered | bing, duckduckgo, yahoo, brave (google and qwant: access denied) |

A private SearXNG suits scheduled jobs and occasional lookups better than heavy traffic;
keep a paid provider behind it.

**Tavily** (October 2026). About 30 real requests on the free plan. Response fields, language codes, domain
filters (10 of 10 results on the requested domains, punycode included), extraction and the
fallback after a bad key all worked.

| | |
|---|---|
| Search latency through SeekRelay | 1.2-2.9 s, median 1.9 s |
| `depth="advanced"` | 3.9 s |
| Extracting 4 URLs | 0.9 s: 3 pages, 1 reported as failed |
| Results for `max_results=5` / `20` | 2-5 / 11: an upper bound, not a promise |

A second run of about 30 requests with the built package, after the security changes,
showed the same behaviour: search 1.1-3.5 s, median 2.1 s.

Tavily accepted a query with an e-mail address, so rely on `PIIGuard` rather than on
provider-side checks.

**Provider `local`** (December 2026). 20 public pages, read by `local`, by Tavily and by
`local` with Tavily behind it:

| | |
|---|---|
| Pages from `local` alone | 14 of 20 (5 answered 403, 1 refused by robots.txt), 0 credits |
| Pages from `local` then Tavily | 17 of 20: 14 from `local`, 3 from Tavily, 1 credit |
| Articles and documentation | nearly all of `local`'s words are in Tavily's text as well; Tavily's is longer (menus, link lists, references) |
| Front pages that are lists of links | little main text from `local`; Tavily returns the lists |

Full results and how to reproduce them:
[docs/LIVE_CHECK.md](https://github.com/MaksicosUA/SeekRelay/blob/main/docs/LIVE_CHECK.md).

## License

[MIT](https://github.com/MaksicosUA/SeekRelay/blob/main/LICENSE)
