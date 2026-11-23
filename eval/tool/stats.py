"""Exact McNemar and nearest-rank percentile. Standard library only."""

from __future__ import annotations

import math
from collections.abc import Sequence


def exact_mcnemar(plus: int, minus: int) -> float:
    """Two-sided exact McNemar p-value for one pair of arms.

    ``plus`` is the number of questions the candidate got right and the
    baseline got wrong. ``minus`` is the opposite. Ties are not included.
    """

    if isinstance(plus, bool) or isinstance(minus, bool):
        raise ValueError("type")
    if not isinstance(plus, int) or not isinstance(minus, int) or plus < 0 or minus < 0:
        raise ValueError("count")
    n = plus + minus
    if n == 0:
        return 1.0
    threshold = math.comb(n, plus)
    total = sum(math.comb(n, k) for k in range(n + 1) if math.comb(n, k) <= threshold)
    return total / (2**n)


def percentile(values: Sequence[float], percent: float) -> float:
    """Nearest-rank percentile. ``percent`` is in 0..100."""

    if not values:
        raise ValueError("values")
    if not 0 <= percent <= 100:
        raise ValueError("percent")
    ordered = sorted(values)
    rank = max(0, math.ceil(percent / 100 * len(ordered)) - 1)
    return float(ordered[min(rank, len(ordered) - 1)])


__all__ = ["exact_mcnemar", "percentile"]
