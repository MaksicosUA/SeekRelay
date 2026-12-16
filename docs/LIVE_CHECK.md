# Live check

The unit tests run against mocked HTTP responses built from the providers'
documentation. This page records what a run against a real service showed, so the
assumptions in the code can be compared with reality.

## Run of 2026-10-29: self-hosted SearXNG

| | |
|---|---|
| Instance | `deploy/searxng` from this repository, image `searxng/searxng:latest` (2026.10.29-cff884f98), default engines, bound to `127.0.0.1:8888` |
| Client | SeekRelay at commit `c77f771`, SearXNG as the only provider |
| Machine | One Linux workstation. Engine availability depends on the IP address, so other machines can see different results |
| Volume | About 50 requests over 20 minutes |
| Not covered | Tavily and the Brave Search API (no keys were available) |

### Assumptions compared with real responses

| Assumption in the code | Observed | Result |
|---|---|---|
| Result fields `url`, `title`, `content`, `engine`, `engines` (list), `score` (float), `publishedDate` (ISO string or null) | All present with these types | as assumed |
| `unresponsive_engines` is a list of `[engine, reason]` pairs | `[["duckduckgo", "CAPTCHA"]]`, `[["brave", "Suspended: too many requests"], ...]` | as assumed |
| SearXNG accepts only `xx` / `xx-YY` and answers 400 otherwise | `en-us-US` 400, `en-US` 200, `zh-hans` 400, `zh` 200, `uk-UA` 200 | as assumed; confirms the language fix |
| A format that is not enabled answers 403 | `format=rss` 403 | as assumed |
| `time_range` accepts `day` / `week` / `month` / `year` | all 200; `decade` 400 | as assumed |
| Page 1 holds enough results for `max_results` up to 20 | 23-34 results per page; `max_results=20` returned 20 | as assumed |
| `site:a OR site:b` narrows results to the given domains | 28 of 28 raw results on `djinni.co` / `jobs.dou.ua`; through SeekRelay 10 of 10 | as assumed |
| Internationalised domains work as punycode `site:` operators | `site:xn--d1abbgf6aiiy.xn--p1ai`: 30 of 30 results on the domain; `site:президент.рф`: 2 of 12. Result URLs come back in Unicode and match the punycode filter; through SeekRelay 5 of 5 | as assumed; confirms the punycode choice |
| `time_budget` stops a slow call | budget 0.3 s, call ended after 302 ms with `ProviderUnavailableError` "time budget ran out" | as assumed |
| PII guard blocks before any request | query with an e-mail address: CLI exit code 3, nothing sent | as assumed |
| Identical queries are served from the cache | cache hit in 0.05 ms | as assumed |

### Numbers

| Measurement | Value |
|---|---|
| Successful search through SeekRelay | 0.45-2.3 s, median about 1.0 s |
| Failed search (engines unresponsive, 2 attempts) | 1.7-2.9 s |
| Burst that triggered upstream blocking | about 7 searches in 10 s |
| Pace that kept working | one search every 15-20 s |
| SearXNG suspension after "too many requests" / "access denied" | 180 s (instance default) |
| SearXNG suspension after a CAPTCHA | 3600 s (instance default) |

Compared with the defaults: the 20 s per-request timeout (`SEEKRELAY_TIMEOUT`) is far
above real SearXNG latency, because SearXNG itself gives up on upstream engines after
8 s. For agents, `SEEKRELAY_TIME_BUDGET=10` to `15` leaves room for one fallback.

### Upstream engines

Queried one engine at a time (`engines=<name>`, query "python asyncio taskgroup"):

| Engine | Answer |
|---|---|
| bing | 10 results, 0.25 s |
| duckduckgo | 10 results, 0.66 s (earlier in the run: CAPTCHA) |
| yahoo | 7 results, 1.0 s |
| brave | 25 results, 1.5 s |
| wikipedia | 0 results (no article for this query; the engine answered) |
| google | access denied |
| qwant | access denied |

`mojeek` and `startpage` are not loaded in this image, so they could not be tested.
SearXNG ignores unknown names and uses its default engines instead; check a name with
`/config` first, and look at the engines that really answered.

With the default engine set, almost all results came from the `brave` engine:
`google cse` was suspended for most of the run and `duckduckgo` often asked for a CAPTCHA.

### Findings

