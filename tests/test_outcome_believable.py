"""A trade cannot capture a gap wider than any that existed.

Two trades in a two-hour run violated that. BR realised 503.6 bps and paid
115.5, implying a 619 bps gap on a route whose observations topped out at
250 -- one trade, 52% of the run's profit. ANYONE implied 394 where 366 was
the widest ever seen. Both passed the global 1,000 bps ceiling because
neither realised spread was large in absolute terms.

The mechanism: screening measures the gap on the feed price while execution
prices on the chain-confirmed one, so a sharp divergence manufactures a gap
at execution that screening never recorded.

The bound is arithmetic, not a heuristic. A trade captures a gross gap and
pays costs out of it, so ``realised + costs`` is the gap it implies, and the
route's own samples are the record of what gaps existed -- one per cycle,
taken during screening, before any trade in that cycle.
"""

from __future__ import annotations

import pytest

from arbsim.config import Config
from arbsim.core.costs import CostLedger
from arbsim.sim.bot import RouteBot

from .factories import make_route


class _Trip:
    """The parts of a settled cycle the guard reads."""

    def __init__(self, realised_bps: float, cost_usd: float, notional: float):
        self.realised_spread_bps = realised_bps
        self.notional_usd = notional
        self.ledger = CostLedger()
        self.ledger.gas_usd = cost_usd


def _bot(observed_max: float, samples: int = 200, **strategy) -> RouteBot:
    config = Config()
    for key, value in strategy.items():
        setattr(config.strategy, key, value)
    bot = RouteBot(make_route(), config)
    if samples:
        bot.spread_samples.extend([observed_max * 0.2] * (samples - 1))
        bot.spread_samples.add(observed_max)
    return bot


class TestTheObservedRunFailures:
    """The three trades that prompted this, with their real numbers."""

    def test_br_is_refused(self):
        """503.6 bps realised, 115.5 paid, 619 implied against 250 observed."""
        bot = _bot(observed_max=250.0)
        trip = _Trip(realised_bps=503.6, cost_usd=2.8883, notional=250.0)
        assert not bot._outcome_is_believable(trip)

    def test_anyone_is_refused(self):
        """90.2 realised looks modest; 303.5 of cost makes it impossible."""
        bot = _bot(observed_max=365.9)
        trip = _Trip(realised_bps=90.2, cost_usd=5.0585, notional=166.67)
        assert not bot._outcome_is_believable(trip)

    def test_ake_is_allowed(self):
        """157 implied against 409 observed: ordinary, and must stay so."""
        bot = _bot(observed_max=408.8)
        trip = _Trip(realised_bps=129.5, cost_usd=0.46, notional=166.67)
        assert bot._outcome_is_believable(trip)


class TestTheBound:
    def test_an_outcome_inside_the_observed_range_passes(self):
        bot = _bot(observed_max=100.0)
        assert bot._outcome_is_believable(_Trip(50.0, 0.0, 100.0))

    def test_an_outcome_exactly_at_the_bound_passes(self):
        """The widest observed gap is reachable, not forbidden."""
        bot = _bot(observed_max=100.0)
        assert bot._outcome_is_believable(_Trip(100.0, 0.0, 100.0))

    def test_costs_count_toward_the_implied_gap(self):
        """The half that ANYONE hid in: a modest win on enormous costs."""
        bot = _bot(observed_max=100.0)
        # 60 bps realised on 100 notional, plus $0.50 of cost = 50 bps.
        assert not bot._outcome_is_believable(_Trip(60.0, 0.50, 100.0))

    def test_the_absolute_ceiling_still_applies(self):
        """A route that has observed a 5,000 bps gap has observed bad data."""
        bot = _bot(observed_max=5_000.0)
        assert not bot._outcome_is_believable(_Trip(2_000.0, 0.0, 100.0))

    def test_a_route_without_history_falls_back_to_the_ceiling(self):
        """Nothing to contradict; refusing everything would be worse."""
        bot = _bot(observed_max=0.0, samples=0)
        assert bot._outcome_is_believable(_Trip(500.0, 0.0, 100.0))
        assert not bot._outcome_is_believable(_Trip(5_000.0, 0.0, 100.0))

    def test_too_few_samples_is_treated_as_no_history(self):
        bot = _bot(observed_max=10.0, samples=5)
        assert bot._outcome_is_believable(_Trip(500.0, 0.0, 100.0))

    def test_a_zero_notional_cannot_divide(self):
        bot = _bot(observed_max=100.0)
        assert bot._outcome_is_believable(_Trip(50.0, 1.0, 0.0))


class TestTheMultipleIsHonoured:
    def test_loosening_it_admits_a_wider_outcome(self):
        strict = _bot(observed_max=250.0, max_outcome_multiple=1.0)
        loose = _bot(observed_max=250.0, max_outcome_multiple=3.0)
        trip = _Trip(realised_bps=503.6, cost_usd=2.8883, notional=250.0)
        assert not strict._outcome_is_believable(trip)
        assert loose._outcome_is_believable(trip)

    def test_the_shipped_default_is_one(self):
        """A gap the feed can see is on record before it can be traded."""
        assert Config().strategy.max_outcome_multiple == pytest.approx(1.0)
        assert Config.load("config.yaml").strategy.max_outcome_multiple == pytest.approx(
            1.0
        )
