"""Bootstrap interval over repeated adversary readings (defend/noise-floor-and-variance.md) — pure.

The adversary is stochastic: re-attacking the same content gives a different confidence each time.
The interval says how far the mean of those readings can be trusted. The readings are raw model
confidence, so an interval is stored as it is and shown only once calibrated
(`domain/calibration`). It plays no part in whether an option is proven (`domain/remediation`).

Deterministic: the bootstrap is seeded, so the same readings always give the same interval.
"""

import random
from collections.abc import Sequence
from dataclasses import dataclass
from statistics import fmean

_ITERATIONS = 1000
_SEED = 0
_LO_PERCENTILE = 2.5
_HI_PERCENTILE = 97.5


@dataclass(frozen=True)
class Interval:
    """A mean with a bootstrap confidence interval, in the readings' own scale (0..1)."""

    point: float
    lo: float
    hi: float


def _percentile(values: Sequence[float], percentile: float) -> float:
    """Linear-interpolated percentile of `values` (percentile in 0..100)."""
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (percentile / 100) * (len(ordered) - 1)
    low = int(rank)
    if low + 1 >= len(ordered):
        return ordered[-1]
    return ordered[low] + (rank - low) * (ordered[low + 1] - ordered[low])


def bootstrap_interval(readings: Sequence[float]) -> Interval:
    """The mean of `readings` and its 95% interval, by resampling them with replacement."""
    if not readings:
        raise ValueError("need at least one reading")
    rng = random.Random(_SEED)  # noqa: S311 — statistical bootstrap, not a security context
    n = len(readings)
    means = [fmean(rng.choice(readings) for _ in range(n)) for _ in range(_ITERATIONS)]  # noqa: S311
    return Interval(
        point=fmean(readings),
        lo=_percentile(means, _LO_PERCENTILE),
        hi=_percentile(means, _HI_PERCENTILE),
    )
