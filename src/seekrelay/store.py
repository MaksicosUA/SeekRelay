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
import sqlite3
import stat
import threading
from collections.abc import Callable
from typing import TypeVar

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
    provider TEXT PRIMARY KEY,
    period   TEXT NOT NULL,
    used     REAL NOT NULL,
    warned   INTEGER NOT NULL DEFAULT 0
);
"""
_BUSY_TIMEOUT = 2.0  # seconds to wait for another process holding the write lock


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
        self._error_logged = False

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

    def quota_get(self, provider: str, period: str) -> tuple[float, bool] | None:
        """Credits and the warned flag of ``provider`` in ``period``; ``None`` if unreadable."""

        def read(conn: sqlite3.Connection) -> tuple[float, bool]:
            row = conn.execute(
                "SELECT period, used, warned FROM quota WHERE provider = ?", (provider,)
            ).fetchone()
            if row is None or row[0] != period:
                return 0.0, False
            return float(row[1]), bool(row[2])

        return self._run(read, None)

    def quota_add(self, provider: str, period: str, amount: float) -> tuple[float, bool] | None:
        """Add ``amount`` atomically, starting the count over in a new period."""
        return self._quota_write(provider, period, amount, add=True)

    def quota_raise(self, provider: str, period: str, used: float) -> tuple[float, bool] | None:
        """Raise the count to ``used`` (the provider's own number); never lower it."""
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
        self, provider: str, period: str, amount: float, *, add: bool
    ) -> tuple[float, bool] | None:
        def write(conn: sqlite3.Connection) -> tuple[float, bool]:
            with _transaction(conn):
                row = conn.execute(
                    "SELECT period, used, warned FROM quota WHERE provider = ?", (provider,)
                ).fetchone()
                if row is None or row[0] != period:
                    used, warned = amount, False
                else:
                    used = float(row[1]) + amount if add else max(float(row[1]), amount)
                    warned = bool(row[2])
                conn.execute(
                    "INSERT OR REPLACE INTO quota (provider, period, used, warned) "
                    "VALUES (?, ?, ?, ?)",
                    (provider, period, used, int(warned)),
                )
            return used, warned

        return self._run(write, None)

    # ------------------------------------------------------------------ plumbing

    def close(self) -> None:
        with self._lock:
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
        if self._conn is not None or self._broken:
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
            conn.execute("PRAGMA journal_mode=WAL")  # readers and one writer side by side
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_SCHEMA)
        except sqlite3.Error:
            conn.close()
            raise
        return conn

    def _log_once(self, what: str, exc: BaseException) -> None:
        # The class only: an sqlite message can quote the path, which may name the user.
        if not self._error_logged:
            self._error_logged = True
            logger.warning("%s (%s; logged once)", what, type(exc).__name__)
        logger.debug("cache file error", exc_info=True)


class _transaction:
    """``BEGIN IMMEDIATE`` ... ``COMMIT``: take the write lock first, so that a read followed
    by a write cannot interleave with another process doing the same."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def __enter__(self) -> None:
        self._conn.execute("BEGIN IMMEDIATE")

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self._conn.execute("COMMIT" if exc_type is None else "ROLLBACK")
