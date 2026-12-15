"""Obey a site's robots.txt (RFC 9309) before provider ``local`` fetches a page from it.

- robots.txt is downloaded by the same guarded :class:`~seekrelay._webfetch.PageFetcher` as
  the pages (public addresses only, redirects checked hop by hop, size and time limits), never
  by ``urllib.robotparser``, which opens its own connection past every check.
- Answers follow RFC 9309, section 2.3.1, choosing the safe side where it allows a choice:

  ================================= ==================================================
  2xx                               the rules are read; at most 500 KiB of the file
                                    (the least the RFC asks a crawler to read)
  4xx (429 excepted)                there is no robots.txt: everything is allowed
  429, 5xx, timeout, network or TLS ``robots_unreachable``: nothing is fetched
  error, broken body, more than
  five redirects, a bad redirect
  a hop to a refused address        the ``blocked_*`` code of that hop
  ================================= ==================================================

- Rules are matched as RFC 9309 says, not as ``urllib.robotparser`` does: the group of our
  product token (``seekrelay``), else the ``*`` group; the longest matching rule wins and
  ``Allow`` wins a tie; ``*`` stands for any characters and a final ``$`` ends the path.
  The matcher has no backtracking: each rule costs one pass over the path.
- Answers are kept per origin (scheme, host, port) for a limited time, for a limited number
  of origins and a limited total size. Concurrent pages of one site share one download.

Refusals raise :class:`~seekrelay._webfetch.FetchError` with ``robots_disallowed`` or
``robots_unreachable``; messages carry no URL, host or address. A URL that may be fetched gets
``"allowed"`` (the site has a robots.txt) or ``"no_file"`` (it answered 4xx).
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import quote

import httpx

from ._webfetch import FetchError, PageFetcher

__all__ = [
    "DEFAULT_ROBOTS_TTL",
    "NO_FILE",
    "PRODUCT_TOKEN",
    "ROBOTS_ALLOWED",
    "ROBOTS_MAX_BYTES",
    "RobotsChecker",
    "RobotsRules",
    "parse_robots",
]

PRODUCT_TOKEN = "seekrelay"
ROBOTS_ALLOWED = "allowed"  # the site has a robots.txt and it allows the URL
NO_FILE = "no_file"  # robots.txt answered 4xx: there is none
ROBOTS_MAX_BYTES = 500 * 1024
DEFAULT_ROBOTS_TTL = 3600.0  # seconds an answer about a site is kept
UNREACHABLE_TTL = 60.0  # seconds a refusal (unreachable, blocked) is kept
DEFAULT_MAX_SITES = 256
DEFAULT_MAX_CACHE_BYTES = 8 * 1024 * 1024
_RULE_OVERHEAD = 64  # bytes counted per rule on top of its pattern
_THREAD_RULES = 512  # match off the event loop above this many rules
_THREAD_BYTES = 64 * 1024  # parse off the event loop above this size

_TOKEN_RE = re.compile(r"[a-z_-]+")
_ESCAPE_RE = re.compile(r"%[0-9a-fA-F]{2}")
_ASCII_SAFE = "".join(chr(code) for code in range(0x21, 0x7F))  # printable ASCII, no space
_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")


@dataclass(frozen=True, slots=True)
class _Rule:
    allow: bool
    pattern: str  # normalised, may end with "$"


class RobotsRules:
    """The rules of one robots.txt that apply to one product token."""

    __slots__ = ("_rules", "size")

    def __init__(self, rules: list[_Rule] | None = None) -> None:
        # Longest first, Allow before Disallow at the same length: the first match decides.
        # Repeats are dropped: a file of one rule copied 30,000 times costs one rule.
        unique = dict.fromkeys(rules or ())
        self._rules = sorted(unique, key=lambda r: (-len(r.pattern), not r.allow))
        self.size = sum(len(r.pattern) + _RULE_OVERHEAD for r in self._rules)

    def __len__(self) -> int:
        return len(self._rules)

    def allows(self, path: str) -> bool:
        """True when ``path`` (the URL's path and query, percent-encoded) may be fetched."""
        if not path.startswith("/"):
            path = "/" + path
        path = _normalise(path)
        if path == "/robots.txt":
            return True  # RFC 9309, 2.2.2: always allowed
        for rule in self._rules:
            if _matches(rule.pattern, path):
                return rule.allow
        return True


def parse_robots(text: str, token: str = PRODUCT_TOKEN) -> RobotsRules:
    """The rules in ``text`` for ``token``: its own groups, else the ``*`` groups, else none.

    Every group naming the token counts (RFC 9309, 2.2.1); a matching group without rules
    allows everything. Lines without a colon, unknown keys and rules before the first
    ``user-agent`` line are ignored.
    """
    token = token.lower()
    own: list[_Rule] = []
    anyone: list[_Rule] = []
    own_found = anyone_found = False
    agents: set[str] = set()
    rules: list[_Rule] = []
    in_rules = False

    def close_group() -> None:
        nonlocal own_found, anyone_found
        if token in agents:
            own_found = True
            own.extend(rules)
        if "*" in agents:
            anyone_found = True
            anyone.extend(rules)

    for raw in text.removeprefix("\ufeff").splitlines():
        line = raw.split("#", 1)[0]
        key, colon, value = line.partition(":")
        if not colon:
            continue
        key = key.strip().lower()
        value = value.strip()
        if key == "user-agent":
            if in_rules:
                close_group()
                agents, rules, in_rules = set(), [], False
            agent = value.lower()
            if agent.startswith("*"):
                agents.add("*")
            elif found := _TOKEN_RE.match(agent):
                agents.add(found.group())
        elif key in ("allow", "disallow"):
            if not agents:
                continue
            in_rules = True
            if value:  # an empty rule matches nothing
                if not value.startswith(("/", "*")):
                    value = "/" + value
                rules.append(_Rule(allow=key == "allow", pattern=_normalise(value)))
    if agents:
        close_group()
    if own_found:
        return RobotsRules(own)
    return RobotsRules(anyone if anyone_found else None)


def _normalise(value: str) -> str:
    """The form both a rule and a path are compared in (RFC 9309, 2.2.2).

    What is not printable ASCII is percent-encoded as UTF-8; an escape of an unreserved
    character (letters, digits, ``-._~``) is decoded, so ``/%61dmin`` is ``/admin``; other
    escapes stay, upper-cased (``%2F`` is not ``/``).
    """
    value = quote(value, safe=_ASCII_SAFE, errors="surrogatepass")
    return _ESCAPE_RE.sub(_unescape, value)


def _unescape(match: re.Match[str]) -> str:
    char = chr(int(match.group()[1:], 16))
    return char if char in _UNRESERVED else match.group().upper()


def _matches(pattern: str, path: str) -> bool:
    """Whether ``pattern`` (``*`` any characters, a final ``$`` the end) matches ``path``.

    Pieces between stars are found leftmost, one after the other: for patterns with only
    ``*`` that is exact and needs no backtracking.
    """
    anchored = pattern.endswith("$")
    if anchored:
        pattern = pattern[:-1]
    if "*" not in pattern:
        return path == pattern if anchored else path.startswith(pattern)
    first, *middle, last = pattern.split("*")
    if not path.startswith(first):
        return False
    pos = len(first)
    for piece in middle:
        if piece:
            found = path.find(piece, pos)
            if found < 0:
                return False
            pos = found + len(piece)
    if anchored:
        return len(path) - len(last) >= pos and path.endswith(last)
    return path.find(last, pos) >= 0


@dataclass(frozen=True, slots=True)
class _Answer:
    rules: RobotsRules | None  # None with an error
    error: str | None
    expires: float
    found: bool = True  # False: robots.txt answered 4xx

    @property
    def size(self) -> int:
        return _RULE_OVERHEAD + (self.rules.size if self.rules is not None else 0)


class RobotsChecker:
    """Answers "may this URL be fetched?" from the site's robots.txt, with a bounded cache.

    Pass :meth:`check` as ``check=`` to :meth:`PageFetcher.fetch`, so every redirect hop is
    checked against the robots.txt of its own site.

    Args:
        fetcher: Downloads robots.txt; the same guarded fetcher as the pages.
        token: Product token looked up in ``user-agent`` lines.
        ttl: Seconds an answer about a site is kept.
        unreachable_ttl: Seconds a refusal (``robots_unreachable``, ``blocked_*``) is kept.
        max_sites: Sites kept at most; the least recently used goes first.
        max_cache_bytes: Rough limit for the rules kept for all sites together.
        clock: Monotonic seconds; an injection point for tests.
    """

    def __init__(
        self,
        fetcher: PageFetcher,
        *,
        token: str = PRODUCT_TOKEN,
        ttl: float = DEFAULT_ROBOTS_TTL,
        unreachable_ttl: float = UNREACHABLE_TTL,
        max_sites: int = DEFAULT_MAX_SITES,
        max_cache_bytes: int = DEFAULT_MAX_CACHE_BYTES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not _TOKEN_RE.fullmatch(token.lower()):
            raise ValueError("token must be letters, '_' or '-'")
        if not (ttl >= 0 and unreachable_ttl >= 0):
            raise ValueError("ttl and unreachable_ttl must be 0 or more")
        if max_sites < 0 or max_cache_bytes < 0:
            raise ValueError("max_sites and max_cache_bytes must be 0 or more")
        self._fetcher = fetcher
        self._token = token.lower()
        self._ttl = float(ttl)
        self._unreachable_ttl = float(unreachable_ttl)
        self._max_sites = max_sites
        self._max_bytes = max_cache_bytes
        self._clock = clock
        self._answers: OrderedDict[str, _Answer] = OrderedDict()
        self._bytes = 0
        self._loading: dict[str, asyncio.Future[_Answer]] = {}

    async def check(self, url: str) -> str:
        """``"allowed"`` or ``"no_file"`` if ``url`` may be fetched; else :class:`FetchError`."""
        try:
            target = httpx.URL(url)
        except (httpx.InvalidURL, TypeError):
            raise FetchError("blocked_url") from None
        if target.scheme not in ("http", "https") or not target.raw_host:
            raise FetchError("blocked_url")
        port = target.port or (443 if target.scheme == "https" else 80)
        site = f"{target.scheme}://{target.raw_host.decode('ascii').lower()}:{port}"
        answer = await self._answer(site)
        if answer.error is not None:
            raise FetchError(answer.error)
        status = ROBOTS_ALLOWED if answer.found else NO_FILE
        rules = answer.rules
        if rules is None or not len(rules):
            return status
        path = target.raw_path.decode("ascii")
        if len(rules) > _THREAD_RULES:
            allowed = await asyncio.to_thread(rules.allows, path)
        else:
            allowed = rules.allows(path)
        if not allowed:
            raise FetchError("robots_disallowed")
        return status

    def clear(self) -> None:
        """Forget every kept answer."""
        self._answers.clear()
        self._bytes = 0

    # ------------------------------------------------------------------ internals

    async def _answer(self, site: str) -> _Answer:
        kept = self._answers.get(site)
        if kept is not None:
            if kept.expires > self._clock():
                self._answers.move_to_end(site)
                return kept
            self._forget(site)
        loading = self._loading.get(site)
        if loading is None:
            loading = asyncio.ensure_future(self._load(site))
            self._loading[site] = loading
            loading.add_done_callback(lambda done: self._loaded(site, done))
        # Shielded: one page giving up (its own timeout, a cancelled call) must not cancel the
        # download that other pages of the site are waiting for. It ends by the fetch timeout.
        return await asyncio.shield(loading)

    async def _load(self, site: str) -> _Answer:
        try:
            fetched = await self._fetcher.fetch(
                f"{site}/robots.txt", max_bytes=ROBOTS_MAX_BYTES, accept=None, truncate=True
            )
        except FetchError as exc:
            return self._refusal(exc)
        text = fetched.body.decode("utf-8", "replace")
        if fetched.truncated:  # the last line may be cut in half: drop it
            text = text[: text.rfind("\n") + 1]
        if len(fetched.body) > _THREAD_BYTES:
            rules = await asyncio.to_thread(parse_robots, text, self._token)
        else:
            rules = parse_robots(text, self._token)
        return _Answer(rules=rules, error=None, expires=self._clock() + self._ttl)

    def _refusal(self, exc: FetchError) -> _Answer:
        status = exc.status_code
        client_error = exc.reason.startswith("http_") and status is not None and 400 <= status < 500
        if client_error and status != 429:
            # 4xx: there is no robots.txt, everything is allowed. 429 is "try later", not "none".
            expires = self._clock() + self._ttl
            return _Answer(rules=RobotsRules(), error=None, expires=expires, found=False)
        error = exc.reason if exc.reason.startswith("blocked_") else "robots_unreachable"
        return _Answer(rules=None, error=error, expires=self._clock() + self._unreachable_ttl)

    def _loaded(self, site: str, done: asyncio.Future[_Answer]) -> None:
        self._loading.pop(site, None)
        if done.cancelled() or done.exception() is not None:
            return
        answer = done.result()
        if answer.size > self._max_bytes or self._max_sites == 0:
            return
        self._forget(site)
        self._answers[site] = answer
        self._bytes += answer.size
        while len(self._answers) > self._max_sites or self._bytes > self._max_bytes:
            _, oldest = self._answers.popitem(last=False)
            self._bytes -= oldest.size

    def _forget(self, site: str) -> None:
        old = self._answers.pop(site, None)
        if old is not None:
            self._bytes -= old.size