- **Retries while upstream engines are suspended.** When every unresponsive engine is
  suspended or behind a CAPTCHA, the instance stays useless for 3 to 60 minutes. SeekRelay
  treated this as a transient `ProviderUnavailableError`: it retried SearXNG and tried it
  again on the next call, so every search in that period lost 1.7-2.9 s before falling
  back. *Fixed after this run:* the provider now raises `RateLimitError` with
  `retry_after=180` in this case, and the relay skips the instance for that long without
  retrying.
- **Request rate.** A private SearXNG suits scheduled jobs and occasional agent lookups,
  not bursts. Keep a paid provider behind it in `SEEKRELAY_PROVIDERS`.
- **Engine choice depends on the IP address.** Check the engines from the machine that
  runs SearXNG before pinning `SEARXNG_ENGINES`.
- **`SEARXNG_ENGINES` did not pin anything.** The provider sent `categories=general`
  together with `engines=...`, and SearXNG adds every engine of a requested category to
  an explicit list: `engines=brave,google cse` alone returned nothing from suspended
  engines, with `categories=general` it returned 10 results from `duckduckgo`. *Fixed
  after this run:* with pinned engines, web searches send only `engines`.

### Re-check after the fixes

Same instance, same day, with the two fixes above:

| Check | Before | After |
|---|---|---|
| `engines=["bing"]` | results from the default engines as well | 10 results, all from `bing` |
| Search while the pinned engine is suspended, backup provider behind SearXNG | 1.7-2.9 s per call (retry, then fallback) | first call 4 ms (one request, no retry), then 0 ms: SearXNG skipped for 180 s |

### Recommended engines (2026-10-30)

Same instance, `SEARXNG_ENGINES=brave,bing,duckduckgo,yahoo`, one search per engine
first, then the set:

| Check | Result |
|---|---|
| Each engine alone, sources verified | brave 10 results, 1.1 s; bing 10, 0.4 s; yahoo 7, 0.9 s; duckduckgo CAPTCHA |
| The set, 15 s between searches | 3 of 3 answered, 0.8-1.1 s, all four engines contributed |
| The set, burst of 12 without a pause | 12 of 12 answered, median 0.8 s, max 0.9 s |
| Engines that answered during the burst | bing 12, yahoo 12, brave 8, duckduckgo 2 |
| `SEARXNG_ENGINES` through the CLI with 2 domains, right after the burst | 5 results, all from `yahoo` and inside the filter |

`brave` and `duckduckgo` still drop out under load, but `bing` and `yahoo` kept the set
answering. For comparison, the default engines behaved differently between runs: one burst
stopped answering after about 7 searches, another kept answering for 15 searches because
`duckduckgo` showed no CAPTCHA that time (`brave` dropped out at search 12). One machine and
few runs: treat the set as a starting point, not a guarantee.

### Reproducing

```bash
cd deploy/searxng
cp .env.example .env && sed -i "s/change-me/$(openssl rand -hex 32)/" .env
docker compose up -d
export SEARXNG_BASE_URL=http://127.0.0.1:8888
seekrelay --providers searxng search "python asyncio taskgroup" -n 5
seekrelay --providers searxng search "python developer remote" \
    --include-domain djinni.co --include-domain jobs.dou.ua -n 10
```

Leave 15-20 s between searches, or the upstream engines start blocking the instance.

## Run of 2026-10-30: Tavily

| | |
|---|---|
| Service | Tavily API, free "Researcher" plan (1,000 credits a month) |
| Client | SeekRelay 0.2.0, the Tavily provider alone unless noted |
| Machine | The same Linux workstation |
| Volume | About 30 requests. Each search response reported `usage.credits: 1`. The `/usage` endpoint still showed 0 after the run, so the total could not be confirmed |
| Not triggered | HTTP 429, 432, 433, 434 |

### Assumptions compared with real responses

