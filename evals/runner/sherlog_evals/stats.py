"""Bootstrap confidence intervals with the standard library, so the harness needs no numeric dependencies."""

import random
from collections.abc import Sequence

BOOTSTRAP_RESAMPLES = 10_000
# Fixed so a summary regenerated from the same runs has the same intervals.
BOOTSTRAP_SEED = 7


def bootstrap_ci(values: Sequence[float], level: float = 0.95) -> tuple[float, float] | None:
    """Percentile bootstrap interval for the mean of `values`, or None when there are none."""
    if not values:
        return None
    # Sorted, and a fresh generator per call: the interval depends only on the multiset of values.
    data = sorted(values)
    rng = random.Random(BOOTSTRAP_SEED)  # noqa: S311 -- statistics, not security
    n = len(data)
    # Rounded so float noise cannot push the mean of identical values outside them (3 x 0.7 sums to 2.09999).
    means = sorted(round(sum(rng.choices(data, k=n)) / n, 12) for _ in range(BOOTSTRAP_RESAMPLES))
    tail = (1 - level) / 2
    low = means[int(tail * BOOTSTRAP_RESAMPLES)]
    high = means[int((1 - tail) * BOOTSTRAP_RESAMPLES) - 1]
    return low, high
