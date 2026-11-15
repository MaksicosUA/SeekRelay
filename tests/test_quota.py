"""Credit counting, monthly quotas, ``quota_low`` and ``sync_quotas``."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from seekrelay import (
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