| Assumption in the code | Observed | Result |
|---|---|---|
| Response fields `results`, `answer`, `request_id`; results with `url`, `title`, `content`, `score` (float), `raw_content` | All present with these types; extra `follow_up_questions`, `images`, `usage`, `id` are ignored | as assumed |
| `language` is passed through | `uk`, `en-us`, `zh-hans`, `pt-br` all accepted | as assumed; no SearXNG-style 400 |
| `country` uses Tavily's lower-case names | All our names are valid | as assumed, but the table had only 47 of 166 countries. *Fixed after this run:* the table is complete, `ru` and `br` are accepted |
| `country` is sent only with `topic=general` | News search with `country="de"` worked with the parameter skipped | as assumed |
| Domain filters are native | 1 domain: 10 of 10; 2 domains: 10 of 10; `exclude_domains`: nothing leaked | as assumed |
| Internationalised domains work as punycode | Punycode: 5 of 5 on the domain, URLs returned in punycode. Unicode spelling: 0 results | as assumed; confirms the punycode choice |
| `published_date` is available | Only for news: 0 dated results on web search | wrong for web search. *Fixed after this run:* the provider sends `include_published_date`, and dates then appeared on 5 of 7 web results |
| `max_results` results come back | 2-5 for `max_results=5`, 11 for 20, 3 for 10 with an exclusion; the number varied between identical requests | it is an upper bound; documented now |
| `include_answer` | 534 characters, included as untrusted text by `to_llm_context()` | as assumed |
| `include_raw_content` | Filled for 2 of 2 results | as assumed |
| `/extract` merges pages and `failed_results` | 4 URLs: 3 pages (Markdown), 1 unknown host in `failed` | as assumed |
| 401 maps to `AuthenticationError` with cooldown and fallback | Bad key: served by the backup provider, cooldown 300 s | as assumed |
| Fallback in the CLI, `./.env` read automatically | SearXNG down: `ConnectError`, then served by Tavily | as assumed. *Changed after this run:* a `.env` file is read only with `--env-file` |
| Tavily blocks queries with personal data | A query with a made-up e-mail address was accepted (3 results) | **not confirmed on this plan.** `PIIGuard` is what protects such queries; the docs are corrected |

### Numbers

| Measurement | Value |
|---|---|
| Search through SeekRelay | 1.2-2.9 s, median 1.9 s (12 searches) |
| Search with an internationalised domain filter | 5.0 s (one search) |
| `depth="advanced"` | 3.9 s (one search) |
| Extract 4 URLs | 0.9 s |
| Extract 1 URL with `advanced=True`, already fetched | 0.16 s |

The client-side figures include the network and TLS; Tavily's own `response_time` for one
raw search was 0.99 s. `SEEKRELAY_TIME_BUDGET=10` to `15` also fits Tavily, with room for
one fallback.

## Run of 2026-10-31: Tavily, before the 0.2.0 release

| | |
|---|---|
| Service | Tavily API, free "Researcher" plan |
| Client | The built wheel in a clean virtual environment on Python 3.12: commit `25f3716` plus packaging changes, with the same `src/` |
| Machine | The same Linux workstation |
| Volume | About 30 requests. All traffic from the library went to `api.tavily.com` |
| Not covered | HTTP 429, 432, 433, 434 and retries; SearXNG and the Brave Search API |

### Behaviour after the security changes

| Check | Observed | Result |
|---|---|---|
| Search in English, Ukrainian, Russian news and Persian, with `depth="advanced"` and `include_raw_content` | All answered; raw text filled for 2 of 2 results; ZWNJ removed from Persian text as documented | as designed |
| Ordinary queries with the words `api key` and `password reset token` | Not blocked | as designed |
| Domain filters, now also applied on the client | One domain 5 of 5, `python.org` with subdomains 5 of 5, two domains 8 of 8, exclusion: nothing leaked. Cyrillic and punycode spellings of one domain: 5 of 5 and one cache entry | as designed |
| Extract 4 URLs | 3 pages, 1 unknown host in `failed`, Cyrillic URL percent-encoded in `to_llm_context()` | as designed |
| Real pages that discuss hidden text | 83 and 36 invisible characters in the extracted text, 0 in `to_llm_context()`; every `<` and `>` in the text escaped | as designed |
| Provider answer | 552 characters on their own lines inside `<provider_answer>` | as designed |
| `PIIGuard` on made-up data | E-mail, percent-encoded e-mail, card, IBAN, token, password and a token in an `extract` URL blocked; no request sent; values absent from the errors. An e-mail as a domain filter raised `ValueError` | as designed |
| Bad key with a backup behind it | HTTP 401, served by the backup, then the bad provider skipped by cooldown with no request | as designed |
| `time_budget=0.05` | Call ended after 51 ms | as designed |
| CLI | Text, JSON, LLM and extract output exit 0, personal data exit 3, a bad key exit 1. Without `--env-file`, a real `./.env` was ignored: exit 2. No control characters and no key in any output | as designed |
| `examples/agent_tool.py` | Answer, refusal and invalid-request text all returned | as designed |
| Cache hit | No request sent, `from_cache=True` | as designed, but `latency_ms` repeats the first call (1813 ms) instead of the hit |

