"""The cache file: search cache on disk, shared by processes, never in the way of a search."""

from __future__ import annotations

import json
import logging
import multiprocessing
import os
import sqlite3
import stat
import threading
from pathlib import Path

import pytest

from seekrelay import SearchQuery, SearchResponse, SearchResult, SeekRelay
from seekrelay.store import DiskStore

from .conftest import FakeClock, FakeProvider


class Wall:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def make(
    path: Path, *providers: FakeProvider, wall: Wall | None = None, **kwargs: object
) -> SeekRelay:
    return SeekRelay(
        list(providers or [FakeProvider("a")]),
        cache_path=path,
        wall_clock=wall or Wall(),
        clock=FakeClock(),
        **kwargs,  # type: ignore[arg-type]
    )


async def test_a_second_relay_answers_from_the_file(tmp_path: Path) -> None:
    path = tmp_path / "cache.sqlite"
    first = make(path, FakeProvider("a", ["https://example.com/1", "https://example.com/2"]))
    original = await first.search("python asyncio", max_results=2)
    await first.aclose()

    provider = FakeProvider("a")
    second = make(path, provider)
    hit = await second.search("python asyncio", max_results=2)
    assert provider.calls == 0
    assert hit.from_cache
    assert hit.attempts == ()
    assert hit.results == original.results
    assert hit.query == original.query
    assert second.stats().cache_hits == 1
    assert second.stats().providers["a"].credits_used == 0

    # Another query, or the same text with other options, is a miss.
    await second.search("python asyncio", max_results=3)
    assert provider.calls == 1
    await second.aclose()


async def test_entries_expire_with_the_wall_clock(tmp_path: Path) -> None:
    path = tmp_path / "cache.sqlite"
    wall = Wall()
    await make(path, wall=wall, cache_ttl=60).search("q")
    provider = FakeProvider("a")
    relay = make(path, provider, wall=wall, cache_ttl=60)
    wall.now += 61
    await relay.search("q")
    assert provider.calls == 1


async def test_size_limit_drops_the_oldest_first(tmp_path: Path) -> None:
    probe = tmp_path / "probe.sqlite"
    await make(probe).search("one")
    one_entry = DiskStore(probe).cache_size_bytes()  # the three entries differ by a byte or two

    path = tmp_path / "cache.sqlite"
    wall = Wall()
    limit = one_entry * 2 + one_entry // 2
    relay = make(path, wall=wall, cache_max_bytes=limit)
    for text in ("one", "two", "three"):
        await relay.search(text)
        wall.now += 1
    assert 0 < DiskStore(path).cache_size_bytes() <= limit
    conn = sqlite3.connect(path)
    values = [json.loads(v)["query"]["text"] for (v,) in conn.execute("SELECT value FROM cache")]
    conn.close()
    assert sorted(values) == ["three", "two"]


async def test_empty_answers_are_not_stored(tmp_path: Path) -> None:
    path = tmp_path / "cache.sqlite"
    await make(path, FakeProvider("a", [])).search("q")
    assert DiskStore(path).cache_size_bytes() == 0


async def test_clear_cache_empties_the_file(tmp_path: Path) -> None:
    path = tmp_path / "cache.sqlite"
    relay = make(path)
    await relay.search("q")
    relay.clear_cache()
    provider = FakeProvider("a")
    await make(path, provider).search("q")
    assert provider.calls == 1


async def test_no_cache_ttl_means_no_disk_cache(tmp_path: Path) -> None:
    path = tmp_path / "cache.sqlite"
    await make(path, cache_ttl=None).search("q")
    assert DiskStore(path).cache_size_bytes() == 0


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
async def test_file_is_private(tmp_path: Path) -> None:
    path = tmp_path / "cache.sqlite"
    old_umask = os.umask(0)
    try:
        await make(path).search("q")
    finally:
        os.umask(old_umask)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    for extra in ("-wal", "-shm"):
        side = Path(f"{path}{extra}")
        if side.exists():
            assert stat.S_IMODE(side.stat().st_mode) & 0o077 == 0


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
async def test_a_readable_existing_file_is_reported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "cache.sqlite"
    path.touch()
    path.chmod(0o644)
    with caplog.at_level(logging.WARNING, logger="seekrelay"):
        await make(path).search("q")
    assert "can be read by other users" in caplog.text


async def test_the_key_column_holds_no_query_text(tmp_path: Path) -> None:
    path = tmp_path / "cache.sqlite"
    await make(path).search("secret project name")
    conn = sqlite3.connect(path)
    (key,) = conn.execute("SELECT key FROM cache").fetchone()
    conn.close()
    assert len(key) == 64
    assert "secret" not in key


