"""Favourable drift may not book a gap wider than any the route has shown.

The believability check runs on the decided trade, and drift was applied
after it. ZAMA's four drifted trades in the 16.8-hour run all drew
favourably -- $4.21 of gain, $0.00 of cost -- and one booked an implied gap
of 273.6 bps against an observed maximum of 254. The venue could not have
paid more than the widest gap seen, so the gain is capped there. An adverse
move is never capped: that would be the flattering half of a symmetric
model.
"""

from __future__ import annotations

import pytest

from arbsim.config import Config
from arbsim.core.profit import RoundTrip
from arbsim.sim.bot import RouteBot, TradeRecord

from .factories import make_route


def _bot(observed_max: float, samples: int = 200, draw_bps: float = 0.0) -> RouteBot:
    bot = RouteBot(make_route(), Config())
    if samples:
        bot.spread_samples.extend([observed_max * 0.2] * (samples - 1))
        bot.spread_samples.add(observed_max)
    # Enough chain history to be "ready", and a draw we control.
    for index in range(10):
        bot.drift.observe(float(index), 1.0 + index * 1e-4)
    bot.drift.draw_bps = lambda: draw_bps
    return bot


def _trip(realised_bps: float, cost_usd: float, notional: float = 250.0) -> RoundTrip:
    trip = RoundTrip(label="t", notional_usd=notional)
    trip.usd_out = notional
    trip.usd_in = notional + notional * realised_bps / 10_000.0
    trip.ledger.gas_usd = cost_usd
    return trip


class TestTheCap:
    def test_a_favourable_draw_is_cut_at_the_widest_gap(self):
        """90 realised + 5 cost = 95 implied; a +30 draw may add only 5."""
        bot = _bot(observed_max=100.0, draw_bps=30.0)
        trip = _trip(realised_bps=90.0, cost_usd=250.0 * 5 / 10_000.0)
        bot._apply_execution_drift(trip)
        assert trip.realised_spread_bps == pytest.approx(95.0)
        assert bot.stats.drift_gain_capped == 1
        assert bot.stats.drift_gain_capped_usd == pytest.approx(250.0 * 25 / 10_000.0)
        assert bot.stats.drift_gain_usd == pytest.approx(250.0 * 5 / 10_000.0)
        leg = trip.legs[-1]
        assert leg["leg"] == "execution drift"
        assert leg["capped_usd"] == pytest.approx(250.0 * 25 / 10_000.0)
        assert leg["bps"] == pytest.approx(5.0, abs=0.01)

    def test_a_draw_inside_the_gap_is_untouched(self):
        bot = _bot(observed_max=100.0, draw_bps=3.0)
        trip = _trip(realised_bps=90.0, cost_usd=250.0 * 5 / 10_000.0)
        bot._apply_execution_drift(trip)
        assert trip.realised_spread_bps == pytest.approx(93.0)
        assert bot.stats.drift_gain_capped == 0

    def test_an_adverse_draw_is_never_capped(self):
        bot = _bot(observed_max=100.0, draw_bps=-30.0)
        trip = _trip(realised_bps=90.0, cost_usd=0.0)
        bot._apply_execution_drift(trip)
        assert trip.realised_spread_bps == pytest.approx(60.0)
        assert bot.stats.drift_cost_usd == pytest.approx(250.0 * 30 / 10_000.0)
        assert bot.stats.drift_gain_capped == 0

    def test_without_history_the_absolute_ceiling_applies(self):
        bot = _bot(observed_max=0.0, samples=0, draw_bps=30.0)
        trip = _trip(realised_bps=90.0, cost_usd=0.0)
        bot._apply_execution_drift(trip)
        assert trip.realised_spread_bps == pytest.approx(120.0)
        assert bot.stats.drift_gain_capped == 0

    def test_the_absolute_ceiling_still_binds_without_history(self):
        bot = _bot(observed_max=0.0, samples=0, draw_bps=300.0)
        trip = _trip(realised_bps=900.0, cost_usd=0.0)
        bot._apply_execution_drift(trip)
        assert trip.realised_spread_bps == pytest.approx(1_000.0)
        assert bot.stats.drift_gain_capped == 1

    def test_the_zama_trade(self):
        """Implied 254 before the draw, cannot leave at 273.6."""
        bot = _bot(observed_max=254.0, draw_bps=19.6)
        trip = _trip(realised_bps=129.1, cost_usd=250.0 * 124.9 / 10_000.0)
        bot._apply_execution_drift(trip)
        implied = trip.realised_spread_bps + trip.ledger.total_usd / 250.0 * 10_000.0
        assert implied == pytest.approx(254.0, abs=0.05)


class TestTheLegsReachTheFile:
    def test_as_dict_carries_the_legs(self):
        record = TradeRecord(
            route_id="r", token="T", strategy="two_point", style="taker",
            side="buy_cex_sell_dex", timestamp=0.0, notional_usd=1.0,
            profit_usd=0.0, realised_spread_bps=0.0, spread_bps=0.0,
            dex_drift_bps=0.0, cex_drift_bps=0.0, aborted_reason="", costs={},
            legs=[{"leg": "execution drift", "bps": -3.0}],
        )
        assert record.as_dict()["legs"] == [{"leg": "execution drift", "bps": -3.0}]