### Numbers

| Measurement | Value |
|---|---|
| Search through SeekRelay | 1.1-3.5 s, median 2.1 s (15 searches, filters and `depth="advanced"` included) |
| Extract 4 URLs | 1.1 s |
| Extract 1 URL with `advanced=True`, already fetched | 0.17 s |

## Run of 2026-11-10: events and fallback, before the 0.3.0 release

| | |
|---|---|
| Service | Tavily API, free "Researcher" plan, and two local HTTP servers |
| Client | The working tree of 0.3.0 on Python 3.12, compared with 0.2.1 from PyPI |
| Volume | 3 searches and 1 extract of 2 URLs on Tavily (about 4 credits); requests with a made-up key cost nothing |
| Not covered | SearXNG and the Brave Search API; an exhausted quota in part of an `extract` (covered by tests only) |

| Check | Observed | Result |
|---|---|---|
| A made-up Tavily key first, the real one behind it | Events `failure` (401), `cooldown`, `provider_down`, `fallback`, `served`; the answer came from the real key and `to_llm_context()` marked it as a backup answer | as designed |
| The next search while the first provider is paused | Only `fallback` and `served`, no second `provider_down` | as designed |
| The same search again | One `served` event with `from_cache=True` | as designed |
| Extract 2 URLs | 2 pages, 0 failed, 0.43 s | as designed |
| `stats()` and `status()` after the run | The paused provider: 1 call, 1 failure, 1 cooldown, `down` with 296 s of cooldown left; the real one: 3 calls, 3 answers as backup, average 1346 ms | as designed |
| CLI search with `--format llm` | Exit 0, closed wrapper, nothing on stderr, no key in any output | as designed |
| A local server that never answers, a working one behind it, `timeout=1` | 0.2.1: answer after 2.53 s (the hung request was retried); 0.3.0: after 1.00 s | as designed |
| 100,000 searches with 202,000 events (fake providers) | Live objects unchanged, peak memory +0.1 MiB | as designed |

## Run of 2026-11-15: quotas and the cache file, before the 0.4.0 release

| | |
|---|---|
| Service | Tavily API, free "Researcher" plan; Exa API, free tier; an offline stand-in as the backup provider |
| Client | The working tree of 0.4.0 on Python 3.12 |
| Volume | Tavily: 2 searches (about 2 credits) and 11 calls of `GET /usage`. Exa: 4 searches and 1 request with a made-up key |
| Not covered | The Brave Search API (no key), SearXNG (not running) |

| Check | Observed | Result |
|---|---|---|
| `GET /usage` | `key.limit` is `null` on this plan; `account.plan_usage` and `plan_limit` (1000) carry the numbers, which `fetch_usage()` then uses | as designed |
| A quota one credit above the reported usage, then `sync_quotas()` | Count 4 of 5, a `quota_low` event at once (80%) | as designed |
| One search | Answered by Tavily, then `cooldown` and `provider_down` with `QuotaExceededError`, 5 of 5, a pause of 15.2 days to the 1st | as designed |
| The next search | Answered by the backup, attempt `Cooldown` | as designed |
| The cache file | Permissions `0600` | as designed |
| A new relay on the same file | Count 5 read from the file; the first query answered from the file (`from_cache=True`, no call); a new query: the pause applied again, answered by the backup | as designed |
| `GET /usage` after the searches | Still 4 after one search and after a unique query, polled for up to 4 minutes | Tavily's usage lags. `sync_quotas()` was changed to only raise the count: taking the lower number would have undone credits really spent |
| Exa: a plain search, 3 results | Docs, source and an article on the topic; every result had a snippet (240-1,279 characters, from highlights), a title and a `requestId`; 1.5 s | as designed |
| Exa: `topic=news`, `time_range=week` | 3 news items, all dated within the last week | as designed |
| Exa: `include_domains=["python.org"]` | 3 of 3 results on python.org, including the subdomains `docs.` and `discuss.` (sent as `python.org` and `*.python.org`) | as designed |
| Exa: a made-up key | HTTP 401 -> `AuthenticationError` | as designed |
| Exa through the CLI, `--providers exa --format llm` | Exit 0, closed wrapper, nothing on stderr, no key in any output | as designed |

