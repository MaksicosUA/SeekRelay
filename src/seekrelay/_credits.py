"""Credits are counted in whole millionths, so that sums and comparisons are exact.

Adding prices as floats loses a little each time: ten calls at 0.1 come to
0.9999999999999999, and a quota of 1 is then never reached. Whole millionths add up exactly
at any scale, and a price with up to six decimals is counted exactly.
"""

from __future__ import annotations

import math
from fractions import Fraction
from functools import lru_cache

MICRO = 1_000_000
"""Millionths of a credit in one credit."""

MAX_MICRO = 2**62
"""Ceiling of every count, well inside the 64-bit integer that SQLite stores."""


@lru_cache(maxsize=256)  # a provider has a few prices, and each call is converted twice
def to_micro(credits: float, *, up: bool = False) -> int:
    """``credits`` in whole millionths, between 0 and :data:`MAX_MICRO`.

    The float is read through its shortest decimal form, so 0.1 is exactly 100 000 and not
    100 000.000000000005. A finer fraction is rounded up with ``up`` (a price: the count must
    never fall short of what was spent) and to the nearest otherwise (a quota or a number a
    provider reported). Zero, negative numbers and NaN are 0; infinity is :data:`MAX_MICRO`.

    Exact fractions, not :mod:`decimal`: its precision and traps belong to the application's
    context, and a precision of 6 there would round a price down.
    """
    number = float(credits)
    if not number > 0:  # also NaN
        return 0
    if math.isinf(number):
        return MAX_MICRO
    exact = Fraction(repr(number)) * MICRO
    micro = math.ceil(exact) if up else round(exact)  # round(): to the nearest, ties to even
    return min(micro, MAX_MICRO)


def from_micro(micro: int) -> float:
    """Millionths back to credits, for the numbers the relay shows."""
    return micro / MICRO
