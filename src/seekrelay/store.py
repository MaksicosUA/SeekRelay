"""A SQLite file for the search cache and quota counters, shared by processes.

``sqlite3`` is in the standard library, so this adds no dependency. Every method is blocking
and thread-safe; the relay calls them through ``asyncio.to_thread`` so that the event loop
never waits on the disk. A store never breaks a search: a file that cannot be opened turns
the store off with one warning, and a failed read or write is a cache miss or a skipped
write, logged once.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import stat
import threading
import time
from collections.abc import Callable
from typing import TypeVar

from ._credits import MAX_MICRO, from_micro, to_micro

__all__ = ["DiskStore"]

logger = logging.getLogger("seekrelay")

T = TypeVar("T")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS cache (
    key     TEXT PRIMARY KEY,
    value   TEXT NOT NULL,
    size    INTEGER NOT NULL,
    created REAL NOT NULL,
    expires REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS cache_created ON cache (created);
CREATE INDEX IF NOT EXISTS cache_expires ON cache (expires);
CREATE TABLE IF NOT EXISTS quota (
    provider   TEXT PRIMARY KEY,
    period     TEXT NOT NULL,
    used       REAL NOT NULL,
    warned     INTEGER NOT NULL DEFAULT 0,
    used_micro INTEGER
);
"""
# 0.4.0 kept the count only in ``used`` (credits as a float). 0.4.1 keeps the exact count in
# ``used_micro`` (whole millionths) and still writes ``used``, so that 0.4.0 and 0.4.1 can share
# a file: a 0.4.0 write replaces the row and leaves ``used_micro`` empty, and a reader then
# takes ``used``. Otherwise ``used_micro`` is the count: at billions of credits a float can
# no longer hold every millionth, and ``used`` may read back higher than what was spent.
_BUSY_TIMEOUT = 2.0  # seconds to wait for another process holding the write lock
_WAL_RETRY = 0.01  # seconds between tries to switch a new file to WAL
_PERIOD_KEY = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})")  # a period's start date


