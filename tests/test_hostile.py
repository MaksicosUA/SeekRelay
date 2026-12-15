"""Hostile servers and hostile robots.txt files: the guards must hold, and stay quick."""

from __future__ import annotations

import time
import zlib

import pytest

from seekrelay._robots import ROBOTS_MAX_BYTES, parse_robots
from seekrelay._webfetch import FetchError

from .test_robots import A, Sites, make, refused, robots
from .test_robots import http as robots_http
from .test_robots import moved as robots_moved
from .test_webfetch import PAGE, Web, failure, html, http, moved

# --- the fetcher --------------------------------------------------------------------------------


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_a_redirect_to_a_private_address_is_refused(status: int) -> None:
    web = Web({"93.184.215.14": moved("http://rebind.example/", status)})
    error = await failure(web, "https://a.example/")
    assert error.reason == "blocked_address"


async def test_a_redirect_loop_is_refused() -> None:
    web = Web(
        {
            "93.184.215.14": moved("https://b.example/"),
            "93.184.215.15": moved("https://a.example/"),
        }
    )
    assert (await failure(web, "https://a.example/")).reason == "too_many_redirects"


@pytest.mark.parametrize("port", [22, 25, 6379, 8080])
async def test_a_port_outside_the_allowed_ones_is_refused(port: int) -> None:
    web = Web({"93.184.215.14": html()})
    error = await failure(web, f"https://a.example:{port}/")
    assert error.reason == "blocked_port"
    assert web.connects == []


async def test_a_url_with_credentials_is_refused() -> None:
    web = Web({"93.184.215.14": html()})
    error = await failure(web, "https://user:pw@a.example/")
    assert error.reason == "blocked_url"
    assert web.connects == []


@pytest.mark.parametrize("value", ["-1", "abc", "1e9"])
async def test_a_bad_content_length_is_a_network_error(value: str) -> None:
    headers = [("Content-Type", "text/html"), ("Content-Length", value)]
    web = Web({"93.184.215.14": http(200, headers, PAGE)})
    assert (await failure(web, "https://a.example/")).reason == "network_error"


async def test_endless_empty_deflate_blocks_stop_at_the_limit() -> None:
    coder = zlib.compressobj(wbits=-15)
    block = coder.flush(zlib.Z_FULL_FLUSH)
    web = Web({"93.184.215.14": html(block * 200_000, ("Content-Encoding", "deflate"))})
    started = time.perf_counter()
    error = await failure(web, "https://a.example/", max_bytes=64 * 1024)
    assert error.reason == "too_large"
    assert time.perf_counter() - started < 2


async def test_a_raw_deflate_bomb_stops_at_the_limit() -> None:
    coder = zlib.compressobj(9, zlib.DEFLATED, -15)
    body = coder.compress(b"\0" * (64 * 1024 * 1024)) + coder.flush()
    web = Web({"93.184.215.14": html(body, ("Content-Encoding", "deflate"))})
    error = await failure(web, "https://a.example/", max_bytes=1024 * 1024)
    assert error.reason == "too_large"


async def test_no_failure_message_names_the_host_or_the_address() -> None:
    cases = [
        ({"93.184.215.14": moved("http://rebind.example/")}, "https://a.example/"),
        ({"93.184.215.14": html()}, "https://a.example:6379/"),
        ({"93.184.215.14": html()}, "https://user:pw@a.example/"),
    ]
    for sites, url in cases:
        error = await failure(Web(sites), url)
        assert isinstance(error, FetchError)
        assert "a.example" not in repr(error)
        assert "93.184" not in repr(error)
        assert "10.0.0.7" not in repr(error)


# --- robots.txt ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("location", "code"),
    [
        ("file:///etc/passwd", "blocked_url"),
        ("ftp://b.example/robots.txt", "blocked_url"),
        ("https://a.example:6379/robots.txt", "blocked_port"),
        ("http://inner.example/robots.txt", "blocked_address"),  # 10.0.0.7 in test_robots
    ],
)
async def test_a_robots_txt_redirect_to_a_forbidden_place(location: str, code: str) -> None:
    sites = Sites({(A, "/robots.txt"): robots_moved(location)})
    fetcher_, checker = make(sites)
    assert await refused(checker, "https://a.example/x") == code
    await fetcher_.aclose()


async def test_a_robots_txt_redirect_loop_is_unreachable() -> None:
    sites = Sites(
        {(A, "/robots.txt"): robots_moved("/loop"), (A, "/loop"): robots_moved("/robots.txt")}
    )
    fetcher_, checker = make(sites)
    assert await refused(checker, "https://a.example/x") == "robots_unreachable"
    await fetcher_.aclose()


async def test_a_robots_txt_cut_short_is_unreachable() -> None:
    body = b"User-agent: *\nDisallow: /\n"
    headers = [("Content-Type", "text/plain"), ("Content-Length", "10000000000")]
    sites = Sites({(A, "/robots.txt"): robots_http(200, headers, body)})
    fetcher_, checker = make(sites)
    assert await refused(checker, "https://a.example/x") == "robots_unreachable"
    await fetcher_.aclose()


async def test_a_line_longer_than_the_limit_is_dropped() -> None:
    text = "User-agent: *\nDisallow: /" + "a" * (ROBOTS_MAX_BYTES + 100_000)
    sites = Sites({(A, "/robots.txt"): robots(text)})
    fetcher_, checker = make(sites)
    await checker.check("https://a.example/x")  # the cut line is not a rule
    await fetcher_.aclose()


async def test_invalid_bytes_do_not_hide_later_rules() -> None:
    body = b"User-agent: *\n\x00\xff\xfe garbage\nDisallow: /x\n"
    headers = [("Content-Type", "text/plain")]
    sites = Sites({(A, "/robots.txt"): robots_http(200, headers, body)})
    fetcher_, checker = make(sites)
    assert await refused(checker, "https://a.example/x") == "robots_disallowed"
    await fetcher_.aclose()


async def test_a_binary_robots_txt_allows_everything() -> None:
    headers = [("Content-Type", "application/octet-stream")]
    sites = Sites({(A, "/robots.txt"): robots_http(200, headers, bytes(range(256)) * 100)})
    fetcher_, checker = make(sites)
    await checker.check("https://a.example/x")
    await fetcher_.aclose()


# --- parsing and matching -----------------------------------------------------------------------


def test_a_lookalike_product_token_is_not_ours() -> None:
    text = "User-agent: *\nDisallow: /\n\nUser-agent: seekr\u0435lay\nAllow: /\n"
    assert parse_robots(text).allows("/x") is False


def test_percent_encoding_tricks() -> None:
    admin = parse_robots("User-agent: *\nDisallow: /admin\n")
    assert not admin.allows("/%61dmin")
    assert not admin.allows("/%61%64%6D%69%6E")
    assert parse_robots("User-agent: *\nDisallow: /a/b\n").allows("/a%2Fb")


def test_many_wildcard_rules_stay_fast() -> None:
    text = "User-agent: *\n" + "".join(f"Disallow: /*{i}*ab\n" for i in range(30_000))
    started = time.perf_counter()
    rules = parse_robots(text)
    assert rules.allows("/" + "a" * 8000)
    assert time.perf_counter() - started < 5


def test_many_user_agent_lines_stay_fast() -> None:
    text = "".join(f"User-agent: x{i}\n" for i in range(100_000)) + "Disallow: /\n"
    started = time.perf_counter()
    assert parse_robots(text).allows("/y")
    assert time.perf_counter() - started < 5
