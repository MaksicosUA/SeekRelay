"""robots.txt (RFC 9309): parsing, matching, fetching through the guarded fetcher, the cache."""

from __future__ import annotations

import asyncio
import gzip
import ipaddress
import time
from collections.abc import Callable, Iterable

import httpcore
import pytest

from seekrelay import ConfigurationError, config
from seekrelay._robots import ROBOTS_MAX_BYTES, RobotsChecker, parse_robots
from seekrelay._webfetch import FetchError, PageFetcher

_REAL_CHECK = config._extract_extra_installed

HOSTS = {
    "a.example": ["93.184.215.14"],
    "b.example": ["93.184.215.15"],
    "inner.example": ["10.0.0.7"],
}
A = "93.184.215.14"
B = "93.184.215.15"
PAGE = b"<html><body><p>Hello</p></body></html>"


def http(status: int, headers: Iterable[tuple[str, str]] = (), body: bytes = b"") -> list[bytes]:
    lines = [f"HTTP/1.1 {status} Status"]
    names = set()
    for name, value in headers:
        lines.append(f"{name}: {value}")
        names.add(name.lower())
    if "content-length" not in names:
        lines.append(f"Content-Length: {len(body)}")
    lines.append("Connection: close")
    head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
    return [head] + [body[i : i + 4096] for i in range(0, len(body), 4096)]


def robots(text: str, content_type: str = "text/plain") -> list[bytes]:
    return http(200, [("Content-Type", content_type)], text.encode())


def page() -> list[bytes]:
    return http(200, [("Content-Type", "text/html; charset=utf-8")], PAGE)


def moved(location: str) -> list[bytes]:
    return http(301, [("Location", location)])


HANG = [b"hang"]


class Stream(httpcore.AsyncMockStream):
    """Answers by request path: the response is chosen when the request line arrives."""

    def __init__(self, web: Sites, ip: str) -> None:
        super().__init__([])
        self._web = web
        self._ip = ip
        self._chosen = False

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        if self._chosen:
            return
        self._chosen = True
        path = buffer.split(b" ", 2)[1].decode("ascii")
        self._web.requests.append((self._ip, path))
        self._buffer = list(self._web.answer(self._ip, path))

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if self._buffer == HANG:
            await asyncio.sleep(3600)
        return await super().read(max_bytes, timeout)


class Sites(httpcore.AsyncNetworkBackend):
    """Scripted servers keyed by (IP, path); a missing path answers 404."""

    def __init__(self, answers: dict[tuple[str, str], list[bytes]]) -> None:
        self.answers = answers
        self.requests: list[tuple[str, str]] = []

    def answer(self, ip: str, path: str) -> list[bytes]:
        return self.answers.get((ip, path), http(404))

    def count(self, ip: str, path: str) -> int:
        return self.requests.count((ip, path))

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        if host not in {ip for ip, _ in self.answers}:
            raise httpcore.ConnectError("refused")
        return Stream(self, host)

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise AssertionError("never used")

    async def sleep(self, seconds):
        await asyncio.sleep(seconds)


async def resolver(host: str, port: int) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    if host not in HOSTS:
        raise OSError("Name or service not known")
    return [ipaddress.ip_address(a) for a in HOSTS[host]]


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make(web: Sites, **options) -> tuple[PageFetcher, RobotsChecker]:
    timeout = options.pop("timeout", 5.0)
    fetcher = PageFetcher(resolver=resolver, network_backend=web, timeout=timeout)
    return fetcher, RobotsChecker(fetcher, **options)


async def refused(checker: RobotsChecker, url: str) -> str:
    with pytest.raises(FetchError) as info:
        await checker.check(url)
    assert str(info.value) == info.value.reason  # the code only: no URL, host or address
    return info.value.reason


def allows(text: str, path: str, token: str = "seekrelay") -> bool:
    return parse_robots(text, token).allows(path)


# --- parsing and matching (RFC 9309, 2.2) ----------------------------------------------------


def test_no_rules_allow_everything() -> None:
    assert allows("", "/anything")
    assert allows("Sitemap: https://a.example/s.xml\n", "/x")
    assert allows("User-agent: other\nDisallow: /\n", "/x")


