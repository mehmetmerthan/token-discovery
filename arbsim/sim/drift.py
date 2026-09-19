"""The price moves while the transaction is in flight, so trades can lose.

Forty-two of forty-two simulated trades won in the twelve-hour run, and
that was structural rather than lucky.  The engine prices a cycle from a
chain-confirmed snapshot, decides on that price, and fills at the same
price.  ``bot.py`` said so outright: "every input to the outcome is known
... the loss only exists if we act."

That is true only while the state pricing the trade is still the state at
execution, and it never is.  A transaction submitted at T lands at T+L,
and in that window the pool moves -- ordinary flow, and other searchers
racing for the same gap.  With no such window no trade can lose, which
makes the reported profit an upper bound rather than an expectation.

Measured over 1,191 chain reads per pool, the window is not small next to
the edges being traded::

    AKE   bsc        1s: 9/30/78 bps      2s: 11/37/100     (med/p90/p99)
    ZAMA  ethereum  10s: 5/43/79          30s: 25/73/137
    HANA  bsc        2s: 0/3/20            5s: 0/6/28
    PIN   ethereum   every horizon 0/0/0 -- a pool nobody trades

AKE's headroom is 52 bps against a 37 bps p90 at its chain's latency: one
trade in ten faces drift consuming three quarters of its margin.

Two choices here matter, and both are made to avoid assuming.

*The magnitude is bootstrapped, not fitted.*  A normal distribution would
put p90 at about 2.4 times the median; AKE's real ratio is 3.3, so a
fitted normal would understate exactly the tail that turns a decided win
into a loss.  Drawing from the route's own observed moves reproduces
whatever shape the route actually has, including that tail.

*Time scaling is square-root, which the data shows is conservative.*
Samples arrive at the confirmation interval, and the latency of interest
is shorter, so a move has to be rescaled.  Against AKE's measured curve,
sqrt scaling over-predicts at every horizon past one second (12.7 against
11 at 2s, 49.3 against 39 at 30s).  Over-predicting drift understates
profit, which is the direction to be wrong in.

The displacement is symmetric.  Racing is adversely skewed -- the searcher
who beats us takes the gap and leaves us the worse side -- but that is a
second claim needing its own evidence, and symmetric drift alone already
produces losses.  Shipping the defensible half first is deliberate.
"""

from __future__ import annotations

import math
import random
from collections import deque
from dataclasses import dataclass, field

MIN_SAMPLES = 8
"""Below this there is nothing to bootstrap from, and inventing a
distribution would be the assumption this module exists to remove."""

MAX_SAMPLES = 512

DEFAULT_LATENCY_SECONDS: dict[str, float] = {
    "bsc": 2.0,  # ~0.75s blocks, two for safety
    "arbitrum": 2.0,
    "base": 4.0,  # ~2s blocks
    "polygon": 4.0,
    "optimism": 4.0,
    "ethereum": 15.0,  # ~12s blocks
    "avalanche": 4.0,
}
"""Time from submitting to landing, by chain. Block times are facts; the
multiple is a judgement, and a generous one."""


def latency_for(chain: str) -> float:
    return DEFAULT_LATENCY_SECONDS.get(chain.lower(), 12.0)


@dataclass
class ExecutionDrift:
    """One route's record of how far its pool moves, and how fast.

    Fed from chain confirmations, which is the only price series the
    engine sees that is not the feed.  Each consecutive pair gives an
    observed move and the time it took, normalised to a per-root-second
    figure so that samples taken at uneven intervals stay comparable.
    """

    latency_seconds: float = 12.0
    seed: int = 0
    _samples: deque = field(default_factory=lambda: deque(maxlen=MAX_SAMPLES))
    _last: tuple[float, float] | None = None
    _rng: random.Random | None = None

    def __post_init__(self) -> None:
        self._rng = random.Random(self.seed)

    def observe(self, timestamp: float, price: float) -> None:
        """Record a chain-confirmed price and the move since the last one."""
        if price <= 0:
            return
        if self._last is not None:
            previous_t, previous_price = self._last
            elapsed = timestamp - previous_t
            if elapsed > 0 and previous_price > 0:
                move_bps = abs(price / previous_price - 1.0) * 10_000.0
                # Per root second, so a 40s gap and a 20s gap compare.
                self._samples.append(move_bps / math.sqrt(elapsed))
        self._last = (timestamp, price)

    @property
    def count(self) -> int:
        return len(self._samples)

    @property
    def ready(self) -> bool:
        return self.count >= MIN_SAMPLES

    def typical_bps(self) -> float:
        """Median displacement over the execution window, in bps."""
        if not self.ready:
            return 0.0
        ordered = sorted(self._samples)
        median = ordered[len(ordered) // 2]
        return median * math.sqrt(self.latency_seconds)

    def draw_bps(self) -> float:
        """A signed displacement for one execution.

        Bootstrapped: the magnitude is one of the route's own observed
        moves, rescaled to the latency window, and the sign is a coin
        flip.  Nothing about the shape of the distribution is assumed.

        Zero when there is not enough history, which means a route the
        engine has barely confirmed trades as it always did.  That is a
        real limitation rather than a safe default, and the report counts
        how often it applies.
        """
        if not self.ready or self._rng is None:
            return 0.0
        magnitude = self._rng.choice(list(self._samples)) * math.sqrt(
            self.latency_seconds
        )
        return magnitude if self._rng.random() < 0.5 else -magnitude
