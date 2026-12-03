"""Credit counting, monthly quotas, ``quota_low`` and ``sync_quotas``."""

from __future__ import annotations

import asyncio
import decimal
import logging
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from seekrelay import (
    AllProvidersFailedError,
    AuthenticationError,
    ConfigurationError,
    ExtractedPage,
    ExtractResponse,
    ProviderUsage,
    RelayEvent,
    RetryPolicy,
    SearchQuery,
    SearXNGProvider,
    SeekRelay,
    TavilyProvider,
)
from seekrelay._credits import to_micro
from seekrelay.quota import QuotaBook, period_bounds
from seekrelay.store import DiskStore

from .conftest import FakeClock, FakeProvider, FakeSleep, Recorder


def ts(year: int, month: int, day: int, hour: int = 0) -> float:
    return datetime(year, month, day, hour, tzinfo=timezone.utc).timestamp()


class Wall:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Events(list[RelayEvent]):
    def __call__(self, event: RelayEvent) -> None:
        self.append(event)

    def take(self) -> list[str]:
        kinds = [e.kind for e in self]
        self.clear()
        return kinds


def relay_with(
    *providers: FakeProvider,
    quotas: dict[str, float],
    wall: Wall,
    clock: FakeClock,
    **kwargs: object,
) -> SeekRelay:
    kwargs.setdefault("cache_ttl", None)
    return SeekRelay(
        list(providers),
        quotas=quotas,
        wall_clock=wall,
        clock=clock,
        sleep=FakeSleep(),
        retry=RetryPolicy(max_attempts=1),
        **kwargs,  # type: ignore[arg-type]
    )


# --------------------------------------------------------------------------- periods


@pytest.mark.parametrize(
    ("now", "reset_day", "key", "end"),
    [
        (ts(2026, 11, 15), 1, "2026-11-01", ts(2026, 12, 1)),
        (ts(2026, 11, 1), 1, "2026-11-01", ts(2026, 12, 1)),
        (ts(2026, 11, 15), 20, "2026-10-20", ts(2026, 11, 20)),
        (ts(2026, 11, 20), 20, "2026-11-20", ts(2026, 12, 20)),
        (ts(2026, 12, 31, 23), 1, "2026-12-01", ts(2027, 1, 1)),
        (ts(2027, 1, 5), 10, "2026-12-10", ts(2027, 1, 10)),
        (ts(2026, 12, 10), 10, "2026-12-10", ts(2027, 1, 10)),
    ],
)
def test_period_bounds(now: float, reset_day: int, key: str, end: float) -> None:
    assert period_bounds(now, reset_day) == (key, end)


@pytest.mark.parametrize("day", [0, 29, 31, -1])
def test_reset_day_range(day: int) -> None:
    with pytest.raises(ValueError, match="1 to 28"):
        QuotaBook({"a": 10}, reset_day=day, wall_clock=Wall(0))


@pytest.mark.parametrize("value", [0, -5, float("nan"), float("inf")])
def test_quota_must_be_positive(value: float) -> None:
    with pytest.raises(ValueError, match="positive"):
        QuotaBook({"a": value}, wall_clock=Wall(0))


# --------------------------------------------------------------------------- the book


async def test_book_counts_warns_once_and_starts_over() -> None:
    wall = Wall(ts(2026, 11, 15))
    book = QuotaBook({"a": 10}, wall_clock=wall)
    assert await book.add("a", 7) == (7, False)
    assert await book.add("a", 1) == (8, True)  # 80%
    assert await book.add("a", 3) == (11, False)  # warned already
    assert book.exhausted("a")
    assert book.resets_at() == ts(2026, 12, 1)
    assert book.seconds_to_reset() == ts(2026, 12, 1) - wall.now

    wall.now = ts(2026, 12, 1)
    assert book.used("a") == 0
    assert not book.exhausted("a")
    assert await book.add("a", 9) == (9, True)


async def test_book_raise_to_never_lowers() -> None:
    book = QuotaBook({"a": 100}, wall_clock=Wall(ts(2026, 11, 15)))
    await book.add("a", 5)
    assert await book.raise_to("a", 90) == (90, True)
    assert book.used("a") == 90
    assert await book.raise_to("a", 10) == (90, False)
    assert book.used("a") == 90


async def test_file_raise_to_never_lowers(tmp_path: Path) -> None:
    wall = Wall(ts(2026, 11, 15))
    book = QuotaBook({"a": 100}, store=DiskStore(tmp_path / "f.sqlite"), wall_clock=wall)
    await book.add("a", 30)
    assert (await book.raise_to("a", 12))[0] == 30
    assert (await book.raise_to("a", 50))[0] == 50


