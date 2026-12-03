"""Monthly credit quotas: count what each provider costs and see the end coming.

The relay adds the estimated cost of every successful call (see
:meth:`~seekrelay.providers.base.SearchProvider.search_credits`) to the provider's count for
the current period. A period starts at 00:00 UTC on ``reset_day`` of each month. With a
:class:`~seekrelay.store.DiskStore` the count lives in the file, so it survives a restart and
is shared by every process that uses the file: before each call to a provider with a quota
the relay reads the count again (:meth:`QuotaBook.refresh`), so a process that has been running
for a while also stops when another one used the quota up. Without a store the count lives in
memory.

Counts and quotas are kept in whole millionths of a credit (see :mod:`seekrelay._credits`), so
the warning and the stop come on the same call at any scale, also after a restart.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from fractions import Fraction

from ._credits import MAX_MICRO, from_micro, to_micro
from .store import DiskStore

__all__ = ["MAX_QUOTA", "QUOTA_LOW_RATIO", "QuotaBook", "period_bounds"]

QUOTA_LOW_RATIO = 0.8
"""Share of a quota after which ``quota_low`` is sent, once per provider and period."""

MAX_QUOTA = 1e12
"""Largest quota in credits: counts are whole millionths in a 64-bit SQLite integer."""

_LOW = Fraction(QUOTA_LOW_RATIO).limit_denominator(1000)  # 4/5: compared in whole numbers


def period_bounds(now: float, reset_day: int) -> tuple[str, float]:
    """The period that contains ``now`` (a ``time.time()`` value).

    Returns its key (the start date, e.g. ``"2026-11-01"``) and the wall-clock time it ends.
    """
    moment = datetime.fromtimestamp(now, timezone.utc)
    year, month = moment.year, moment.month
    if moment.day < reset_day:
        year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    end_year, end_month = (year + 1, 1) if month == 12 else (year, month + 1)
    end = datetime(end_year, end_month, reset_day, tzinfo=timezone.utc)
    return f"{year:04d}-{month:02d}-{reset_day:02d}", end.timestamp()


class _Count:
    __slots__ = ("period", "used", "warned")  # used: whole millionths

    def __init__(self, period: str, used: int = 0, warned: bool = False) -> None:
        self.period = period
        self.used = used
        self.warned = warned


class QuotaBook:
    """Credits used per provider in the current period, against the quotas set."""

    def __init__(
        self,
        quotas: Mapping[str, float],
        *,
        reset_day: int = 1,
        store: DiskStore | None = None,
        wall_clock: Callable[[], float],
    ) -> None:
        if isinstance(reset_day, bool) or not isinstance(reset_day, int):
            raise TypeError("quota_reset_day must be an int")
        if not 1 <= reset_day <= 28:
            raise ValueError("quota_reset_day must be a day of the month from 1 to 28")
        limits: dict[str, int] = {}
        for name, value in quotas.items():
            number = float(value)
            if not math.isfinite(number) or number <= 0:
                raise ValueError(f"the quota of {name} must be a positive number")
            if number > MAX_QUOTA:
                raise ValueError(f"the quota of {name} must be at most {MAX_QUOTA:.0e} credits")
            # At least one millionth: a positive quota has room until something is spent.
            limits[name] = max(to_micro(number), 1)
        self._limits = limits
        self._reset_day = reset_day
        self._store = store
        self._wall_clock = wall_clock
        self._counts: dict[str, _Count] = {}
        period, _ = self._period()
        for name in limits:
            stored = store.quota_get(name, period) if store is not None else None
            self._counts[name] = _Count(period, *stored) if stored else _Count(period)

    def has(self, name: str) -> bool:
        return name in self._limits

    def limit(self, name: str) -> float:
        return from_micro(self._limits[name])

    def used(self, name: str) -> float:
        return from_micro(self._current(name).used)

    def exhausted(self, name: str) -> bool:
        return self._current(name).used >= self._limits[name]

    def period(self) -> str:
        """Key of the period that runs now, e.g. ``"2026-11-01"``."""
        return self._period()[0]

    def resets_at(self) -> float:
        return self._period()[1]

    def seconds_to_reset(self) -> float:
        return max(self.resets_at() - self._wall_clock(), 0.0)

    async def add(self, name: str, amount: float) -> tuple[float, bool]:
        """Count ``amount`` credits. Returns the new total and whether ``quota_low`` is due now.

        The price is rounded up to a whole millionth, so the count never falls short.
        """
        result = await self._write(name, to_micro(amount, up=True), add=True)
        assert result is not None  # only a raise for a given period is refused
        return result

    async def raise_to(
        self, name: str, used: float, *, period: str | None = None
    ) -> tuple[float, bool] | None:
        """Take the provider's own number if it is higher (see ``SeekRelay.sync_quotas``).

        A lower number is not trusted: Tavily's ``/usage`` lagged behind for minutes in the
        live check, so it would undo credits that were really spent. ``period`` is the
        period the number was asked in: if another one runs by the time it is written, it
        is not taken and ``None`` is returned.
        """
        return await self._write(name, to_micro(used), add=False, expected=period)

    async def refresh(self, name: str) -> None:
        """Take up what other processes sharing the file have counted since this one looked.

        The relay calls it before each call to the provider. A lower number in the file (an
        unreadable file, a new period there) changes nothing: within a period a count only
        grows.
        """
        if self._store is None:
            return
        count = self._current(name)
        period = count.period
        stored = await asyncio.to_thread(self._store.quota_get, name, period)
        if stored is None or count.period != period:  # unreadable, or a new period meanwhile
            return
        used, warned = stored
        count.used = max(count.used, used)
        count.warned = count.warned or warned

    async def _write(
        self, name: str, amount: int, *, add: bool, expected: str | None = None
    ) -> tuple[float, bool] | None:
        count = self._current(name)
        period = count.period  # one reading of the clock: the check and the key agree
        if expected is not None and period != expected:
            return None
        result = None
        if self._store is not None:
            write = self._store.quota_add if add else self._store.quota_raise
            result = await asyncio.to_thread(write, name, period, amount)
            if self._current(name).period != period:
                # A new period began while this was written: the credits belong to the old
                # one, which no longer counts (and the file kept the new period's count).
                return from_micro(count.used), False
        if result is not None:
            stored, warned = result
            # Two adds in flight may finish in either order; a count only grows by adding.
            count.used = max(count.used, stored)  # only ever grows within a period
            count.warned = count.warned or warned
        else:
            count.used = min(count.used + amount, MAX_MICRO) if add else max(count.used, amount)
        total = from_micro(count.used)
        if count.warned or count.used * _LOW.denominator < self._limits[name] * _LOW.numerator:
            return total, False
        count.warned = True
        if self._store is not None:
            first = await asyncio.to_thread(self._store.quota_mark_warned, name, period)
            return total, first
        return total, True

    def _current(self, name: str) -> _Count:
        """The provider's count, started over when a new period has begun."""
        count = self._counts[name]
        period, _ = self._period()
        if count.period != period:
            count.period, count.used, count.warned = period, 0, False
        return count

    def _period(self) -> tuple[str, float]:
        return period_bounds(self._wall_clock(), self._reset_day)