async def test_a_broken_file_never_breaks_a_search(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "cache.sqlite"
    path.write_bytes(b"this is not a database" * 100)
    path.chmod(0o600)
    relay = make(path, quotas={"a": 10})
    with caplog.at_level(logging.WARNING, logger="seekrelay"):
        for text in ("q1", "q2", "q3"):
            response = await relay.search(text)
            assert response.provider == "a"
    assert caplog.text.count("cache file cannot be used") == 1
    assert str(path) not in caplog.text
    assert relay.status()["a"].quota_used == 3  # counted in memory instead
    await relay.aclose()


async def test_bad_entries_are_misses(tmp_path: Path) -> None:
    path = tmp_path / "cache.sqlite"
    relay = make(path)
    await relay.search("q")
    conn = sqlite3.connect(path)
    conn.execute("UPDATE cache SET value = ?", ("{not json",))
    conn.commit()
    conn.close()
    provider = FakeProvider("a")
    await make(path, provider).search("q")
    assert provider.calls == 1

    # An entry under the right key but for another query (written by hand) is ignored.
    conn = sqlite3.connect(path)
    hit = SearchResult("t", "https://e.com/", "s", "a")
    other = SearchResponse(SearchQuery("other"), "a", [hit])
    conn.execute("UPDATE cache SET value = ?", (json.dumps(other.to_dict()),))
    conn.commit()
    conn.close()
    provider = FakeProvider("a")
    assert (await make(path, provider).search("q")).query.text == "q"
    assert provider.calls == 1


async def test_the_disk_is_read_and_written_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop_thread = threading.get_ident()
    threads: list[int] = []
    for name in ("cache_get", "cache_set", "quota_add"):
        original = getattr(DiskStore, name)

        def spy(self: DiskStore, *args: object, _original=original, **kwargs: object) -> object:
            threads.append(threading.get_ident())
            return _original(self, *args, **kwargs)

        monkeypatch.setattr(DiskStore, name, spy)
    relay = make(tmp_path / "cache.sqlite", quotas={"a": 10})
    await relay.search("q")
    assert len(threads) == 3
    assert loop_thread not in threads


def _add_many(path: str, count: int) -> None:
    store = DiskStore(path)
    for _ in range(count):
        assert store.quota_add("a", "2026-11-01", 1) is not None
    store.close()


def test_processes_share_one_count(tmp_path: Path) -> None:
    path = str(tmp_path / "cache.sqlite")
    DiskStore(path).quota_get("a", "2026-11-01")  # create the file first
    context = multiprocessing.get_context("spawn")
    workers = [context.Process(target=_add_many, args=(path, 50)) for _ in range(4)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(60)
        assert worker.exitcode == 0
    assert DiskStore(path).quota_get("a", "2026-11-01") == (200, False)


def _open_together(path: str, barrier: object) -> None:
    barrier.wait(60)  # type: ignore[attr-defined]
    store = DiskStore(path)
    assert store.quota_add("a", "2026-11-01", 1) is not None
    store.close()


def test_processes_opening_a_new_file_together_all_use_it(tmp_path: Path) -> None:
    # Review of 0.4.1, also true of 0.4.0: switching a new file to WAL does not wait for the
    # lock, so about half of 16 processes started together went on without the file.
    path = str(tmp_path / "cache.sqlite")
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(8)
    workers = [context.Process(target=_open_together, args=(path, barrier)) for _ in range(8)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(60)
        assert worker.exitcode == 0
    assert DiskStore(path).quota_get("a", "2026-11-01") == (8, False)


def _new_file_with_a_writer(path: Path) -> sqlite3.Connection:
    """Another process in the middle of a write to a file that is not in WAL mode yet."""
    holder = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    path.chmod(0o600)
    holder.execute("CREATE TABLE other (x)")
    holder.execute("BEGIN IMMEDIATE")
    return holder


def test_the_switch_to_wal_waits_for_another_writer(tmp_path: Path) -> None:
    path = tmp_path / "cache.sqlite"
    holder = _new_file_with_a_writer(path)
    timer = threading.Timer(0.2, holder.execute, ("COMMIT",))
    timer.start()
    try:
        store = DiskStore(path)
        assert store.quota_add("a", "2026-11-01", 1) == (1, False)
        assert store.available
        store.close()
    finally:
        timer.join()
        holder.close()


def test_a_writer_that_keeps_the_lock_turns_the_store_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("seekrelay.store._BUSY_TIMEOUT", 0.2)
    path = tmp_path / "cache.sqlite"
    holder = _new_file_with_a_writer(path)
    try:
        store = DiskStore(path)
        assert store.quota_add("a", "2026-11-01", 1) is None
        assert not store.available
    finally:
        holder.close()


def test_round_trip_of_a_response() -> None:
    response = SearchResponse(
        SearchQuery("q", max_results=3, topic="news", include_domains=["python.org"]),
        "tavily",
        [
            SearchResult(
                "t", "https://python.org/", "s", "tavily", score=0.5, source_engines=("x",)
            ),
            SearchResult("u", "https://docs.python.org/", "", "tavily", published_at="2026"),
        ],
        answer="a",
        latency_ms=12.3,
        request_id="r",
    )
    assert SearchResponse.from_dict(json.loads(json.dumps(response.to_dict()))) == response


@pytest.mark.parametrize(
    "data",
    [
        None,
        [],
        {"query": {"text": "q"}, "provider": "a"},  # no results
        {"query": {"text": ""}, "provider": "a", "results": []},
        {"query": {"text": "q", "colour": "red"}, "provider": "a", "results": []},
        {"query": {"text": "q"}, "provider": 5, "results": []},
        {"query": {"text": "q"}, "provider": "a", "results": [{"title": "t"}]},
        {"query": {"text": "q"}, "provider": "a", "results": [], "attempts": [{"x": 1}]},
        {"query": {"text": "q"}, "provider": "a", "results": [], "latency_ms": "slow"},
    ],
)
def test_from_dict_refuses_what_is_not_a_response(data: object) -> None:
    with pytest.raises(ValueError):
        SearchResponse.from_dict(data)


# --------------------------------------------------------------------------- review fixes


class Surrogate(FakeProvider):
    async def search(self, query: SearchQuery) -> SearchResponse:
        hit = SearchResult("cut \ud83d emoji", "https://example.com/", "snippet \ud83d", self.name)
        return SearchResponse(query=query, provider=self.name, results=[hit])


async def test_a_lone_surrogate_in_a_result_is_stored_and_read_back(tmp_path: Path) -> None:
    path = tmp_path / "cache.sqlite"
    first = await make(path, Surrogate("a")).search("q")
    provider = FakeProvider("a")
    hit = await make(path, provider).search("q")
    assert provider.calls == 0
    assert hit.results == first.results


async def test_a_failing_cache_write_never_fails_the_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(DiskStore, "cache_set", boom)
    assert (await make(tmp_path / "cache.sqlite").search("q")).provider == "a"


@pytest.mark.parametrize(
    "query_patch",
    [{"language": 5}, {"country": 7}, {"include_domains": [None]}, {"max_results": "5"}],
)
async def test_any_malformed_entry_is_a_miss(
    tmp_path: Path, query_patch: dict[str, object]
) -> None:
    path = tmp_path / "cache.sqlite"
    await make(path).search("q")
    conn = sqlite3.connect(path)
    (value,) = conn.execute("SELECT value FROM cache").fetchone()
    data = json.loads(value)
    data["query"].update(query_patch)
    conn.execute("UPDATE cache SET value = ?", (json.dumps(data),))
    conn.commit()
    conn.close()
    provider = FakeProvider("a")
    assert (await make(path, provider).search("q")).provider == "a"
    assert provider.calls == 1


async def test_a_reader_with_a_shorter_ttl_is_not_served_older_entries(tmp_path: Path) -> None:
    path = tmp_path / "cache.sqlite"
    wall = Wall()
    await make(path, wall=wall, cache_ttl=3600).search("q")
    wall.now += 120
    provider = FakeProvider("a")
    await make(path, provider, wall=wall, cache_ttl=60).search("q")
    assert provider.calls == 1
    provider = FakeProvider("a")
    await make(path, provider, wall=wall, cache_ttl=3600).search("q")  # the writer's TTL holds
    assert provider.calls == 0


def test_a_closed_store_does_not_open_the_file_again(tmp_path: Path) -> None:
    # Third review of 0.4.1 (also in 0.4.0, after a cancelled call): a read or write still
    # running in a thread when the relay closed opened the file again.
    store = DiskStore(tmp_path / "cache.sqlite")
    assert store.quota_add("a", "2026-11-01", 1) == (1, False)
    store.close()
    assert store.quota_get("a", "2026-11-01") is None
    assert store.quota_add("a", "2026-11-01", 1) is None
    assert store.cache_get("k", 0.0) is None
    store.cache_set("k", "v", now=0.0, ttl=60, max_bytes=None)
    assert store._conn is None


async def test_clear_cache_after_aclose_still_empties_the_file(tmp_path: Path) -> None:
    # Fourth review of 0.4.1: with the file closed for good, clear_cache() after aclose()
    # left the cached queries and results on disk without a word.
    path = tmp_path / "cache.sqlite"
    relay = make(path)
    await relay.search("q")
    assert DiskStore(path).cache_size_bytes() > 0
    await relay.aclose()
    relay.clear_cache()
    assert DiskStore(path).cache_size_bytes() == 0
    assert relay._store is not None and relay._store._conn is None