async def test_book_in_a_file_survives_a_restart_and_warns_once_across_processes(
    tmp_path: Path,
) -> None:
    wall = Wall(ts(2026, 11, 15))
    path = tmp_path / "relay.sqlite"
    first = QuotaBook({"a": 10}, store=DiskStore(path), wall_clock=wall)
    second = QuotaBook({"a": 10}, store=DiskStore(path), wall_clock=wall)
    assert await first.add("a", 4) == (4, False)
    # The second "process" adds to the same count and is the one that crosses 80%.
    assert await second.add("a", 4) == (8, True)
    assert await first.add("a", 1) == (9, False)  # warned by the other one

    restarted = QuotaBook({"a": 10}, store=DiskStore(path), wall_clock=wall)
    assert restarted.used("a") == 9
    wall.now = ts(2026, 12, 2)
    assert restarted.used("a") == 0
    assert await restarted.add("a", 1) == (1, False)
    assert QuotaBook({"a": 10}, store=DiskStore(path), wall_clock=wall).used("a") == 1


# --------------------------------------------------------------------------- the relay


async def test_credits_in_stats_without_quotas(clock: FakeClock) -> None:
    relay = SeekRelay([FakeProvider("a")], cache_ttl=None, clock=clock)
    await relay.search("q")
    await relay.search("q")
    assert relay.stats().providers["a"].credits_used == 2
    assert relay.stats().to_dict()["providers"]["a"]["credits_used"] == 2
    assert relay.status()["a"].quota is None
    assert relay.status()["a"].to_dict()["quota_left"] is None


async def test_quota_low_then_skip_until_the_next_period(clock: FakeClock) -> None:
    wall = Wall(ts(2026, 11, 15))
    events = Events()
    first, backup = FakeProvider("a"), FakeProvider("b")
    relay = relay_with(first, backup, quotas={"a": 5}, wall=wall, clock=clock, on_event=events)

    for _ in range(3):
        await relay.search("q")
    assert "quota_low" not in events.take()
    await relay.search("q")  # 4 of 5
    kinds = events.take()
    assert kinds == ["quota_low", "served"]
    await relay.search("q")  # 5 of 5: still answered, then paused
    kinds = events.take()
    assert kinds == ["cooldown", "provider_down", "served"]

    response = await relay.search("q")
    assert response.provider == "b"
    assert [a.error for a in response.attempts] == ["Cooldown"]
    assert first.calls == 5
    assert events.take() == ["fallback", "served"]

    status = relay.status()["a"]
    assert status.state == "down"
    assert (status.quota, status.quota_used, status.quota_left) == (5, 5, 0)
    assert status.quota_resets_at == ts(2026, 12, 1)
    assert status.cooldown_remaining == pytest.approx(ts(2026, 12, 1) - wall.now)
    assert relay.status()["b"].quota is None

    # The new period: the cooldown ends with it and the provider answers again.
    seconds = ts(2026, 12, 1) - wall.now
    wall.now += seconds
    clock.advance(seconds)
    assert (await relay.search("q")).provider == "a"
    assert events.take() == ["provider_up", "served"]
    assert relay.status()["a"].quota_used == 1


async def test_events_carry_credits_and_quota(clock: FakeClock) -> None:
    events = Events()
    relay = relay_with(
        FakeProvider("a"),
        FakeProvider("b"),
        quotas={"a": 1},
        wall=Wall(ts(2026, 11, 15)),
        clock=clock,
        on_event=events,
    )
    await relay.search("q")
    low, cooldown, down, _ = events
    assert (low.kind, low.severity, low.provider, low.credits, low.quota) == (
        "quota_low",
        "warning",
        "a",
        1,
        1,
    )
    assert cooldown.error == down.error == "QuotaExceededError"
    assert cooldown.seconds == pytest.approx(ts(2026, 12, 1) - ts(2026, 11, 15))
    assert low.to_dict()["credits"] == 1
    assert low.to_dict()["quota"] == 1


async def test_quota_stop_off_only_warns(clock: FakeClock) -> None:
    events = Events()
    first = FakeProvider("a")
    relay = relay_with(
        first,
        FakeProvider("b"),
        quotas={"a": 2},
        wall=Wall(ts(2026, 11, 15)),
        clock=clock,
        on_event=events,
        quota_stop=False,
    )
    for _ in range(4):
        assert (await relay.search("q")).provider == "a"
    assert events.take().count("quota_low") == 1
    assert relay.status()["a"].quota_used == 4
    assert relay.status()["a"].state == "up"


async def test_a_used_up_quota_in_the_file_skips_the_provider_after_a_restart(
    clock: FakeClock, tmp_path: Path
) -> None:
    wall = Wall(ts(2026, 11, 15))
    path = tmp_path / "relay.sqlite"
    old = relay_with(
        FakeProvider("a"),
        FakeProvider("b"),
        quotas={"a": 2},
        wall=wall,
        clock=clock,
        cache_path=path,
    )
    await old.search("q")
    await old.search("q")
    await old.aclose()

    events = Events()
    first = FakeProvider("a")
    new = relay_with(
        first,
        FakeProvider("b"),
        quotas={"a": 2},
        wall=wall,
        clock=clock,
        cache_path=path,
        on_event=events,
    )
    assert new.status()["a"].quota_used == 2
    response = await new.search("q")
    assert response.provider == "b"
    assert first.calls == 0
    assert events.take() == ["cooldown", "provider_down", "fallback", "served"]
    await new.aclose()