def test_the_longest_match_wins_whatever_the_order() -> None:
    text = "User-agent: *\nAllow: /public\nDisallow: /\n"
    assert allows(text, "/public/page")
    assert not allows(text, "/private")
    text = "User-agent: *\nDisallow: /\nAllow: /public\n"  # urllib.robotparser gets this wrong
    assert allows(text, "/public/page")
    text = "User-agent: *\nAllow: /\nDisallow: /private\n"
    assert not allows(text, "/private/x")


def test_allow_wins_a_tie() -> None:
    assert allows("User-agent: *\nDisallow: /page\nAllow: /page\n", "/page")


@pytest.mark.parametrize(
    ("rule", "path", "matched"),
    [
        ("/*.pdf$", "/a/b.pdf", True),
        ("/*.pdf$", "/a/b.pdf?x=1", False),
        ("/*.pdf$", "/a/b.pdfx", False),
        ("/*?", "/search?q=1", True),
        ("/*?", "/search", False),
        ("/fish*", "/fish.html", True),
        ("/fish*", "/Fish.html", False),  # paths are case-sensitive
        ("/*/private/*", "/a/private/b", True),
        ("/*/private/*", "/private/b", False),
        ("/a*b*c$", "/abc", True),
        ("/a*b*c$", "/abcabc", True),
        ("/a*b*c$", "/acb", False),
        ("/x$", "/x", True),
        ("/x$", "/x/", False),
        ("/a$b", "/a$b", True),  # "$" is special only at the end
        ("/***", "/anything", True),
        ("*.php", "/index.php", True),
        ("private", "/private/x", True),  # a rule without "/" gets one
    ],
)
def test_wildcards(rule: str, path: str, matched: bool) -> None:
    assert allows(f"User-agent: *\nDisallow: {rule}\n", path) is not matched


def test_own_group_beats_the_star_group() -> None:
    text = "User-agent: *\nDisallow: /\n\nUser-agent: seekrelay\nAllow: /\n"
    assert allows(text, "/x")
    text = "User-agent: *\nAllow: /\n\nUser-agent: SeekRelay/1.0\nDisallow: /\n"
    assert not allows(text, "/x")


def test_an_own_group_without_rules_allows_everything() -> None:
    text = "User-agent: seekrelay\n\nUser-agent: *\nDisallow: /\n"
    # Both user-agent lines make one group (no rule between them), so the * rule is ours too.
    assert not allows(text, "/x")
    text = "User-agent: *\nDisallow: /\n\nUser-agent: seekrelay\n"
    assert allows(text, "/x")


def test_groups_for_the_token_are_combined() -> None:
    text = (
        "User-agent: seekrelay\nDisallow: /a\n\n"
        "User-agent: other\nDisallow: /b\n\n"
        "User-agent: seekrelay\nDisallow: /c\n"
    )
    assert not allows(text, "/a")
    assert allows(text, "/b")
    assert not allows(text, "/c")


def test_several_user_agent_lines_share_a_group() -> None:
    text = "User-agent: other\nUser-agent: seekrelay\nDisallow: /x\n"
    assert not allows(text, "/x")


@pytest.mark.parametrize("agent", ["seekrelay-bot", "seekrelaybot", "s", "seek", "relay"])
def test_other_tokens_are_not_ours(agent: str) -> None:
    assert allows(f"User-agent: {agent}\nDisallow: /\n", "/x")


def test_lines_the_rfc_ignores() -> None:
    text = (
        "\ufeffDisallow: /before-any-agent\n"
        "# comment\r\n"
        "User-agent: *   # trailing comment\r\n"
        "Sitemap: https://a.example/s.xml\r\n"
        "Crawl-delay: 10\r\n"
        "no colon here\r\n"
        "Disallow:\r\n"
        "DISALLOW: /upper   # keys are case-insensitive\r\n"
    )
    assert allows(text, "/before-any-agent")
    assert allows(text, "/x")
    assert not allows(text, "/upper/y")


