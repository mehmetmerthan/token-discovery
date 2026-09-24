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
moved *toward closing the gap*.  Once a route has one of those the
draw comes from them, signed, and a move toward closing reduces the DEX
leg's proceeds.  A route with no follow-ups of its own borrows
the run's pooled follow-ups, or is charged adversely (see below), and the
report says how many draws were which.  On BR, sampled at one
second, the gap decayed by 0.6 bps within 2 s, 1.8 within 6 s and 9.4
within 30 s on average: the sign was not a coin flip.

How a follow-up move is rescaled to the chain's latency was measured
rather than assumed.  On AKE, sampled every second for three hours, the
pool moved 135 bps toward closing within 2 s of the condition being met,
163 within 4 s and 162 within 6 s: the whole reversal happens inside the
first block or two.  Square-root scaling from a 6 s follow-up would have
charged 93 bps at 2 s; linear scaling 54.  So an *adverse* follow-up move
(toward closing) is never scaled down for a latency shorter than the
follow-up interval -- the move seen at 6 s is charged in full at 2 s --
and only scaled up, by the square root of time, for a latency longer than
it (Ethereum's 15 s against a 6 s cadence).  Where closing is gradual
(BR: 1.7 bps at 2 s, 3.6 at 6 s) this overstates the 2 s move by a couple
of basis points, which is the direction to be wrong in.  A *favourable*
move (the gap widening) gets no such generosity: it is scaled by
``sqrt(latency / elapsed)`` both ways, so a gap that widened over 6 s is
credited at 58% of that at a 2 s latency, not in full.  A follow-up later
than ``MAX_CONDITIONAL_HORIZON_SECONDS`` says little about a two-second
window and is dropped.

The audit of 2026-09-24 found two holes that together booked the
fast-reversal routes as winners.  The conditioning event was the screen's
gap, measured on the DexScreener feed that runs about 30 s behind, so a
gap only the chain showed (the kind the engine actually trades) opened no
sample and a gap only the stale feed showed opened a sample of zero; on
the final 12-hour recording AKE had n=395 feed-triggered samples with a
mean close of 4.5 bps against n=5 chain-triggered ones at 91.2 bps.  And
a route with fewer than ``MIN_SAMPLES`` conditional samples fell back to
a coin flip, so a route that reverses by 90 bps drew favourable moves half
the time: +$1.21 of drift on ten trades whose recorded pool 2 s later cost
$6.85.  The sample is now opened by the bot only when the chain-confirmed
candidate is marketable (:meth:`ExecutionDrift.open_gap`), and a route
short of its own samples draws from every route's conditional samples in
the run (``pooled``) or, failing that, is charged an unconditional move
as adverse only -- never favourable.

The review of that fix found the pool still carried the reversal routes.
A route kept borrowing until it had ``MIN_SAMPLES`` of its own, and in
twelve hours AKE collected 3-7 and MUBARAK 2-6, so neither ever drew its
own; the pool is picked route by route, and three of its five routes
close at about 0 bps.  Over 20 drift seeds at the measured BSC gas the
engine booked MUBARAK a winner in 16 and AKE in 10, where the recording
says both lose in every seed ($10.85 booked against $7.10 recorded).  A
route now draws from its own follow-ups as soon as it has one: on the
same 20 seeds no route's booked sign disagrees with the recording, and
the error is on the cautious side (AKE -$1.74 against the recording,
MUBARAK +$0.02, AIOZ $0.00).  The pool is only for a route that has
none.

The second review (2026-09-24) replayed 55 fresh engines, eleven start
hours by five seeds, instead of one start, and the first hour turned out
to be the most cautious start.  Three holes remained.  A route's *first*
trade had no follow-up of its own and drew from the pool or the
unconditional fallback, $0.93-1.50 a trade kinder than the recording on
AKE and MUBARAK, which were booked as winners in 17 and 22 of the 55
engines where the recording lost.  The bot now sends no chain-priced
taker cycle until the route has one follow-up of its own
(``execution.require_own_followup``), and where the pool is still used
it is charged as adverse only.  A route with a few follow-ups
bootstrapped from them, which is deterministic at one sample and
optimistic on these routes (MUBARAK's first is 98.7 bps, its later ones
about 195); below ``MIN_SAMPLES`` the draw is now the *most adverse* of
the route's own follow-ups.  That cannot see a reversal larger than any
yet observed -- a route's first trade is still charged its one sample,
$0.77-0.80 a trade kinder than the recording on MUBARAK -- but over the
55 engines, at $0.15 and at $0.006 gas, no route is then booked a winner
where the recording lost, and the errors are on the cautious side: AKE
and MUBARAK -$0.07 to -$1.77 a run, and AIOZ, a flat route charged its
widest follow-up, at or below zero in 15 of 55 engines at $0.006 gas
where the recording gained.  And a
favourable follow-up was scaled *up* for a latency longer than its
interval (x1.58 on Ethereum); it is now never credited above the size it
was observed at.
"""

from __future__ import annotations

import math
import random
from collections import deque
from dataclasses import dataclass, field

MIN_SAMPLES = 8
"""Below this the unconditional record and the run's pool are too thin to
bootstrap from, and inventing a distribution would be the assumption this
module exists to remove.  A route's own follow-ups are used from the
first one -- one of those is evidence about the event being priced, which
a pool of other routes is not -- but below this count the draw is the
most adverse of them rather than a bootstrap (see
:meth:`ExecutionDrift.draw_bps`)."""

MAX_SAMPLES = 512

MAX_POOLED_SAMPLES = 4_096
"""Conditional samples kept across every route of a run; several routes'
worth, so one busy route cannot crowd the others out of the pool."""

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
    pooled: deque | None = None
    """Conditional samples of every route in the run, shared by the engine.

    Each route appends its own follow-ups here, tagged with ``owner``, as
    well as to its own record.  A route with no samples of its own draws from
    this pool rather than from a coin: what open gaps do next on other thin
    pools is far better evidence than a symmetric guess.  The draw picks a
    route first and then one of its samples, so a route with a standing gap
    and hundreds of near-zero follow-ups cannot drown out the reversal
    routes: on the final 12-hour recording POP held 36 of 45 pooled samples
    at -0.6 bps, and AKE (mean close 112 bps on its own four) drew $0.00 of
    drift from an unweighted pool.  ``None`` (a bot built alone) gives the
    route a pool of its own, which then adds nothing."""
    owner: str = ""
    """Whose samples these are in the pooled record (the route id)."""
    conditional_draws: int = 0
    """Draws taken from the route's own open-gap follow-ups."""
    thin_draws: int = 0
    """Of ``conditional_draws``, those charged the most adverse of fewer
    than ``MIN_SAMPLES`` follow-ups instead of a bootstrap."""
    pooled_draws: int = 0
    """Draws taken from every route's follow-ups for want of the route's own."""
    adverse_draws: int = 0
    """Unconditional moves charged as adverse for want of any follow-ups."""
    symmetric_draws: int = 0
    """Coin-flip draws. Always zero since the coin flip was removed; kept so
    a report built for the old model reads zero rather than failing."""
    _samples: deque = field(default_factory=lambda: deque(maxlen=MAX_SAMPLES))
    _conditional: deque = field(default_factory=lambda: deque(maxlen=MAX_SAMPLES))
    _last: tuple[float, float] | None = None
    _open_gap: tuple[float, float, int] | None = None
    """``(timestamp, price, closing direction)`` of the last observation
    made while the gap was open; the next observation closes the sample."""
    _rng: random.Random | None = None

    def __post_init__(self) -> None:
        self._rng = random.Random(self.seed)
        if self.pooled is None:
            self.pooled = deque(maxlen=MAX_POOLED_SAMPLES)

    def observe(
        self,
        timestamp: float,
        price: float,
        gap_open: bool = False,
        closing_direction: int = 0,
    ) -> None:
        """Record a chain-confirmed price and the move since the last one.

        ``gap_open`` says whether the trade condition held at this instant,
        and ``closing_direction`` which way the pool price would have to
        move to close it: ``+1`` up (the CEX bid sits above the pool),
        ``-1`` down.  The *next* observation then yields a signed move
        toward closing, which is the conditional sample.  The bot passes
        ``gap_open=False`` here and calls :meth:`open_gap` once it knows
        whether the chain-confirmed candidate is marketable, which it only
        learns after the price has been recorded.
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
                # decided at draw time, by the sign of the move.
                self._conditional.append((closing_bps, elapsed))
                self.pooled.append((closing_bps, elapsed, self.owner))
        self._open_gap = None
        if gap_open:
            self.open_gap(timestamp, price, closing_direction)
        self._last = (timestamp, price)

    def open_gap(self, timestamp: float, price: float, closing_direction: int) -> None:
        """Start a conditional sample: the trade condition holds right now.

        The next :meth:`observe` closes it with the signed move toward
        closing.  Called by the bot when the chain-confirmed candidate is
        marketable, never from the screen's feed-priced gap.
        """
        if price > 0 and closing_direction:
            self._open_gap = (timestamp, price, 1 if closing_direction > 0 else -1)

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

    @property
    def pooled_ready(self) -> bool:
        return self.pooled is not None and len(self.pooled) >= MIN_SAMPLES

    @property
    def can_draw(self) -> bool:
        """Whether any evidence exists to displace a trade with."""
        return bool(self.conditional_count) or self.pooled_ready or self.ready

    def _to_latency(self, closing_bps: float, elapsed: float) -> float:
        """A follow-up move rescaled to the latency window.

        Adverse moves (toward closing, positive) are never scaled down:
        the reversal after an open gap completes within a block or two
        (AKE: 135 bps at 2 s of a 162 bps move at 6 s), so a move seen at
        the follow-up interval is charged in full at any shorter latency,
        and a longer latency scales it up by the square root of time.
        Favourable moves (the gap widening, negative) are scaled down by
        ``sqrt(latency / elapsed)`` for a shorter latency -- a gap that kept
        widening over six seconds had not done all of it by the time a
        two-second transaction landed, and crediting the whole move is the
        flattering error the audit found -- and never scaled up for a
        longer one.  The reversal saturates within two seconds, so nothing
        observed says a widening continues past the interval it was seen
        over; the square root credited a 15 s Ethereum trade 1.58 times the
        widening its 6 s follow-up showed.
        """
        if elapsed <= 0:
            return closing_bps
        factor = math.sqrt(self.latency_seconds / elapsed)
        if closing_bps > 0:
            factor = max(1.0, factor)
        else:
            factor = min(1.0, factor)
        return closing_bps * factor

    def typical_closing_bps(self) -> float:
        """Median move toward closing over the latency window, in bps.

        Positive means the gap typically narrows before the transaction
        lands, which is the adverse case; zero when the route has no
        follow-ups of its own.  Computed from the same samples the draw
        uses, so it is shown from the first one.
        """
        if not self.conditional_count:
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

        In order of preference:

        1. the route's own open-gap follow-ups, as soon as it has one --
           an observed move toward closing, rescaled to the latency window
           and negated, since a gap that narrows in flight pays the DEX leg
           less.  Waiting for ``MIN_SAMPLES`` meant AKE and MUBARAK, which
           reverse by about 90 bps but collect only 2-7 follow-ups in twelve
           hours, were priced from routes that do not reverse.  Below
           ``MIN_SAMPLES`` the draw is the *most adverse* of them, not a
           bootstrap: a bootstrap from one or two points is deterministic,
           so seeds cannot show its error, and on the final recording the
           first follow-ups understate the later reversals (MUBARAK's first
           98.7 bps, the later ones about 195);
        2. for a route with no follow-ups of its own, every route's
           follow-ups in the run, once those reach ``MIN_SAMPLES`` -- a
           route chosen uniformly, then one of its samples -- charged as
           adverse only: POP, AIOZ and TOKEN close at about 0 bps, and a
           favourable pooled draw credited MUBARAK 11.5 bps of POP's
           widening.  The bot sends no chain-priced cycle that would draw
           here unless ``execution.require_own_followup`` is off;
        3. one of the route's unconditional moves, charged as *adverse*.
           A taker fires only into an open gap, and open gaps on these
           pools close far more often than they widen (AKE and MUBARAK
           reversed 91 and 96 bps on average after the trade condition);
           a coin flip here booked those routes as winners.

        Zero when there is no history of any kind, which the bot counts as
        an undrifted trade.  The report counts which kind each trade got.
        """
        if self._rng is None:
            return 0.0
        if self.conditional_count:
            self.conditional_draws += 1
            moves = [
                self._to_latency(move, elapsed) for move, elapsed in self._conditional
            ]
            if len(moves) < MIN_SAMPLES:
                self.thin_draws += 1
                return -max(moves)
            return -self._rng.choice(moves)
        if self.pooled_ready:
            self.pooled_draws += 1
            by_owner: dict[str, list[tuple[float, float]]] = {}
            for entry in self.pooled:
                owner = entry[2] if len(entry) > 2 else ""
                by_owner.setdefault(owner, []).append((entry[0], entry[1]))
            route = self._rng.choice(sorted(by_owner))
            move, elapsed = self._rng.choice(by_owner[route])
            return -max(0.0, self._to_latency(move, elapsed))
        if not self.ready:
            return 0.0
        self.adverse_draws += 1
        magnitude = self._rng.choice(list(self._samples)) * math.sqrt(
            self.latency_seconds
        )
        return -abs(magnitude)
