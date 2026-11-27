"""Wilson score interval used by the public eval report.

The normal approximation ``p ± z * sqrt(p(1-p)/n)`` is intentionally not used.
It leaves [0, 1] when the rate is 0 or 1.
"""

from __future__ import annotations

import math

WILSON_Z = 1.959963984540054


def wilson_interval(successes: int, n: int, *, z: float = WILSON_Z) -> tuple[float, float]:
    """Two-sided 95% Wilson interval for ``successes`` out of ``n``."""

    if isinstance(successes, bool) or isinstance(n, bool):
        raise ValueError("type")
    if not isinstance(n, int) or n <= 0:
        raise ValueError("n")
    if not isinstance(successes, int) or not 0 <= successes <= n:
        raise ValueError("successes")
    phat = successes / n
    z2 = z * z
    denom = 1.0 + z2 / n
    center = (phat + z2 / (2.0 * n)) / denom
    margin = z * math.sqrt(phat * (1.0 - phat) / n + z2 / (4.0 * n * n)) / denom
    lower = max(0.0, center - margin)
    upper = min(1.0, center + margin)
    # The closed form is 0 or 1 at the edges. Float error can stop just inside.
    if successes == 0:
        lower = 0.0
    if successes == n:
        upper = 1.0
    return (lower, upper)


__all__ = ["WILSON_Z", "wilson_interval"]
