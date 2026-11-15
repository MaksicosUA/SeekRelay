"""Monthly credit quotas: count what each provider costs and see the end coming.

The relay adds the estimated cost of every successful call (see
:meth:`~seekrelay.providers.base.SearchProvider.search_credits`) to the provider's count for
the current period. A period starts at 00:00 UTC on ``reset_day`` of each month. With a
:class:`~seekrelay.store.DiskStore` the count lives in the file, so it survives a restart and
is shared by every process that uses the file; without one it lives in memory.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Mapping
from datetime import datetime, timezone

from .store import DiskStore

__all__ = ["QUOTA_LOW_RATIO", "QuotaBook", "period_bounds"]

QUOTA_LOW_RATIO = 0.8
"""Share of a quota after which ``quota_low`` is sent, once per provider and period."""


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
    __slots__ = ("period", "used", "warned")

    def __init__(self, period: str, used: float = 0.0, warned: bool = False) -> None:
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
        limits: dict[str, float] = {}
        for name, value in quotas.items():
            number = float(value)
            if not math.isfinite(number) or number <= 0:
                raise ValueError(f"the quota of {name} must be a positive number")
            limits[name] = number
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
        return self._limits[name]

    def used(self, name: str) -> float:
        return self._current(name).used

    def exhausted(self, name: str) -> bool:
        return self.used(name) >= self._limits[name]

    def resets_at(self) -> float:
        return self._period()[1]

    def seconds_to_reset(self) -> float:
        return max(self.resets_at() - self._wall_clock(), 0.0)

    async def add(self, name: str, amount: float) -> tuple[float, bool]:
        """Count ``amount`` credits. Returns the new total and whether ``quota_low`` is due now."""
        return await self._write(name, amount, add=True)

    async def raise_to(self, name: str, used: float) -> tuple[float, bool]:
        """Take the provider's own number if it is higher (see ``SeekRelay.sync_quotas``).

        A lower number is not trusted: Tavily's ``/usage`` lagged behind for minutes in the
        live check, so it would undo credits that were really spent.
        """
        return await self._write(name, used, add=False)

    async def _write(self, name: str, amount: float, *, add: bool) -> tuple[float, bool]:
        count = self._current(name)
        period = count.period
        result = None
        if self._store is not None:
            write = self._store.quota_add if add else self._store.quota_raise
            result = await asyncio.to_thread(write, name, period, amount)
        if result is not None:
            used, warned = result
            # Two adds in flight may finish in either order; a count only grows by adding.
            count.used = max(count.used, used)  # only ever grows within a period
            count.warned = count.warned or warned
        else:
            count.used = count.used + amount if add else max(count.used, amount)
        if count.warned or count.used < QUOTA_LOW_RATIO * self._limits[name]:
            return count.used, False
        count.warned = True
        if self._store is not None:
            first = await asyncio.to_thread(self._store.quota_mark_warned, name, period)
            return count.used, first
        return count.used, True

    def _current(self, name: str) -> _Count:
        """The provider's count, started over when a new period has begun."""
        count = self._counts[name]
        period, _ = self._period()
        if count.period != period:
            count.period, count.used, count.warned = period, 0.0, False
        return count

    def _period(self) -> tuple[str, float]:
        return period_bounds(self._wall_clock(), self._reset_day)