def test_percent_encoding() -> None:
    assert not allows("User-agent: *\nDisallow: /ツ\n", "/%E3%83%84")
    assert not allows("User-agent: *\nDisallow: /%e3%83%84\n", "/%E3%83%84")
    assert not allows("User-agent: *\nDisallow: /%E3%83%84\n", "/%e3%83%84")
    # Escapes of unreserved characters are decoded, on both sides (RFC 9309, 2.2.2).
    assert not allows("User-agent: *\nDisallow: /admin\n", "/%61dmin")
    assert not allows("User-agent: *\nDisallow: /%61dmin\n", "/admin")
    assert not allows("User-agent: *\nDisallow: /%7e\n", "/~")
    # Reserved ones are not: %2F is not a path separator.
    assert allows("User-agent: *\nDisallow: /a/b\n", "/a%2Fb")
    assert not allows("User-agent: *\nDisallow: /a%2fb\n", "/a%2Fb")


def test_robots_txt_itself_is_always_allowed() -> None:
    assert allows("User-agent: *\nDisallow: /\n", "/robots.txt")


def test_query_is_part_of_the_path() -> None:
    text = "User-agent: *\nDisallow: /search?q=\n"
    assert not allows(text, "/search?q=secret")
    assert allows(text, "/search")


def test_matching_has_no_backtracking() -> None:
    rule = "Disallow: /" + "*a" * 200 + "b\n"
    text = "User-agent: *\n" + rule * (ROBOTS_MAX_BYTES // len(rule))
    rules = parse_robots(text)
    started = time.perf_counter()
    assert rules.allows("/" + "a" * 8000)
    assert time.perf_counter() - started < 5


# --- fetching robots.txt ---------------------------------------------------------------------


async def test_a_disallowed_url_is_refused_before_the_page_is_asked_for() -> None:
    web = Sites({(A, "/robots.txt"): robots("User-agent: *\nDisallow: /private\n")})
    fetcher, checker = make(web)
    assert await refused(checker, "https://a.example/private/x?token=1") == "robots_disallowed"
    assert await checker.check("https://a.example/public") == "allowed"
    await fetcher.aclose()
    assert web.requests == [(A, "/robots.txt")]


@pytest.mark.parametrize("status", [400, 401, 403, 404, 410, 451])
async def test_a_4xx_answer_means_no_robots_txt(status: int) -> None:
    web = Sites({(A, "/robots.txt"): http(status)})
    fetcher, checker = make(web)
    assert await checker.check("https://a.example/anything") == "no_file"
    await fetcher.aclose()


@pytest.mark.parametrize("answer", [http(429), http(500), http(503), HANG])
async def test_429_5xx_or_no_answer_mean_unreachable(answer: list[bytes]) -> None:
    web = Sites({(A, "/robots.txt"): answer})
    fetcher, checker = make(web, timeout=0.3)
    assert await refused(checker, "https://a.example/x") == "robots_unreachable"
    await fetcher.aclose()


async def test_a_refused_connection_means_unreachable() -> None:
    web = Sites({(B, "/"): page()})  # nothing listens on a.example
    fetcher, checker = make(web)
    assert await refused(checker, "https://a.example/x") == "robots_unreachable"
    await fetcher.aclose()


async def test_robots_txt_on_a_private_address_is_blocked_not_read() -> None:
    web = Sites({})
    fetcher, checker = make(web)
    assert await refused(checker, "https://inner.example/x") == "blocked_address"
    await fetcher.aclose()
    assert web.requests == []


async def test_redirects_of_robots_txt_are_followed_and_checked() -> None:
    web = Sites(
        {
            (A, "/robots.txt"): moved("https://b.example/robots.txt"),
            (B, "/robots.txt"): robots("User-agent: *\nDisallow: /\n"),
        }
    )
    fetcher, checker = make(web)
    assert await refused(checker, "https://a.example/x") == "robots_disallowed"
    await fetcher.aclose()

    web = Sites({(A, "/robots.txt"): moved("https://inner.example/robots.txt")})
    fetcher, checker = make(web)
    assert await refused(checker, "https://a.example/x") == "blocked_address"
    await fetcher.aclose()


async def test_more_than_five_redirects_mean_unreachable() -> None:
    answers = {(A, f"/r{i}"): moved(f"/r{i + 1}") for i in range(10)}
    answers[(A, "/robots.txt")] = moved("/r0")
    web = Sites(answers)
    fetcher, checker = make(web)
    assert await refused(checker, "https://a.example/x") == "robots_unreachable"
    await fetcher.aclose()


async def test_any_content_type_is_read() -> None:
    web = Sites({(A, "/robots.txt"): robots("User-agent: *\nDisallow: /\n", "text/html")})
    fetcher, checker = make(web)
    assert await refused(checker, "https://a.example/x") == "robots_disallowed"
    await fetcher.aclose()


async def test_a_large_file_is_read_up_to_500_kib() -> None:
    head = "User-agent: *\nDisallow: /early\n"
    filler = "# " + "x" * 100 + "\n"
    text = head + filler * (ROBOTS_MAX_BYTES // len(filler) + 1) + "Disallow: /late\n"
    assert len(text.encode()) > ROBOTS_MAX_BYTES
    web = Sites({(A, "/robots.txt"): robots(text)})
    fetcher, checker = make(web)
    assert await refused(checker, "https://a.example/early") == "robots_disallowed"
    await checker.check("https://a.example/late")  # past the limit: not read
    await fetcher.aclose()


async def test_a_line_cut_by_the_limit_is_dropped() -> None:
    text = (
        "User-agent: *\n"
        + "#" * (ROBOTS_MAX_BYTES - 30)
        + "\nDisallow: /abcdefghijklmnopqrstuvwxyz"
    )
    web = Sites({(A, "/robots.txt"): robots(text)})
    fetcher, checker = make(web)
    await checker.check("https://a.example/abc")  # "Disallow: /abc..." was cut: not a rule
    await fetcher.aclose()


async def test_gzip_robots_txt_is_unpacked() -> None:
    body = gzip.compress(b"User-agent: *\nDisallow: /\n")
    answer = http(200, [("Content-Type", "text/plain"), ("Content-Encoding", "gzip")], body)
    web = Sites({(A, "/robots.txt"): answer})
    fetcher, checker = make(web)
    assert await refused(checker, "https://a.example/x") == "robots_disallowed"
    await fetcher.aclose()


async def test_a_gzip_bomb_is_cut_not_unpacked_whole() -> None:
    body = gzip.compress(b"User-agent: *\nDisallow: /\n" + b"#" * (64 * 1024 * 1024))
    answer = http(200, [("Content-Type", "text/plain"), ("Content-Encoding", "gzip")], body)
    web = Sites({(A, "/robots.txt"): answer})
    fetcher, checker = make(web)
    assert await refused(checker, "https://a.example/x") == "robots_disallowed"
    await fetcher.aclose()


# --- the cache --------------------------------------------------------------------------------


async def test_one_download_per_site_and_scheme() -> None:
    web = Sites({(A, "/robots.txt"): robots("User-agent: *\nDisallow: /p\n")})
    fetcher, checker = make(web)
    for path in ("/a", "/b", "/c"):
        await checker.check(f"https://a.example{path}")
    await checker.check("http://a.example/a")  # another scheme is another site
    await checker.check("https://A.EXAMPLE/d")  # host names are case-insensitive
    await fetcher.aclose()
    assert web.count(A, "/robots.txt") == 2


async def test_concurrent_pages_share_one_download() -> None:
    web = Sites({(A, "/robots.txt"): robots("User-agent: *\nDisallow: /p\n")})
    fetcher, checker = make(web)
    await asyncio.gather(*(checker.check(f"https://a.example/{i}") for i in range(20)))
    await fetcher.aclose()
    assert web.count(A, "/robots.txt") == 1


async def test_one_page_giving_up_does_not_cancel_the_shared_download() -> None:
    web = Sites({(A, "/robots.txt"): robots("User-agent: *\nDisallow: /p\n")})
    fetcher, checker = make(web)
    first = asyncio.ensure_future(checker.check("https://a.example/1"))
    second = asyncio.ensure_future(checker.check("https://a.example/2"))
    await asyncio.sleep(0)
    first.cancel()
    await second
    await fetcher.aclose()
    assert web.count(A, "/robots.txt") == 1


async def test_answers_expire() -> None:
    clock = Clock()
    web = Sites({(A, "/robots.txt"): robots("User-agent: *\nDisallow: /p\n")})
    fetcher, checker = make(web, clock=clock, ttl=100)
    await checker.check("https://a.example/x")
    clock.now += 99
    await checker.check("https://a.example/x")
    clock.now += 2
    await checker.check("https://a.example/x")
    await fetcher.aclose()
    assert web.count(A, "/robots.txt") == 2


async def test_an_unreachable_site_is_tried_again_soon() -> None:
    clock = Clock()
    web = Sites({(A, "/robots.txt"): http(503)})
    fetcher, checker = make(web, clock=clock, ttl=3600, unreachable_ttl=60)
    assert await refused(checker, "https://a.example/x") == "robots_unreachable"
    assert await refused(checker, "https://a.example/x") == "robots_unreachable"
    assert web.count(A, "/robots.txt") == 1
    web.answers[(A, "/robots.txt")] = http(404)
    clock.now += 61
    await checker.check("https://a.example/x")
    await fetcher.aclose()


async def test_the_cache_keeps_a_limited_number_of_sites() -> None:
    web = Sites(
        {
            (A, "/robots.txt"): robots("User-agent: *\nDisallow: /p\n"),
            (B, "/robots.txt"): robots("User-agent: *\nDisallow: /p\n"),
        }
    )
    fetcher, checker = make(web, max_sites=1)
    await checker.check("https://a.example/x")
    await checker.check("https://b.example/x")
    await checker.check("https://a.example/x")
    await fetcher.aclose()
    assert web.count(A, "/robots.txt") == 2


async def test_the_cache_keeps_a_limited_size() -> None:
    rules = "User-agent: *\n" + "".join(f"Disallow: /p{i}\n" for i in range(2000))
    web = Sites({(A, "/robots.txt"): robots(rules)})
    fetcher, checker = make(web, max_cache_bytes=10_000)
    await checker.check("https://a.example/x")
    await checker.check("https://a.example/x")
    await fetcher.aclose()
    assert web.count(A, "/robots.txt") == 2  # too large to keep, still obeyed


# --- every hop of a page download --------------------------------------------------------------


async def test_a_redirect_to_another_site_obeys_that_sites_robots_txt() -> None:
    web = Sites(
        {
            (A, "/robots.txt"): robots("User-agent: *\nAllow: /\n"),
            (A, "/go"): moved("https://b.example/secret"),
            (B, "/robots.txt"): robots("User-agent: *\nDisallow: /secret\n"),
            (B, "/secret"): page(),
        }
    )
    fetcher, checker = make(web)
    with pytest.raises(FetchError) as info:
        await fetcher.fetch("https://a.example/go", check=checker.check)
    await fetcher.aclose()
    assert info.value.reason == "robots_disallowed"
    assert (B, "/secret") not in web.requests


# --- provider local and the configuration ------------------------------------------------------


async def test_provider_local_obeys_robots_txt_by_default() -> None:
    pytest.importorskip("trafilatura")
    from seekrelay.providers.local import LocalProvider

    web = Sites(
        {
            (A, "/robots.txt"): robots("User-agent: *\nDisallow: /private\n"),
            (A, "/private"): page(),
        }
    )
    fetcher = PageFetcher(resolver=resolver, network_backend=web)
    provider = LocalProvider(fetcher=fetcher)
    assert provider.respect_robots
    response = await provider.extract(["https://a.example/private"])
    assert [f.error for f in response.failed] == ["robots_disallowed"]
    assert not provider.forwards(response.failed[0])
    assert (A, "/private") not in web.requests

    off = LocalProvider(fetcher=fetcher, respect_robots=False)
    assert not off.respect_robots
    response = await off.extract(["https://a.example/private"])
    assert [p.url for p in response.pages] == ["https://a.example/private"]
    await fetcher.aclose()


@pytest.mark.parametrize(("value", "expected"), [("", True), ("true", True), ("false", False)])
async def test_respect_robots_setting(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: bool
) -> None:
    pytest.importorskip("trafilatura")
    monkeypatch.setattr(config, "_extract_extra_installed", _REAL_CHECK)
    (local,) = config.build_providers_from_env(
        {"SEEKRELAY_RESPECT_ROBOTS": value, "SEEKRELAY_PROVIDERS": "local"}
    )
    assert local.respect_robots is expected  # type: ignore[attr-defined]
    await local.aclose()


def test_a_bad_respect_robots_value_names_the_variable_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("trafilatura")
    monkeypatch.setattr(config, "_extract_extra_installed", _REAL_CHECK)
    with pytest.raises(ConfigurationError) as info:
        config.build_providers_from_env(
            {"SEEKRELAY_RESPECT_ROBOTS": "sometimes", "SEEKRELAY_PROVIDERS": "local"}
        )
    assert "SEEKRELAY_RESPECT_ROBOTS" in str(info.value)
    assert "sometimes" not in str(info.value)


def test_checker_arguments_are_checked() -> None:
    fetcher = PageFetcher(resolver=resolver, network_backend=Sites({}))
    bad: list[Callable[[], object]] = [
        lambda: RobotsChecker(fetcher, token="seek relay"),
        lambda: RobotsChecker(fetcher, ttl=-1),
        lambda: RobotsChecker(fetcher, max_sites=-1),
    ]
    for build in bad:
        with pytest.raises(ValueError):
            build()


# --- signals of a page ----------------------------------------------------------------------------


async def test_a_page_carries_what_the_site_says_about_its_use() -> None:
    pytest.importorskip("trafilatura")
    from seekrelay.providers.local import LocalProvider

    words = "Rivers carry sediment from the mountains to the plains every spring. " * 8
    body = (
        '<html><head><title>R</title><meta name="robots" content="noai">'
        '<meta name="tdm-reservation" content="1"></head>'
        f"<body><article><p>{words}</p></article></body></html>"
    ).encode()
    headers = [
        ("Content-Type", "text/html; charset=utf-8"),
        ("X-Robots-Tag", "noindex"),
        ("X-Robots-Tag", "seekrelay: nofollow"),
        ("TDM-Reservation", "1"),
    ]
    web = Sites(
        {
            (A, "/robots.txt"): robots("User-agent: *\nDisallow: /private\n"),
            (A, "/p"): http(200, headers, body),
            (B, "/p"): http(200, headers, body),  # b.example has no robots.txt: 404
        }
    )
    fetcher = PageFetcher(resolver=resolver, network_backend=web)
    provider = LocalProvider(fetcher=fetcher)
    response = await provider.extract(["https://a.example/p", "https://b.example/p"])
    first, second = response.pages
    assert dict(first.signals) == {
        "robots.txt": "allowed",
        "header:x-robots-tag": "noindex, seekrelay: nofollow",
        "header:tdm-reservation": "1",
        "meta:robots": "noai",
        "meta:tdm-reservation": "1",
    }
    assert dict(second.signals)["robots.txt"] == "no_file"
    assert first.to_dict()["signals"]["robots.txt"] == "allowed"

    off = LocalProvider(fetcher=fetcher, respect_robots=False)
    (page_,) = (await off.extract(["https://a.example/p"])).pages
    assert dict(page_.signals)["robots.txt"] == "not_checked"
    await fetcher.aclose()


async def test_the_robots_signal_is_the_one_of_the_last_hop() -> None:
    pytest.importorskip("trafilatura")
    from seekrelay.providers.local import LocalProvider

    words = "Rivers carry sediment from the mountains to the plains every spring. " * 8
    body = f"<html><body><article><p>{words}</p></article></body></html>".encode()
    web = Sites(
        {
            (A, "/robots.txt"): robots("User-agent: *\nAllow: /\n"),
            (A, "/go"): moved("https://b.example/p"),
            (B, "/p"): http(200, [("Content-Type", "text/html")], body),
        }
    )
    fetcher = PageFetcher(resolver=resolver, network_backend=web)
    (page_,) = (await LocalProvider(fetcher=fetcher).extract(["https://a.example/go"])).pages
    await fetcher.aclose()
    assert dict(page_.signals)["robots.txt"] == "no_file"  # b.example's, not a.example's