class DiskStore:
    """The ``cache`` and ``quota`` tables of one SQLite file.

    The file is created with permissions ``0600``: it holds queries and results. The cache
    is limited by the total size of its values; when a write passes the limit the oldest
    entries go first.
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self._path = os.fspath(path)
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._broken = False
        self._closed = False
        self._error_logged = False
        self._day_logged = False

    @property
    def path(self) -> str:
        return self._path

    @property
    def available(self) -> bool:
        """False once the file could not be opened; the relay then works without it."""
        return not self._broken

    # ------------------------------------------------------------------ cache

    def cache_get(self, key: str, now: float, ttl: float | None = None) -> str | None:
        """The value under ``key`` if it is still fresh.

        ``ttl`` is the reader's own limit: a process with a shorter TTL than the one that
        wrote the entry must not be served it longer than its own setting allows.
        """

        def read(conn: sqlite3.Connection) -> str | None:
            row = conn.execute(
                "SELECT value, created, expires FROM cache WHERE key = ?", (key,)
            ).fetchone()
            if row is None:
                return None
            if row[2] <= now:
                conn.execute("DELETE FROM cache WHERE key = ?", (key,))
                return None
            if ttl is not None and row[1] + ttl <= now:
                return None  # stale for this reader only; the writer's TTL still holds
            return str(row[0])

        return self._run(read, None)

    def cache_set(
        self, key: str, value: str, *, now: float, ttl: float, max_bytes: int | None
    ) -> None:
        size = len(value.encode("utf-8"))
        if max_bytes is not None and size > max_bytes:
            return

        def write(conn: sqlite3.Connection) -> None:
            with _transaction(conn):
                conn.execute(
                    "INSERT OR REPLACE INTO cache (key, value, size, created, expires) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (key, value, size, now, now + ttl),
                )
                conn.execute("DELETE FROM cache WHERE expires <= ?", (now,))
                if max_bytes is None:
                    return
                total = conn.execute("SELECT COALESCE(SUM(size), 0) FROM cache").fetchone()[0]
                if total <= max_bytes:
                    return
                rows = conn.execute("SELECT key, size FROM cache ORDER BY created, key").fetchall()
                doomed = []
                for old_key, old_size in rows:
                    if total <= max_bytes:
                        break
                    doomed.append((old_key,))
                    total -= old_size
                conn.executemany("DELETE FROM cache WHERE key = ?", doomed)

        self._run(write, None)

    def cache_clear(self) -> None:
        self._run(lambda conn: conn.execute("DELETE FROM cache"), None)

    def cache_size_bytes(self) -> int:
        return int(
            self._run(
                lambda conn: conn.execute("SELECT COALESCE(SUM(size), 0) FROM cache").fetchone()[0],
                0,
            )
        )

    # ------------------------------------------------------------------ quota
    # Counts are whole millionths of a credit (see seekrelay._credits).

    def quota_get(self, provider: str, period: str) -> tuple[int, bool] | None:
        """Millionths used and the warned flag of ``provider`` in ``period``; ``None`` if
        unreadable."""

        def read(conn: sqlite3.Connection) -> tuple[int, bool]:
            row = conn.execute(
                "SELECT period, used, warned, used_micro FROM quota WHERE provider = ?",
                (provider,),
            ).fetchone()
            if row is None or row[0] != period:
                return 0, False
            return _stored_micro(row[1], row[3]), bool(row[2])

        return self._run(read, None)

    def quota_add(self, provider: str, period: str, amount: int) -> tuple[int, bool] | None:
        """Add ``amount`` millionths atomically, starting the count over in a new period.

        ``None`` if the file cannot be written or already counts the next period."""
        return self._quota_write(provider, period, amount, add=True)

    def quota_raise(self, provider: str, period: str, used: int) -> tuple[int, bool] | None:
        """Raise the count to ``used`` millionths (the provider's own number); never lower it."""
        return self._quota_write(provider, period, used, add=False)

    def quota_mark_warned(self, provider: str, period: str) -> bool:
        """Set the warned flag. True only for the process that set it, so that several
        processes sharing the file send one warning between them."""

        def write(conn: sqlite3.Connection) -> bool:
            cursor = conn.execute(
                "UPDATE quota SET warned = 1 WHERE provider = ? AND period = ? AND warned = 0",
                (provider, period),
            )
            return cursor.rowcount == 1

        return bool(self._run(write, True))

    def _quota_write(
        self, provider: str, period: str, amount: int, *, add: bool
    ) -> tuple[int, bool] | None:
        def write(conn: sqlite3.Connection) -> tuple[int, bool] | None:
            with _transaction(conn):
                row = conn.execute(
                    "SELECT period, used, warned, used_micro FROM quota WHERE provider = ?",
                    (provider,),
                ).fetchone()
                if row is not None and row[0] != period:
                    if row[0] == _next_period(period):
                        # A call of the period that just ended, written after the new one
                        # began: it must not wipe the new count.
                        return None
                    self._other_day(provider, row[0], period)
                if row is None or row[0] != period:
                    used, warned = min(amount, MAX_MICRO), False
                else:
                    stored = _stored_micro(row[1], row[3])
                    used = min(stored + amount, MAX_MICRO) if add else max(stored, amount)
                    warned = bool(row[2])
                conn.execute(
                    "INSERT OR REPLACE INTO quota (provider, period, used, warned, used_micro) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (provider, period, from_micro(used), int(warned), used),
                )
            return used, warned

        return self._run(write, None)

    # ------------------------------------------------------------------ plumbing

    def close(self) -> None:
        """Close the file for good. A read or write still running in a thread (a call that
        was cancelled, a read the time budget gave up on) then finds it closed and does
        nothing, instead of opening the file again after the relay closed."""
        with self._lock:
            self._closed = True
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def _run(self, operation: Callable[[sqlite3.Connection], T], default: T) -> T:
        with self._lock:
            conn = self._connection()
            if conn is None:
                return default
            try:
                return operation(conn)
            except (sqlite3.Error, OSError) as exc:
                self._log_once("a read or write of the cache file failed", exc)
                return default

    def _connection(self) -> sqlite3.Connection | None:
        if self._conn is not None or self._broken or self._closed:
            return self._conn
        try:
            self._conn = self._open()
        except (sqlite3.Error, OSError) as exc:
            self._broken = True
            self._log_once("the cache file cannot be used; going on without it", exc)
        return self._conn

    def _open(self) -> sqlite3.Connection:
        try:
            # O_EXCL: create it with 0600 or learn that it exists; never widen a umask race.
            os.close(os.open(self._path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600))
        except FileExistsError:
            mode = os.stat(self._path).st_mode
            if os.name == "posix" and mode & (stat.S_IRWXG | stat.S_IRWXO):
                logger.warning(
                    "the cache file can be read by other users of this machine; it holds "
                    "queries and results (chmod 600)"
                )
        conn = sqlite3.connect(
            self._path, timeout=_BUSY_TIMEOUT, isolation_level=None, check_same_thread=False
        )
        try:
            _switch_to_wal(conn)
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_SCHEMA)
            _add_used_micro(conn)
        except sqlite3.Error:
            conn.close()
            raise
        return conn

    def _other_day(self, provider: str, stored: object, period: str) -> None:
        """Warn once when the file counts a quota from another day of the month."""
        theirs, ours = _period_key(stored), _period_key(period)
        if self._day_logged or theirs is None or ours is None or theirs[2] == ours[2]:
            return
        self._day_logged = True
        logger.warning(
            "the cache file counts the quota of %s from day %d of the month and this process "
            "from day %d; processes sharing the file need the same quota_reset_day, or each "
            "one starts the count over",
            provider,
            theirs[2],
            ours[2],
        )

    def _log_once(self, what: str, exc: BaseException) -> None:
        # The class only: an sqlite message can quote the path, which may name the user.
        if not self._error_logged:
            self._error_logged = True
            logger.warning("%s (%s; logged once)", what, type(exc).__name__)
        logger.debug("cache file error", exc_info=True)