## Run of 2026-12-03: SearXNG and Exa, before the 0.4.1 release

| | |
|---|---|
| Instance | `deploy/searxng` from this repository, image `searxng/searxng:2026.11.18-b867c56a5`, default engines, bound to `127.0.0.1:8888` |
| Client | The working tree of 0.4.1 on Python 3.12, cache off |
| Machine | The same Linux workstation |
| Volume | About 25 requests to SearXNG; Exa: 4 searches (about $0.03 at $0.007 each) |
| Not covered | Tavily and the Brave Search API |

### Fallback between SearXNG and Exa

Chain `searxng,exa`, a different query each time. For an answer that is really empty, the
`arxiv` engine was pinned and the query made of made-up words: SearXNG answered 200 with no
results and no unresponsive engines. For an unavailable instance, nothing listened on the
port.

| Check | Observed | Result |
|---|---|---|
| SearXNG alone through the CLI (`--providers searxng`) | Exit 0; 10 of 10 results with valid URLs, from `duckduckgo` and `google cse`; 3 results in text form in 0.8 s | as designed |
| Empty answer, `SEEKRELAY_FALLBACK_ON_EMPTY=false` | The empty answer is returned; Exa is not called (0 calls) | as designed |
| Empty answer, `SEEKRELAY_FALLBACK_ON_EMPTY=true` | Answered by Exa (5 results), attempt `searxng: EmptyResult` | as designed |
| SearXNG unavailable, `false` and `true` | Both answered by Exa (5 results) after one retry of SearXNG, 1.6-2.2 s; attempt `ProviderUnavailableError` | as designed |
| A result URL without a host | The `brave` engine returned `http:///go/v1/...`; SeekRelay drops such results | as designed |

### A Cyrillic domain filter

A new measurement with a neutral site: `кц.рф` (`xn--j1ay.xn--p1ai`), the coordination
centre that runs the `.ru` and `.рф` zones.

| Check | Observed | Result |
|---|---|---|
| SearXNG, `site:xn--j1ay.xn--p1ai` | 29 of 45 results on the domain | punycode works |
| SearXNG, `site:кц.рф` | 20 of 20 on the domain, while `brave` and `duckduckgo` were not answering | the Unicode spelling works on this instance too; in October, on another domain, it found 2 of 12 |
| `include_domains=["кц.рф"]` through SeekRelay | Stored as `xn--j1ay.xn--p1ai`. SearXNG: 5 of 5 on the domain, URLs in Unicode, 0.25 s. Exa: 5 of 5, URLs in punycode, 1.2 s | as designed: the filter matches both spellings |

### Hardened compose file

