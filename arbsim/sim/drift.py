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

The displacement was symmetric at first.  Racing is adversely skewed -- the
searcher who beats us takes the gap and leaves us the worse side -- and
that claim now has its own evidence channel: when a route's gap was open
on one chain read, the engine reads the pool again on the next cycle
whether or not the screen still flags it, and records how far the price
moved *toward closing the gap*.  Once a route has enough of those the
draw comes from them, signed, and a move toward closing reduces the DEX
leg's proceeds.  A route without enough follow-ups keeps the coin flip,
and the report says how many draws were which.  On BR, sampled at one
second, the gap decayed by 0.6 bps within 2 s, 1.8 within 6 s and 9.4
within 30 s on average: the sign was not a coin flip.

How a follow-up move is rescaled to the chain's latency was measured
rather than assumed.  On AKE, sampled every second for three hours, the
pool moved 135 bps toward closing within 2 s of the condition being met,
163 within 4 s and 162 within 6 s: the whole reversal happens inside the
first block or two.  Square-root scaling from a 6 s follow-up would have
charged 93 bps at 2 s; linear scaling 54.  So a follow-up move is never
scaled *down* for a latency shorter than the follow-up interval -- the
move seen at 6 s is charged in full at 2 s -- and only scaled up, by the
square root of time, for a latency longer than it (Ethereum's 15 s
against a 6 s cadence).  Where closing is gradual (BR: 1.7 bps at 2 s,
3.6 at 6 s) this overstates the 2 s move by a couple of basis points,
which is the direction to be wrong in.  A follow-up later than
``MAX_CONDITIONAL_HORIZON_SECONDS`` says little about a two-second window
and is dropped.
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

MAX_CONDITIONAL_HORIZON_SECONDS = 30.0
"""A follow-up read later than this after an open-gap observation is not
evidence about the latency window and is dropped rather than rescaled."""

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
    max_horizon_seconds: float = MAX_CONDITIONAL_HORIZON_SECONDS
    conditional_draws: int = 0
    """Draws taken from the route's own open-gap follow-ups."""
    symmetric_draws: int = 0
    """Draws taken from the coin-flip bootstrap for want of follow-ups."""
    _samples: deque = field(default_factory=lambda: deque(maxlen=MAX_SAMPLES))
    _conditional: deque = field(default_factory=lambda: deque(maxlen=MAX_SAMPLES))
    _last: tuple[float, float] | None = None
    _open_gap: tuple[float, float, int] | None = None
    """``(timestamp, price, closing direction)`` of the last observation
    made while the gap was open; the next observation closes the sample."""
    _rng: random.Random | None = None

    def __post_init__(self) -> None:
        self._rng = random.Random(self.seed)

    def observe(
        self,
        timestamp: float,
        price: float,
        gap_open: bool = False,
        closing_direction: int = 0,
    ) -> None:
        """Record a chain-confirmed price and the move since the last one.

        ``gap_open`` says whether the screen saw a tradeable gap at this
        instant, and ``closing_direction`` which way the pool price would
        have to move to close it: ``+1`` up (the CEX bid sits above the
        pool), ``-1`` down.  The *next* observation then yields a signed
        move toward closing, which is the conditional sample.
        """
        if price <= 0:
            return
        if self._last is not None:
            previous_t, previous_price = self._last
            elapsed = timestamp - previous_t
            if elapsed > 0 and previous_price > 0:
                move_bps = abs(price / previous_price - 1.0) * 10_000.0
                # Per root second, so a 40s gap and a 20s gap compare.
                self._samples.append(move_bps / math.sqrt(elapsed))
        if self._open_gap is not None:
            opened_at, opened_price, direction = self._open_gap
            elapsed = timestamp - opened_at
            if 0 < elapsed <= self.max_horizon_seconds and opened_price > 0:
                closing_bps = (price / opened_price - 1.0) * 10_000.0 * direction
                # Kept with its own horizon: the rescaling to the latency is
                # decided at draw time, and never scales a move down.
                self._conditional.append((closing_bps, elapsed))
        self._open_gap = (
            (timestamp, price, closing_direction)
            if gap_open and closing_direction
            else None
        )
        self._last = (timestamp, price)

    @property
    def count(self) -> int:
        return len(self._samples)

    @property
    def ready(self) -> bool:
        return self.count >= MIN_SAMPLES

    @property
    def conditional_count(self) -> int:
        return len(self._conditional)

    @property
    def conditional_ready(self) -> bool:
        return self.conditional_count >= MIN_SAMPLES

    def _to_latency(self, closing_bps: float, elapsed: float) -> float:
        """A follow-up move rescaled to the latency window; never downward.

        The reversal after an open gap completes within a block or two
        (AKE: 135 bps at 2 s of a 162 bps move at 6 s), so a move seen at
        the follow-up interval is charged in full at any shorter latency.
        A longer latency scales it up by the square root of time.
        """
        if self.latency_seconds <= elapsed or elapsed <= 0:
            return closing_bps
        return closing_bps * math.sqrt(self.latency_seconds / elapsed)

    def typical_closing_bps(self) -> float:
        """Median move toward closing over the latency window, in bps.

        Positive means the gap typically narrows before the transaction
        lands, which is the adverse case; zero when there is no history.
        """
        if not self.conditional_ready:
            return 0.0
        ordered = sorted(self._to_latency(move, elapsed) for move, elapsed in self._conditional)
        return ordered[len(ordered) // 2]

    def typical_bps(self) -> float:
        """Median displacement over the execution window, in bps."""
        if not self.ready:
            return 0.0
        ordered = sorted(self._samples)
        median = ordered[len(ordered) // 2]
        return median * math.sqrt(self.latency_seconds)

    def draw_bps(self) -> float:
        """A signed displacement for one execution, favourable when positive.

        With enough open-gap follow-ups the draw is one of the route's own
        observed moves toward closing, rescaled to the latency window and
        negated: a gap that narrows in flight pays the DEX leg less.
        Otherwise the magnitude is one of the route's unconditional moves
        and the sign is a coin flip.  Nothing about the shape of either
        distribution is assumed, and the report counts which kind each
        trade received.

        Zero when there is not enough history, which means a route the
        engine has barely confirmed trades as it always did.  That is a
        real limitation rather than a safe default, and the report counts
        how often it applies.
        """
        if self._rng is None:
            return 0.0
        if self.conditional_ready:
            self.conditional_draws += 1
            move, elapsed = self._rng.choice(list(self._conditional))
            return -self._to_latency(move, elapsed)
        if not self.ready:
            return 0.0
        self.symmetric_draws += 1
        magnitude = self._rng.choice(list(self._samples)) * math.sqrt(
            self.latency_seconds
        )
        return magnitude if self._rng.random() < 0.5 else -magnitude
