"""Bounded statistics for long-running observation.

A twenty-minute run can keep every observation in a list.  A multi-day one
cannot: at 225 routes and a sample per route per cycle, a 72-hour run
accumulates millions of floats purely to compute a percentile at the end.

:class:`ReservoirSample` keeps a fixed-size, *unbiased* sample of an
unbounded stream (Vitter's Algorithm R), so percentiles computed from it
describe the whole run rather than only its most recent window.  Keeping the
last N instead would be simpler and wrong: an edge that appeared for an hour
on day one would vanish from the record entirely.

Exact aggregates that cost nothing to maintain -- count, sum, min, max --
are tracked separately and are never approximations.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field


@dataclass
class ReservoirSample:
    """Fixed-memory, unbiased sample of a stream of observations.

    Every value seen has an equal probability of being in the reservoir,
    regardless of when it arrived, which is what makes a percentile from it
    representative of the entire run.
    """

    capacity: int = 5_000
    values: list[float] = field(default_factory=list)
    count: int = 0
    total: float = 0.0
    minimum: float = float("inf")
    maximum: float = float("-inf")
    _random: random.Random = field(default_factory=random.Random, repr=False)

    def __post_init__(self) -> None:
        if self.capacity < 1:
            raise ValueError(f"capacity must be positive, got {self.capacity!r}")

    def add(self, value: float) -> None:
        """Record one observation."""
        self.count += 1
        self.total += value
        self.minimum = min(self.minimum, value)
        self.maximum = max(self.maximum, value)

        if len(self.values) < self.capacity:
            self.values.append(value)
            return
        # Algorithm R: the nth item replaces a uniformly chosen slot with
        # probability capacity/n, which keeps every item equally likely.
        index = self._random.randrange(self.count)
        if index < self.capacity:
            self.values[index] = value

    def extend(self, values) -> None:
        for value in values:
            self.add(value)

    @property
    def mean(self) -> float:
        return self.total / self.count if self.count else 0.0

    @property
    def is_truncated(self) -> bool:
        """Whether the stream outgrew the reservoir, making it a sample."""
        return self.count > self.capacity

    def __len__(self) -> int:
        """Number of observations *seen*, not the number retained.

        The distinction matters when reporting how much evidence a figure
        rests on: a percentile drawn from 5,000 retained values may
        summarise a million observations.
        """
        return self.count

    def __iter__(self):
        return iter(self.values)

    def __bool__(self) -> bool:
        return self.count > 0

    def percentile(self, fraction: float) -> float:
        """Linear-interpolated percentile of the retained sample."""
        if not self.values:
            return 0.0
        ordered = sorted(self.values)
        if len(ordered) == 1:
            return ordered[0]
        position = fraction * (len(ordered) - 1)
        lower = int(position)
        upper = min(lower + 1, len(ordered) - 1)
        weight = position - lower
        return ordered[lower] * (1.0 - weight) + ordered[upper] * weight

    def share_at_least(self, threshold: float) -> float:
        """Fraction of the retained sample at or above ``threshold``."""
        if not self.values:
            return 0.0
        return sum(1 for value in self.values if value >= threshold) / len(
            self.values
        )