async def test_extract_is_counted_too(clock: FakeClock) -> None:
    relay = relay_with(
        FakeProvider("a", extract=True), quotas={"a": 10}, wall=Wall(ts(2026, 11, 15)), clock=clock
    )
    await relay.extract(["https://example.com/1", "https://example.com/2"])
    assert relay.status()["a"].quota_used == 1  # the default price: 1 per call


async def test_cache_hits_and_failures_cost_nothing(clock: FakeClock) -> None:
    relay = SeekRelay(
        [FakeProvider("a", AuthenticationError("a", "bad key"), ["https://e.com/"])],
        quotas={"a": 10},
        clock=clock,
        cooldown_seconds=0,
        retry=RetryPolicy(max_attempts=1),
    )
    with pytest.raises(Exception, match="All providers failed"):
        await relay.search("q")
    await relay.search("q")
    await relay.search("q")  # from the cache
    assert relay.status()["a"].quota_used == 1
    assert relay.stats().providers["a"].credits_used == 1


async def test_a_broken_price_list_does_not_fail_the_call(
    clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    class Broken(FakeProvider):
        def search_credits(self, query: SearchQuery) -> float:
            raise RuntimeError("boom")

    relay = relay_with(Broken("a"), quotas={"a": 5}, wall=Wall(ts(2026, 11, 15)), clock=clock)
    with caplog.at_level(logging.WARNING, logger="seekrelay"):
        response = await relay.search("q")
    assert response.provider == "a"
    assert relay.status()["a"].quota_used == 0
    assert "could not price a call" in caplog.text


def test_quota_for_an_unknown_provider() -> None:
    with pytest.raises(ConfigurationError, match="unknown providers: zz"):
        SeekRelay([FakeProvider("a")], quotas={"zz": 5})


# --------------------------------------------------------------------------- prices


def test_tavily_prices() -> None:
    tavily = TavilyProvider("tvly-x")
    assert tavily.search_credits(SearchQuery("q")) == 1
    assert tavily.search_credits(SearchQuery("q", depth="advanced")) == 2

    def pages(n: int) -> ExtractResponse:
        return ExtractResponse(
            provider="tavily",
            pages=[ExtractedPage(f"https://e.com/{i}", "x", "tavily") for i in range(n)],
        )

    assert tavily.extract_credits(pages(0)) == 0
    assert tavily.extract_credits(pages(1)) == 1
    assert tavily.extract_credits(pages(5)) == 1
    assert tavily.extract_credits(pages(6)) == 2
    assert tavily.extract_credits(pages(6), advanced=True) == 4


def test_searxng_is_free() -> None:
    assert SearXNGProvider("http://127.0.0.1:8888").search_credits(SearchQuery("q")) == 0


# --------------------------------------------------------------------------- sync_quotas

USAGE = {
    "key": {"usage": 150, "limit": None, "search_usage": 100},
    "account": {"current_plan": "Researcher", "plan_usage": 900, "plan_limit": 1000},
}


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (USAGE, ProviderUsage(900, 1000)),
        ({"key": {"usage": 12, "limit": 500}, "account": {}}, ProviderUsage(12, 500)),
        ({"key": {"usage": 3, "limit": None}, "account": {"plan_usage": 3}}, ProviderUsage(3)),
    ],
)
async def test_tavily_usage(body: dict[str, object], expected: ProviderUsage) -> None:
    rec = Recorder(httpx.Response(200, json=body))
    tavily = TavilyProvider("tvly-x", client=rec.client())
    assert await tavily.fetch_usage() == expected
    assert rec.last.method == "GET"
    assert str(rec.last.url) == "https://api.tavily.com/usage"
    assert rec.last.headers["Authorization"] == "Bearer tvly-x"


@pytest.mark.parametrize("body", [{}, {"key": {"usage": "lots"}}, [], {"account": {"x": 1}}])
async def test_tavily_usage_unexpected_shape(body: object) -> None:
    tavily = TavilyProvider("tvly-x", client=Recorder(httpx.Response(200, json=body)).client())
    with pytest.raises(Exception, match="usage missing"):
        await tavily.fetch_usage()


async def test_sync_quotas_takes_the_providers_number(clock: FakeClock) -> None:
    events = Events()
    rec = Recorder(httpx.Response(200, json=USAGE))
    tavily = TavilyProvider("tvly-x", client=rec.client())
    other = FakeProvider("b")
    relay = SeekRelay(
        [tavily, other],
        quotas={"tavily": 1000, "b": 10},
        wall_clock=Wall(ts(2026, 11, 15)),
        clock=clock,
        on_event=events,
    )
    reported = await relay.sync_quotas()
    assert reported == {"tavily": ProviderUsage(900, 1000)}  # b cannot tell
    assert relay.status()["tavily"].quota_used == 900
    assert events.take() == ["quota_low"]
    assert len(rec.requests) == 1