Image pinned by version and digest, settings mounted read-only, `cap_drop: ALL`,
`no-new-privileges`. Checked on a fresh copy of the shipped files (a new container, the
repository's `settings.yml`, files owned by the user as after `git clone`) and on the
existing `deploy/searxng`.

| Check | Observed | Result |
|---|---|---|
| JSON after the first start and after a restart | HTTP 200 with results, both times, in both folders | adopted |
| The container process | root without capabilities (`CapEff` 0), `NoNewPrivs` 1 | as designed |
| The settings files on the host | Unchanged. With files not owned by uid 977, the log shows `chown: ... Read-only file system` | harmless |
| An empty settings folder | The container cannot create `settings.yml` and restarts in a loop | not supported, documented |
| The same with `user: "977:977"` | Also works; the log warns that the folder is not owned by `searxng` | not adopted |

### Findings

- **Engines that need a contact address.** This image does not load `wikipedia`,
  `wikidata` and `openstreetmap` without `general.contact_url`. Web search does not need
  them; `docs/DEPLOY_SEARXNG.md` says how to turn them on.
- **Bursts.** After about 10 requests in a few minutes `brave` answered "too many requests"
  and `duckduckgo` asked for a CAPTCHA, as in October; `google cse` kept answering.

## Run of 2026-12-16: provider `local` and Tavily extract, before the 0.5.0 release

| | |
|---|---|
| Client | SeekRelay at commit `7f83eeb` (an earlier run at `33a6ff5`, before the masking change below), Python 3.12, extra `extract` |
| Pages | 20 public URLs: Wikipedia (English, Ukrainian), documentation (Python, MDN, RFC 9110, PyPI, GitHub), arXiv, news front pages (BBC, The Guardian, Reuters, The New York Times, The Economist), Hacker News, gov.uk, dou.ua, a blog, Stack Overflow, Real Python, example.com |
| Runs | `local` alone, `local` with links and images, Tavily alone, `local` then Tavily; markdown, default settings otherwise |
| Volume | 10 Tavily credits over both runs (4 for each Tavily-alone run of 17 pages, 1 for each run of `local` then Tavily) |

### What came back

| | `local` alone | Tavily alone | `local` then Tavily |
|---|---|---|---|
| Pages | 14 of 20 | 17 of 20 | 17 of 20: 14 from `local`, 3 from Tavily |
| Failures | `http_403` 5, `robots_disallowed` 1 (Reuters) | 3, Tavily's message `Validation Error: Invalid URL format` (The Guardian, Reuters, The New York Times) | The Guardian and The New York Times (Tavily's message after `local`'s `http_403`), Reuters `robots_disallowed` (not handed on) |
| Time for 20 URLs | 4.3 s (14.5 s in the first run) | 2.8 s | 2.6 s |
| Credits | 0 | 4 | 1 |

### Text compared with Tavily's

Share of the words (three letters or more, case ignored) of one text found in the other:

| Page | `local` characters | Tavily characters | Tavily's words in `local` | `local`'s words in Tavily |
|---|---|---|---|---|
| Wikipedia "River" | 46,103 | 154,720 | 0.48 | 1.00 |
| Wikipedia "Київ" | 132,992 | 128,798 | 0.98 | 1.00 |
| Python docs, asyncio tasks | 45,246 | 56,849 | 0.93 | 0.97 |
| RFC 9110 | 5,940 | 6,400 | 0.96 | 0.84 |
| arXiv abstract | 4,279 | 4,097 | 0.83 | 1.00 |
| GitHub repository | 3,534 | 4,213 | 0.93 | 0.98 |
| gov.uk section | 3,019 | 4,233 | 0.58 | 0.99 |
| PyPI project | 6,791 | 31,914 | 0.61 | 0.75 |
| MDN, status 404 | 2,515 | 10,420 | 0.28 | 0.99 |
| Cloudflare blog front page | 4,168 | 547 | 0.64 | 0.10 |
| Hacker News front page | 3,826 | 14,324 | 0.19 | 0.24 |
| BBC News front page | 694 | 7,912 | 0.03 | 0.31 |
| dou.ua front page | 1,724 | 13,702 | 0.05 | 0.26 |
| example.com | 179 | 958 | 0.17 | 1.00 |

- On articles and documentation `local` returns the main text, and nearly all of it is in
  Tavily's text as well. Tavily's text is longer because it keeps menus, link lists and, on
  Wikipedia, the references.
- Front pages that are lists of links (BBC, dou.ua, Hacker News) give little main text to
  `local`; Tavily returns the lists.
- Sites that answer 403 to a plain HTTP client (Stack Overflow, Real Python, The Economist)
  came back through Tavily.

### Masking

| Run | Labels in the 14 pages of `local`, links and images on | Labels in Tavily's 17 pages |
|---|---|---|
| Rules of the query guard (`33a6ff5`) | 284 `[PHONE]` (links and images off: 20 `[PHONE]`, 2 `[CARD]`) | 111 `[PHONE]`, 3 `[EMAIL]`, 1 `[CARD]` |
| Rules for pages (`7f83eeb`) | 1 `[PHONE]` (a number range `30000-35000`), also with links and images off | 3 `[PHONE]`, 3 `[EMAIL]` |

With the query rules, ISBNs, web archive dates and file names inside link addresses, lists of
footnote numbers and a row of calendar days were masked. *Changed after this run:* page masking
leaves numbers inside web addresses, ISBNs and ISSNs, runs with more than one single-digit
group, and card numbers in groups shorter than four digits ([EXTRACTION.md](EXTRACTION.md#masking-personal-data)).

### Findings

- **Image addresses.** Found in review before this run: trafilatura takes an image's address
  from `data-src`, `srcset` and similar attributes before `src`, so a `javascript:` address
  there passed the check on `src`. *Fixed:* the address written into the text is checked.
- **Tavily refuses some news sites** with `Validation Error: Invalid URL format` for a valid
  URL; the message is Tavily's own and is returned as the page's error.
