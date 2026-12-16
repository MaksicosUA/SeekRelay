# Page extraction

`extract` turns a list of URLs into the text of each page. Two providers can do it:

- **`local`** fetches and reads the pages in your own process: no key, no cost, no third party.
  It needs the optional extra: `pip install "seekrelay[extract]"` (it adds trafilatura and
  lxml). Without the extra, `local` is skipped like a provider without a key.
- **Tavily** fetches the pages on its servers and costs credits.

With the extra installed, `local` is tried first and Tavily gets only the URLs `local` could
not deliver, for the reasons you allow ([Fallback to Tavily](#fallback-to-tavily)).

```python
async with SeekRelay.from_env() as relay:
    response = await relay.extract(["https://docs.python.org/3/library/asyncio.html"])
    page = response.pages[0]
    page.title, page.description, page.outline, page.content
```

This document describes what `local` returns, what it removes and why, what you can switch
in the configuration, and what you can still change with your own code afterwards. Every
setting below is an environment variable (also in a `.env` file you name with `--env-file`
or `env_file=`) and a `LocalProvider(...)` argument; see also
[CONFIGURATION.md](CONFIGURATION.md).

## What a page contains

By default a page is its **text only**, in markdown, with a short header:

```markdown
# asyncio — Asynchronous I/O
> asyncio is a library to write concurrent code using the async/await syntax.

## Contents
- asyncio — Asynchronous I/O
  - High-level APIs
  - Low-level APIs

---

# asyncio — Asynchronous I/O
The text of the page, with its own headings ...
```

- **Header** (`SEEKRELAY_EXTRACT_OUTLINE`, on by default): the page title, its description
  (from `<meta name="description">` and similar tags) and a table of contents built from the
  headings of the main text, then `---`. Menus, footers and sidebars are not part of the main
  text and do not appear in the contents. `SEEKRELAY_EXTRACT_OUTLINE_DEPTH` sets the deepest
  heading level shown: `1` to `6`, or `auto` (default) for every level the page has.
  Their text is written as text: markdown characters in it (`[`, `]`, `<`, `*` and the like)
  are escaped, as in the main text. The `title`, `description` and `outline` fields keep the
  page's own text.
- **Text**: the visible main text of the page with its headings, lists and tables.
- **Links** (`SEEKRELAY_EXTRACT_LINKS`, off by default): off, a link keeps its text only; on,
  it stays as `[text](https://...)`.
- **Images** (`SEEKRELAY_EXTRACT_IMAGES`, off by default): off, images are left out; on, they
  stay as `![alt](https://...)`.
- Addresses of links and images are made absolute against the URL the page was finally
  fetched from.
- `format="text"` gives plain text: no header, no links, no images, whatever the settings.

| Setting | Default | What it does |
|---|---|---|
| `SEEKRELAY_EXTRACT_OUTLINE` | `true` | Title, description and table of contents before the text |
| `SEEKRELAY_EXTRACT_OUTLINE_DEPTH` | `auto` | Deepest heading level in the table of contents, `1`-`6` |
| `SEEKRELAY_EXTRACT_LINKS` | `false` | Keep links as `[text](url)` |
| `SEEKRELAY_EXTRACT_IMAGES` | `false` | Keep images as `![alt](src)` |
| `SEEKRELAY_EXTRACT_UNSAFE_URLS` | `false` | Keep links and images with non-web addresses ([below](#always-removed-for-safety)) |

Links make text longer: the English Wikipedia article "River" is about 45,000 characters as
text and about 103,000 with its 651 links and 31 images.

### Page fields

Besides `content`, each `ExtractedPage` carries what is known about the page. They are set
in any format and whatever the header setting, so you can search or sort by them.

| Field | Meaning |
|---|---|
| `url` | The URL you asked for |
| `final_url` | The URL after redirects |
| `title` | The page title as found by the extractor |
| `description` | The page's own description of itself |
| `outline` | Every heading of the main text as `(level, text)`, in page order |
| `published_at` | A publication date if one was found; treat it as a hint, home pages often show a random date |
| `fetched_at` | When the page was fetched (UTC) |
| `content_sha256` | Hash of `content`, to tell two fetches apart |
| `signals` | What the site says about the use of the page ([below](#signals)) |
| `provider` | Who delivered the page: `local` or `tavily` |

Tavily pages fill `url`, `content` and `provider`; the other fields stay empty.

### Signals

`signals` reports, as stated and never interpreted, what the site says about crawlers and text
and data mining:

| Key | Value |
|---|---|
| `robots.txt` | `allowed` (the site has a robots.txt and it allows the URL), `no_file` (none), `not_checked` (robots.txt is switched off) |
| `header:x-robots-tag` | The `X-Robots-Tag` response header, repeats joined by `, ` |
| `header:tdm-reservation`, `header:tdm-policy` | TDMRep headers |
| `meta:robots`, `meta:seekrelay` | `<meta name="robots">` and our own crawler name |
| `meta:tdm-reservation`, `meta:tdm-policy` | TDMRep `<meta>` tags |

What a signal allows is your decision: the library fetches the page and tells you what the
site said.

## Always removed, for safety

Two things are removed whatever the settings, because they protect whoever reads the text
next, a person or a model.

**Hidden elements.** Text a reader of the page does not see is a common place to hide
instructions for a model ("ignore your previous instructions ..."). Before the text is
extracted, these are removed:

- elements with the `hidden` attribute (also `hidden="until-found"`) or `aria-hidden="true"`;
- elements whose inline `style` has `display:none`, `visibility:hidden` or
  `visibility:collapse`, also written with CSS comments or escapes;
- closed `<dialog>`, `<noscript>`, `<template>`, `<script>`, `<style>` and HTML comments;
- reader comments (they are not part of the page's own text).

Text hidden by an external style sheet or by JavaScript cannot be seen without running a
browser and stays in the text: treat page text as untrusted in any case (`to_llm_context()`,
[SECURITY.md](SECURITY.md)).

**Non-web addresses** in links and images, when links or images are on. A link to
`javascript:`, `vbscript:`, `data:`, `file:` or any scheme other than `http`, `https` and
`mailto` keeps its text only, and an image that is not `http` or `https` is left out. Tabs and
line breaks inside the scheme do not hide it (`java&#9;script:` counts as `javascript:`).
The address checked is the one that ends up in the text, wherever the page put it: `href`,
`src`, lazy-loading attributes such as `data-src`, or `srcset`. Markdown holding such an address is dangerous to render: a click runs a script or opens a local
file. `SEEKRELAY_EXTRACT_UNSAFE_URLS=true` keeps them, for example to archive pages exactly;
do not render such text.

## Changing the text with your own code

The library returns the page as described above and does not guess what you need it for.
If you need less, remove it after the call; each of these is one line of plain Python:

```python
import re

text = page.content
text = text.partition("\n\n---\n\n")[2] or text  # drop the header (outline on)
text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)  # drop images
text = re.sub(r"(?<!!)\[([^\]]*)\]\([^)]*\)", r"\1", text)  # links to their text
```

Simpler still is to set the switch in the configuration and get the text you want directly.

## `to_llm_context()`

`content` stays exactly as described above. `to_llm_context()` returns one text block for
the pages (any provider: Tavily's markdown has links and images too) and for search results
(`snippet`, `raw_content`, Tavily's `answer` and titles), with these changes:

- **Images** become `[image: alt]` (`[image]` without alt text). The alt text stays, the
  address goes (if the text is shown by something that renders markdown, an image is fetched
  by itself, and its address can carry data).
- **Links** become `text (url)`, with the URL percent-encoded like every other URL in the
  block: the address stands next to the text.
- What still looks like markdown after this, for example a link nested deeper than the
  rules read, is broken up: `![` becomes `! [` (unless images are kept) and `](` becomes
  `] (` (unless links are kept).

Settings, for the library and the CLI (`--format llm`):

| Setting | Default | Values |
|---|---|---|
| `SEEKRELAY_LLM_IMAGES` | `false` | `true` keeps images as `![alt](src)` |
| `SEEKRELAY_LLM_LINKS` | `rewrite` | `rewrite`: `text (url)`; `text`: the link text only; `keep`: `[text](url)` as it came |

With `text`, an e-mail or phone link keeps its address, because the address is the
information itself: `[Write to us](mailto:info@example.com)` becomes
`Write to us (info@example.com)`, `[Call](tel:+380441234567)` becomes `Call (+380441234567)`.
Other addresses are dropped. (The addresses themselves are masked unless
`SEEKRELAY_ALLOW_PII=true`, see [Masking personal data](#masking-personal-data).)

The same choice per call: `response.to_llm_context(images=True, links="text")`. An argument
that is not given takes the value from the configuration of the `SeekRelay` that returned the
response (`SeekRelay.from_env()`, `SeekRelay(llm_images=, llm_links=)`), else the defaults.

Only the part of each page that goes into the block is rewritten, at most
`max_chars_per_page` characters, so a large page costs no more time than a small one.
Everything else in the block stays: invisible characters removed, lookalikes made ASCII, all
text escaped, the whole block marked untrusted
([SECURITY.md](SECURITY.md#prompt-injection-guidance-for-agent-builders)). With `images=True`
or `links="keep"` the markdown comes as it was on the page.

## Masking personal data

On by default. E-mail addresses, payment card numbers, IBANs, secrets (API keys, tokens,
passwords), Ukrainian tax numbers and phone numbers in the returned pages and search results
are replaced with `[EMAIL]`, `[CARD]`, `[IBAN]`, `[SECRET]`, `[TAX_ID]`, `[PHONE]`.
`SEEKRELAY_ALLOW_PII=true` (`SeekRelay(allow_pii=True)`) returns the text as it is.

| Setting | Default | Values |
|---|---|---|
| `SEEKRELAY_ALLOW_PII` | `false` | `false`: personal data is masked; `true`: the text is returned as it is |

Masked fields:

- pages (`extract`, any provider): `content`, `title`, `description` and `outline`;
- search results (any provider): `title`, `snippet`, `raw_content` and Tavily's `answer`.

Everything built from them, `to_llm_context()` included, has the masked text.

```markdown
Write to [EMAIL] or call [PHONE]. Card for donations: [CARD].
```

The rules are those of the PII guard for queries ([SECURITY.md](SECURITY.md#pii-guard-details)),
applied to the text as it is, after invisible characters are removed from it (they could split
an address so that no rule sees it). An e-mail address is replaced whole, domain included; of a
`password=...` only the value is. Numbers that only look like a phone or a card stay:

- numbers inside a web address (`https://...`: ids, dates, file names), while a `tel:` link and
  an e-mail address or a secret in an address are masked;
- an ISBN or ISSN;
- a run with more than one group of a single digit (`1 2 3 4 5`);
- a card number in groups shorter than four digits (`19 20 21 22`); the query guard reads such
  groups as a card.

On 14 public pages (Wikipedia, documentation, news) with links and images on, these rules left
one number range (`30000-35000`) masked as a phone, where the query rules masked 284 numbers.

What the masking does not do:

- names, postal addresses, passport and other ID numbers are not found;
- spellings that only the query guard's normalisation reveals stay: `info [at] example [dot] com`
  with spaces, full-width digits, percent-encoded or base64-encoded values;
- the phone rule still takes some long numbers for phones (a number range, an order number), and
  a number in one piece that passes a card check is masked as `[CARD]`;
- `content_sha256` is the hash of the masked text.

The masking is linear in the text: about 25 ms for a long article (45,000 characters) and
250 ms for 500 KB of text; large pages are masked outside the event loop. An entry of a shared
cache file (`cache_path`) written without masking is masked when it is read.
`PIIGuard(detect_phones=True).redact(text)` masks any text the same way (`PIIGuard().redact`
leaves phone numbers, like the query guard). `scan` may still find a kind in masked text: it
also reads the numbers listed above.

## robots.txt

`local` obeys each site's robots.txt by default (`SEEKRELAY_RESPECT_ROBOTS`,
`LocalProvider(respect_robots=)`), as RFC 9309 describes:

- robots.txt is fetched through the same guarded fetcher as the pages ([Safe
  fetching](#safe-fetching)); at most 500 KiB of it is read;
- the group for our crawler name `seekrelay` is used, else the `*` group; the longest
  matching rule wins and `Allow` wins a tie; `*` and a final `$` work as in the RFC;
- every redirect of a page is checked against the robots.txt of the site it goes to;
- a 4xx answer means there is no robots.txt: everything is allowed;
- a 429 or 5xx answer, a timeout, a network or TLS error, more than five redirects or a bad
  redirect mean the file could not be read: the URL fails with `robots_unreachable`;
- answers are kept per site (scheme, host, port) for an hour, a failure for 60 seconds, for at
  most 256 sites.

A URL refused by robots.txt (`robots_disallowed`, `robots_unreachable`) is never handed to
Tavily: that would ignore the site's wish through someone else's servers.

## Safe fetching

`local` downloads pages chosen by whoever wrote the URL list, possibly a model reading
untrusted text. The fetcher assumes the URL, the DNS answer and the server are hostile:

| Risk | What `local` does |
|---|---|
| A name pointing at an internal address (`127.0.0.1`, `10.0.0.0/8`, `169.254.169.254`, `::1`, ...) | Every resolved address is checked; one that is not public refuses the URL (`blocked_address`) |
| DNS answering differently between the check and the connection | The check runs where the socket is opened, on the address actually connected to |
| IPv4 hidden in IPv6 (`::ffff:`, NAT64, 6to4, Teredo), numeric spellings (`2130706433`, `127.1`) | The embedded address is checked; 6to4 and Teredo are refused |
| A redirect to an internal address, another scheme or another port | Redirects are followed one at a time, at most 5, and every hop passes all checks (`blocked_*`, `too_many_redirects`) |
| Proxies from the environment | Not used: a plain connection pool, not an `httpx.AsyncClient` |
| Other services on public addresses (Redis, SMTP) | Ports 80 and 443 only (`SEEKRELAY_FETCH_PORTS`) |
| A compression bomb or an endless body | gzip and deflate only, unpacked with a hard limit (`SEEKRELAY_FETCH_MAX_MB`, 4 MiB); one time limit for the whole download (`SEEKRELAY_TIMEOUT`) |
| Not a web page (PDF, images, JSON) | Only `text/html`, `application/xhtml+xml`, `text/plain` (`not_html`) |
| A page built to hang the parser | Parsing runs in a separate thread, 10 seconds per page, 4 at a time |
| Leaks | No cookies, no credentials; `User-Agent: seekrelay/<version>`; failure messages carry a short code, never the URL, host or address |
| TLS | Certificates are always checked, by the host name in the URL |

## When a page fails

A URL that cannot be delivered lands in `response.failed` with a short code; the other pages
still come back, and the call itself fails only on a bad request.

| Code | Meaning |
|---|---|
| `blocked_url`, `blocked_address`, `blocked_port` | The URL, an address it resolves to or its port is not allowed |
| `robots_disallowed`, `robots_unreachable` | robots.txt forbids the URL, or could not be read |
| `bad_redirect`, `too_many_redirects` | A redirect without a usable `Location`, or more than 5 |
| `http_<status>` | The server answered with that status |
| `not_html`, `too_large`, `bad_encoding` | Not a web page, over the size limit, or a body that does not decode |
| `timeout`, `network_error`, `tls_error` | The download ran out of time, the connection failed, or the certificate was refused |
| `interstitial` | A challenge or "enable JavaScript" page instead of the content |
| `empty` | No text left after extraction |
| `extract_timeout`, `extract_error` | Parsing took longer than 10 seconds, or the parser failed on the page |

A 429 answer with a `Retry-After` of at most 5 seconds is waited out once
(`SEEKRELAY_FETCH_RETRY_429`, `0` turns it off).

### Fallback to Tavily

A failed URL goes on to the next provider that can extract (Tavily) only for the codes in
`SEEKRELAY_EXTRACT_FALLBACK`. The default list holds failures another fetcher may get past:
`http_401`, `http_403`, `http_429`, `http_5xx`, `timeout`, `not_html`, `too_large`,
`bad_encoding`, `bad_redirect`, `empty`, `interstitial`, `extract_timeout`, `extract_error`.
`none` keeps every failure local; `default,tls_error` extends the list. `blocked_*` and
`robots_*` are never handed on, and naming them is a configuration error. The answers come
back as one response in the order of the URLs; `providers` lists who delivered pages, and
Tavily's credits are counted only for the URLs it was sent.

## Limitations

- No JavaScript: pages that build their text in the browser come back `empty` or
  `interstitial`, and some go on to Tavily.
- Text hidden by external style sheets stays in the text (see above).
- The extractor drops image captions (`<figcaption>`). Tracking pixels stay when images are
  on, because they are on the page.
- Pages nested deeper than 255 levels are cut by the parser and usually come back `empty`.
- Pages are not cached: they change, and a cache would keep other people's text.