async def test_sync_quotas_keeps_the_estimate_when_the_provider_fails(
    clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    rec = Recorder(httpx.Response(401, json={"detail": {"error": "Unauthorized"}}))
    relay = SeekRelay(
        [TavilyProvider("tvly-x", client=rec.client())],
        quotas={"tavily": 1000},
        clock=clock,
    )
    with caplog.at_level(logging.WARNING, logger="seekrelay"):
        assert await relay.sync_quotas() == {}
    assert "did not report its usage: AuthenticationError" in caplog.text
    assert relay.status()["tavily"].quota_used == 0


async def test_sync_quotas_without_quotas_asks_nobody(clock: FakeClock) -> None:
    rec = Recorder(httpx.Response(200, json=USAGE))
    relay = SeekRelay([TavilyProvider("tvly-x", client=rec.client())], clock=clock)
    assert await relay.sync_quotas() == {}
    assert rec.requests == []


# --------------------------------------------------------------------------- review fixes


async def test_sync_quotas_does_not_trust_a_lower_number(clock: FakeClock) -> None:
    # Live check 2026-11-15: Tavily's /usage did not count a search for minutes.
    rec = Recorder(httpx.Response(200, json={"key": {"usage": 1, "limit": 3}}))
    relay = SeekRelay(
        [TavilyProvider("tvly-x", client=rec.client()), FakeProvider("b")],
        quotas={"tavily": 3},
        wall_clock=Wall(ts(2026, 11, 15)),
        clock=clock,
    )
    await relay._quota.raise_to("tavily", 3)  # type: ignore[union-attr]
    assert (await relay.search("q")).provider == "b"  # paused at 3 of 3
    await relay.sync_quotas()
    assert relay.status()["tavily"].quota_used == 3
    assert relay.cooldown_remaining("tavily") > 0


async def test_a_new_period_ends_the_pause_even_if_the_machine_slept(clock: FakeClock) -> None:
    wall = Wall(ts(2026, 11, 25))
    first = FakeProvider("a")
    relay = relay_with(first, FakeProvider("b"), quotas={"a": 1}, wall=wall, clock=clock)
    await relay.search("q1")
    assert (await relay.search("q2")).provider == "b"
    # Suspended for 10 days: the wall clock moved, the monotonic one did not.
    wall.now = ts(2026, 12, 5)
    assert (await relay.search("q3")).provider == "a"


async def test_an_error_in_flight_does_not_shorten_a_quota_pause(clock: FakeClock) -> None:
    from seekrelay import QuotaExceededError

    events = Events()
    first = FakeProvider("a")
    relay = relay_with(
        first,
        FakeProvider("b"),
        quotas={"a": 1},
        wall=Wall(ts(2026, 11, 15)),
        clock=clock,
        on_event=events,
    )
    await relay.search("q1")
    long_pause = relay.cooldown_remaining("a")
    relay._pause(first, "search", QuotaExceededError("a", "402"))
    assert relay.cooldown_remaining("a") == long_pause
    clock.advance(400)  # past the ordinary 300 s cooldown
    events.clear()
    assert (await relay.search("q2")).provider == "b"
    assert "provider_down" not in events.take()


# --------------------------------------------------------------------------- whole millionths
# 0.4.0 added prices as floats: ten calls at 0.1 came to 0.9999999999999999, a quota of 1 let
# an eleventh call through and stayed open after a restart. Counts are whole millionths now.


class Priced(FakeProvider):
    def __init__(self, name: str, price: float) -> None:
        super().__init__(name)
        self.price = price

    def search_credits(self, query: SearchQuery) -> float:
        return self.price


async def _run_priced(
    price: float,
    quota: float,
    calls: int,
    clock: FakeClock,
    *,
    path: Path | None = None,
    restart_after: int | None = None,
) -> tuple[int, int | None]:
    """Searches until ``calls`` were made; returns the calls that reached the priced provider
    and the number of the search after which ``quota_low`` came."""
    wall = Wall(ts(2026, 11, 15))
    events = Events()
    sent = 0
    low_at: int | None = None
    relay = None
    priced = None
    for number in range(1, calls + 1):
        if relay is None or number - 1 == restart_after:
            if relay is not None:
                assert priced is not None
                sent += priced.calls
                await relay.aclose()
            priced = Priced("p", price)
            relay = relay_with(
                priced, FakeProvider("backup"), quotas={"p": quota}, wall=wall, clock=clock,
                on_event=events, cache_path=path,
            )  # fmt: skip
        await relay.search(f"query {number}")
        if "quota_low" in events.take() and low_at is None:
            low_at = number
    assert relay is not None and priced is not None
    sent += priced.calls
    await relay.aclose()
    return sent, low_at


@pytest.mark.parametrize(
    ("price", "quota", "low_at", "last_sent"),
    [
        pytest.param(0.1, 1, 8, 10, id="0.1-of-1"),
        pytest.param(8 / 7, 8, 6, 7, id="8/7-of-8"),  # 8/7 counts as 1.142858 (rounded up)
        pytest.param(1, 8, 7, 8, id="1-of-8"),
    ],
)
@pytest.mark.parametrize("restart", [None, 4], ids=["one-relay", "restart-after-4"])
async def test_warning_and_stop_come_on_the_expected_call(
    price: float,
    quota: float,
    low_at: int,
    last_sent: int,
    restart: int | None,
    clock: FakeClock,
    tmp_path: Path,
) -> None:
    path = tmp_path / "relay.sqlite" if restart else None
    sent, low = await _run_priced(
        price, quota, last_sent + 3, clock, path=path, restart_after=restart
    )
    assert (low, sent) == (low_at, last_sent)


async def test_six_hundred_thousand_tenths_use_up_sixty_thousand() -> None:
    book = QuotaBook({"p": 60_000}, wall_clock=Wall(ts(2026, 11, 15)))
    low_at = None
    for number in range(1, 600_001):
        _, warn = await book.add("p", 0.1)
        if warn:
            low_at = number
        assert book.exhausted("p") is (number == 600_000)
    assert low_at == 480_000
    assert book.used("p") == 60_000  # 0.4.0: 59999.99999940738


async def test_one_credit_left_of_a_billion_is_room() -> None:
    book = QuotaBook({"p": 1_000_000_000}, wall_clock=Wall(ts(2026, 11, 15)))
    await book.raise_to("p", 999_999_999)
    assert not book.exhausted("p")  # a relative tolerance of 1e-9 would call this used up
    await book.add("p", 1)
    assert book.exhausted("p")


@pytest.mark.parametrize("quota", [5e-10, 1e-6, 0.3, 1])
async def test_a_positive_quota_has_room_until_something_is_spent(quota: float) -> None:
    book = QuotaBook({"p": quota}, wall_clock=Wall(ts(2026, 11, 15)))
    assert not book.exhausted("p")
    await book.add("p", 1)
    assert book.exhausted("p")


async def test_a_tiny_quota_lets_the_first_call_through(clock: FakeClock) -> None:
    sent, _ = await _run_priced(1, 5e-10, 3, clock)
    assert sent == 1


@pytest.mark.parametrize("value", [1e12 + 1, 1e15])
def test_quota_has_an_upper_limit(value: float) -> None:
    with pytest.raises(ValueError, match="at most"):
        QuotaBook({"p": value}, wall_clock=Wall(ts(2026, 11, 15)))


async def test_ten_tenths_in_a_file_are_used_up_after_reopening(tmp_path: Path) -> None:
    path = tmp_path / "relay.sqlite"
    wall = Wall(ts(2026, 11, 15))
    store = DiskStore(path)
    book = QuotaBook({"p": 1}, store=store, wall_clock=wall)
    for _ in range(10):
        await book.add("p", 0.1)
    store.close()
    store = DiskStore(path)
    again = QuotaBook({"p": 1}, store=store, wall_clock=wall)
    assert again.used("p") == 1.0  # 0.4.0: 0.9999999999999999
    assert again.exhausted("p")
    store.close()


async def test_after_a_restart_the_pause_is_not_lifted_by_a_float(
    clock: FakeClock, tmp_path: Path
) -> None:
    # QuotaBook.exhausted() also decides whether to lift a pause before the next call.
    path = tmp_path / "relay.sqlite"
    sent, _ = await _run_priced(0.1, 1, 10, clock, path=path)
    assert sent == 10
    priced = Priced("p", 0.1)
    relay = relay_with(
        priced, FakeProvider("backup"), quotas={"p": 1}, wall=Wall(ts(2026, 11, 15)),
        clock=clock, cache_path=path,
    )  # fmt: skip
    assert (await relay.search("after the restart")).provider == "backup"
    assert priced.calls == 0
    await relay.aclose()


async def test_stats_add_tenths_exactly(clock: FakeClock) -> None:
    priced = Priced("p", 0.1)
    relay = relay_with(priced, quotas={}, wall=Wall(ts(2026, 11, 15)), clock=clock)
    for number in range(10):
        await relay.search(f"q{number}")
    assert relay.stats().providers["p"].credits_used == 1.0
    await relay.aclose()


def _old_file(path: Path, used: float) -> None:
    """A cache file as 0.4.0 made it: no used_micro column."""
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE quota (provider TEXT PRIMARY KEY, period TEXT NOT NULL,"
        " used REAL NOT NULL, warned INTEGER NOT NULL DEFAULT 0);"
    )
    conn.execute("INSERT INTO quota VALUES ('p', '2026-11-01', ?, 0)", (used,))
    conn.commit()
    conn.close()
    path.chmod(0o600)


def _write_as_040(path: Path, used: float) -> None:
    """What 0.4.0 does on every count: replace the row, without the new column."""
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO quota (provider, period, used, warned) VALUES (?, ?, ?, ?)",
        ("p", "2026-11-01", used, 0),
    )
    conn.commit()
    conn.close()