def _switch_to_wal(conn: sqlite3.Connection) -> None:
    """Put the file in WAL mode: readers and one writer side by side.

    SQLite does not wait for the lock this needs: while another connection writes to a file
    that is not in WAL mode yet, ``database is locked`` comes at once, whatever the busy
    timeout. Processes that open a new file together run into that, so the switch is tried
    again for up to ``_BUSY_TIMEOUT``. A file already in WAL mode passes on the first try.
    """
    give_up = time.monotonic() + _BUSY_TIMEOUT
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError:
            if time.monotonic() >= give_up:
                raise
            time.sleep(_WAL_RETRY)


def _period_key(key: object) -> tuple[int, int, int] | None:
    """Year, month and day of a period key such as ``2026-11-01``; ``None`` for anything else."""
    found = _PERIOD_KEY.fullmatch(key) if isinstance(key, str) else None
    if found is None:
        return None
    year, month, day = (int(part) for part in found.groups())
    return (year, month, day) if 1 <= month <= 12 and 1 <= day <= 28 else None


def _next_period(period: str) -> str | None:
    """The key of the period after ``period``: ``2026-12-01`` after ``2026-11-01``.

    A late write can only belong to the period right before the one in the file. Any other
    key there (a date further on, text that is no date) is replaced as before, so that a
    damaged row or a clock far ahead cannot stop the counting for good.
    """
    key = _period_key(period)
    if key is None:
        return None
    year, month, day = key
    year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return f"{year:04d}-{month:02d}-{day:02d}"


def _stored_micro(used: object, used_micro: object) -> int:
    """The count of a row: ``used_micro``; ``used`` only if a 0.4.0 process wrote it last."""
    if isinstance(used_micro, int):
        return min(max(used_micro, 0), MAX_MICRO)
    try:
        return to_micro(float(used))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def _add_used_micro(conn: sqlite3.Connection) -> None:
    """Give a file made by 0.4.0 the ``used_micro`` column. Two processes may race here."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(quota)")}
    if "used_micro" in columns:
        return
    try:
        conn.execute("ALTER TABLE quota ADD COLUMN used_micro INTEGER")
    except sqlite3.OperationalError:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(quota)")}
        if "used_micro" not in columns:  # not the race: a real error
            raise


class _transaction:
    """``BEGIN IMMEDIATE`` ... ``COMMIT``: take the write lock first, so that a read followed
    by a write cannot interleave with another process doing the same."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def __enter__(self) -> None:
        self._conn.execute("BEGIN IMMEDIATE")

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self._conn.execute("COMMIT" if exc_type is None else "ROLLBACK")