async def test_a_file_from_040_is_read_and_kept_exact(tmp_path: Path) -> None:
    path = tmp_path / "relay.sqlite"
    _old_file(path, 0.7999999999999999)  # eight tenths as 0.4.0 added them
    store = DiskStore(path)
    book = QuotaBook({"p": 1}, store=store, wall_clock=Wall(ts(2026, 11, 15)))
    assert book.used("p") == 0.8
    await book.add("p", 0.1)
    await book.add("p", 0.1)
    assert book.exhausted("p")
    store.close()


async def test_040_and_041_sharing_a_file_lose_no_count(tmp_path: Path) -> None:
    path = tmp_path / "relay.sqlite"
    wall = Wall(ts(2026, 11, 15))
    store = DiskStore(path)
    book = QuotaBook({"p": 1}, store=store, wall_clock=wall)
    for _ in range(7):
        await book.add("p", 0.1)  # 0.4.1: used_micro = 700 000
    store.close()
    _write_as_040(path, 0.7 + 0.1)  # a 0.4.0 process adds one more: used_micro is gone
    store = DiskStore(path)
    book = QuotaBook({"p": 1}, store=store, wall_clock=wall)
    assert book.used("p") == 0.8
    await book.add("p", 0.1)
    await book.add("p", 0.1)
    assert book.exhausted("p")
    store.close()
    import sqlite3

    conn = sqlite3.connect(path)
    assert conn.execute("SELECT used, used_micro FROM quota").fetchone() == (1.0, 1_000_000)
    conn.close()


def test_the_new_column_survives_a_second_opener(tmp_path: Path) -> None:
    path = tmp_path / "relay.sqlite"
    _old_file(path, 0.5)
    first, second = DiskStore(path), DiskStore(path)
    assert first.quota_get("p", "2026-11-01") == (500_000, False)
    assert second.quota_get("p", "2026-11-01") == (500_000, False)
    assert first.available and second.available
    first.close()
    second.close()


def test_a_race_for_the_new_column_is_not_an_error(tmp_path: Path) -> None:
    import sqlite3

    from seekrelay.store import _add_used_micro

    conn = sqlite3.connect(tmp_path / "relay.sqlite")
    conn.execute("CREATE TABLE quota (provider TEXT, used_micro INTEGER)")

    class LateLook:
        """Sees the table as it was before another process added the column."""

        def __init__(self) -> None:
            self.looked = False

        def execute(self, sql: str, *args: object) -> object:
            if sql.startswith("PRAGMA") and not self.looked:
                self.looked = True
                return iter([(0, "provider")])
            return conn.execute(sql, *args)

    _add_used_micro(LateLook())  # type: ignore[arg-type]
    conn.close()


# --------------------------------------------------------------------------- review of 0.4.1


async def test_a_count_near_a_huge_quota_reads_back_exactly(tmp_path: Path) -> None:
    # A float holds no millionth at 10^12 credits; the first 0.4.1 draft took the larger of the
    # float and the exact count, so this count read back as the full quota after a restart.
    path = tmp_path / "relay.sqlite"
    wall = Wall(ts(2026, 11, 15))
    store = DiskStore(path)
    book = QuotaBook({"p": 1e12}, store=store, wall_clock=wall)
    await book.add("p", 999_999_999_999)
    await book.add("p", 0.999999)
    assert not book.exhausted("p")
    store.close()
    store = DiskStore(path)
    again = QuotaBook({"p": 1e12}, store=store, wall_clock=wall)
    assert store.quota_get("p", "2026-11-01") == (999_999_999_999_999_999, True)  # warned at 80%
    assert not again.exhausted("p")
    await again.add("p", 0.000001)
    assert again.exhausted("p")
    store.close()


@pytest.mark.parametrize(
    ("used", "used_micro", "expected"),
    [
        (1e12, 999_999_999_999_999_999, 999_999_999_999_999_999),  # written by 0.4.1
        (0.7999999999999999, None, 800_000),  # written by 0.4.0 last
        (0.5, -3, 0),  # a damaged file
        ("x", None, 0),
    ],
)
def test_the_exact_column_wins_when_it_is_there(
    used: object, used_micro: object, expected: int
) -> None:
    from seekrelay.store import _stored_micro

    assert _stored_micro(used, used_micro) == expected


async def test_a_running_process_sees_what_another_one_spent(tmp_path: Path) -> None:
    path = tmp_path / "relay.sqlite"
    wall = Wall(ts(2026, 11, 15))
    mine, theirs = DiskStore(path), DiskStore(path)
    running = QuotaBook({"p": 1}, store=mine, wall_clock=wall)  # started before the spending
    other = QuotaBook({"p": 1}, store=theirs, wall_clock=wall)
    await other.add("p", 1)
    assert not running.exhausted("p")  # all it knew until now
    await running.refresh("p")
    assert running.exhausted("p")
    mine.close()
    theirs.close()


async def test_a_lower_count_in_the_file_is_not_taken(tmp_path: Path) -> None:
    path = tmp_path / "relay.sqlite"
    store = DiskStore(path)
    book = QuotaBook({"p": 10}, store=store, wall_clock=Wall(ts(2026, 11, 15)))
    await book.add("p", 3)
    store.close()
    path.unlink()  # the store opens a new, empty file on its next read
    await book.refresh("p")
    assert book.used("p") == 3.0
    store.close()


async def test_refresh_without_a_file_changes_nothing() -> None:
    book = QuotaBook({"p": 10}, wall_clock=Wall(ts(2026, 11, 15)))
    await book.add("p", 3)
    await book.refresh("p")
    assert book.used("p") == 3.0


async def test_a_relay_started_earlier_skips_a_quota_another_one_used_up(
    clock: FakeClock, tmp_path: Path
) -> None:
    # Review of 0.4.1: a running process learned of it only on its own next write, so it made
    # one more paid call.
    path = tmp_path / "relay.sqlite"
    wall = Wall(ts(2026, 11, 15))
    early_priced, other_priced = Priced("p", 1), Priced("p", 1)
    early = relay_with(
        early_priced, FakeProvider("backup"), quotas={"p": 1}, wall=wall, clock=clock,
        cache_path=path,
    )  # fmt: skip
    other = relay_with(
        other_priced, FakeProvider("backup"), quotas={"p": 1}, wall=wall, clock=FakeClock(),
        cache_path=path,
    )  # fmt: skip
    assert (await other.search("first")).provider == "p"
    assert (await early.search("second")).provider == "backup"
    assert early_priced.calls == 0
    await early.aclose()
    await other.aclose()


async def test_without_quota_stop_the_file_is_not_read_before_a_call(
    clock: FakeClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[str] = []
    original = DiskStore.quota_get

    def spy(self: DiskStore, provider: str, period: str) -> tuple[int, bool] | None:
        reads.append(provider)
        return original(self, provider, period)

    relay = relay_with(
        Priced("p", 1), quotas={"p": 5}, wall=Wall(ts(2026, 11, 15)), clock=clock,
        cache_path=tmp_path / "relay.sqlite", quota_stop=False,
    )  # fmt: skip
    monkeypatch.setattr(DiskStore, "quota_get", spy)
    await relay.search("q")
    assert reads == []
    await relay.aclose()


async def test_a_write_of_the_old_period_does_not_wipe_the_new_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Review of 0.4.1 (also in 0.4.0): a November call whose write was held up past midnight
    # replaced December's count in the file, and its credits went into December's count.
    store = DiskStore(tmp_path / "relay.sqlite")
    wall = Wall(ts(2026, 11, 30, 23))
    book = QuotaBook({"p": 100}, store=store, wall_clock=wall)
    entered, release = threading.Event(), threading.Event()
    original = store.quota_add

    def held_up(provider: str, period: str, amount: int) -> tuple[int, bool] | None:
        if period == "2026-11-01":
            entered.set()
            release.wait(5)
        return original(provider, period, amount)

    monkeypatch.setattr(store, "quota_add", held_up)
    late = asyncio.create_task(book.add("p", 4))
    assert await asyncio.to_thread(entered.wait, 5)
    wall.now = ts(2026, 12, 1)
    await book.add("p", 2)
    release.set()
    await late
    assert book.used("p") == 2.0
    assert store.quota_get("p", "2026-12-01") == (2_000_000, False)
    store.close()


def test_the_file_keeps_the_later_period(tmp_path: Path) -> None:
    store = DiskStore(tmp_path / "relay.sqlite")
    assert store.quota_add("p", "2026-12-01", 2) == (2, False)
    assert store.quota_add("p", "2026-11-01", 4) is None
    assert store.quota_raise("p", "2026-11-01", 9) is None
    assert store.quota_get("p", "2026-12-01") == (2, False)
    assert store.quota_add("p", "2027-01-01", 1) == (1, False)  # a new period still starts over
    store.close()


def test_the_applications_decimal_context_changes_no_price() -> None:
    # Review of 0.4.1: prices went through decimal in the caller's context, so a precision of
    # 6 there rounded 0.1234561 down, the cache kept that, and an Inexact trap raised.
    to_micro.cache_clear()
    try:
        with decimal.localcontext() as context:
            context.prec = 6
            context.traps[decimal.Inexact] = True
            assert to_micro(0.1234561, up=True) == 123_457
            assert to_micro(0.1234571, up=True) == 123_458
            assert to_micro(0.1234565) == 123_456  # to the nearest, a tie to the even one
            assert to_micro(1e12) == 10**18
        assert to_micro(0.1234561, up=True) == 123_457  # also from the cache
    finally:
        to_micro.cache_clear()


async def test_reading_the_count_keeps_to_the_time_budget(
    clock: FakeClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Review of 0.4.1: a file held by another process stretched a 20 ms call to 200 ms.
    finished = threading.Event()
    original = DiskStore.quota_get

    def held(self: DiskStore, provider: str, period: str) -> tuple[int, bool] | None:
        time.sleep(0.5)
        try:
            return original(self, provider, period)
        finally:
            finished.set()

    priced = Priced("p", 1)
    relay = relay_with(
        priced, quotas={"p": 5}, wall=Wall(ts(2026, 11, 15)), clock=clock,
        cache_path=tmp_path / "relay.sqlite",
    )  # fmt: skip
    monkeypatch.setattr(DiskStore, "quota_get", held)
    started = time.perf_counter()
    with pytest.raises(AllProvidersFailedError) as info:
        await relay.search("q", time_budget=0.05)
    assert time.perf_counter() - started < 0.4
    assert priced.calls == 0
    assert [attempt.error for attempt in info.value.attempts] == ["TimeBudget"]
    assert await asyncio.to_thread(finished.wait, 5)  # before the file is closed
    await relay.aclose()


@pytest.mark.parametrize(
    "stored", ["zz", "2026-99-99", "", "2027-06-01", "2026-10-01", "2026-12-15"]
)
def test_only_the_next_period_holds_back_a_late_write(tmp_path: Path, stored: str) -> None:
    # Third review of 0.4.1: a damaged period in the file, or one further on, held back every
    # write for good, while the file still counted as working.
    path = tmp_path / "relay.sqlite"
    store = DiskStore(path)
    assert store.quota_get("p", "2026-11-01") == (0, False)  # creates the file
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO quota (provider, period, used, warned) VALUES ('p', ?, 5, 0)",
        (stored,),
    )
    conn.commit()
    conn.close()
    assert store.quota_add("p", "2026-11-01", 1) == (1, False)
    assert store.quota_get("p", "2026-11-01") == (1, False)
    store.close()


async def test_another_reset_day_in_the_file_is_logged_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # Third review of 0.4.1: processes sharing a file with different quota_reset_day values
    # start each other's count over. That is not supported; now it is logged.
    path = tmp_path / "relay.sqlite"
    wall = Wall(ts(2026, 12, 20))
    first, second = DiskStore(path), DiskStore(path)
    day1 = QuotaBook({"p": 10}, reset_day=1, store=first, wall_clock=wall)
    day15 = QuotaBook({"p": 10}, reset_day=15, store=second, wall_clock=wall)
    with caplog.at_level(logging.WARNING, logger="seekrelay"):
        for book in (day1, day1, day15, day1, day15):
            await book.add("p", 1)
    assert [record.getMessage() for record in caplog.records] == [
        "the cache file counts the quota of p from day 1 of the month and this process from"
        " day 15; processes sharing the file need the same quota_reset_day, or each one"
        " starts the count over",
        "the cache file counts the quota of p from day 15 of the month and this process from"
        " day 1; processes sharing the file need the same quota_reset_day, or each one"
        " starts the count over",
    ]
    first.close()
    second.close()


class Reporting(FakeProvider):
    def __init__(self, name: str, wall: Wall) -> None:
        super().__init__(name)
        self.wall = wall

    async def fetch_usage(self) -> ProviderUsage | None:
        self.wall.now = ts(2026, 12, 1)  # the answer comes after midnight
        return ProviderUsage(4, 1000)


async def test_usage_that_arrives_as_a_new_period_begins_is_not_counted(
    clock: FakeClock,
) -> None:
    # Third review of 0.4.1 (also in 0.4.0): November's number, answered after midnight,
    # became December's count.
    wall = Wall(ts(2026, 11, 30, 23))
    relay = relay_with(Reporting("p", wall), quotas={"p": 1000}, wall=wall, clock=clock)
    assert await relay.sync_quotas() == {"p": ProviderUsage(4, 1000)}
    assert relay.status()["p"].quota_used == 0
    assert await relay.sync_quotas() == {"p": ProviderUsage(4, 1000)}  # December's own
    assert relay.status()["p"].quota_used == 4
    await relay.aclose()


async def test_a_read_given_up_on_does_not_open_the_file_after_aclose(
    clock: FakeClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Third review of 0.4.1: the thread of a read that the time budget gave up on opened the
    # file again after aclose() had closed it.
    release, finished = threading.Event(), threading.Event()
    original = DiskStore.quota_get

    def held(self: DiskStore, provider: str, period: str) -> tuple[int, bool] | None:
        release.wait(5)  # running, but the file not touched yet
        try:
            return original(self, provider, period)
        finally:
            finished.set()

    relay = relay_with(
        Priced("p", 1), quotas={"p": 5}, wall=Wall(ts(2026, 11, 15)), clock=clock,
        cache_path=tmp_path / "relay.sqlite",
    )  # fmt: skip
    store = relay._store
    assert store is not None
    monkeypatch.setattr(DiskStore, "quota_get", held)
    with pytest.raises(AllProvidersFailedError):
        await relay.search("q", time_budget=0.05)
    await relay.aclose()
    release.set()
    assert await asyncio.to_thread(finished.wait, 5)
    assert store._conn is None


async def test_a_number_asked_in_a_period_that_ended_is_not_taken() -> None:
    # Fourth review of 0.4.1: sync_quotas() checked the period before the write, and a
    # midnight between the two still put November's number into December.
    book = QuotaBook({"p": 10}, wall_clock=Wall(ts(2026, 12, 1)))
    assert book.period() == "2026-12-01"
    assert await book.raise_to("p", 4, period="2026-11-01") is None
    assert book.used("p") == 0
    assert await book.raise_to("p", 4, period="2026-12-01") == (4.0, False)
