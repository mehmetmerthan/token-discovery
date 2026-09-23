"""The engine must be able to lose a trade.

Forty-two of forty-two simulated trades won in the twelve-hour run, and
that was structural: the engine priced a cycle from a chain-confirmed
snapshot, decided on that price, and filled at the same price. Nothing
stood between the decision and the fill, so nothing could go wrong after
the decision, so the reported profit was an upper bound wearing the
costume of an estimate.

These tests pin the correction and, just as importantly, its limits. Drift
is bootstrapped from each route's own confirmed price series rather than
fitted, because a normal would put AKE's p90 at 2.4x its median where the
measured ratio is 3.3 -- understating precisely the tail that turns a
decided win into a loss. A route without that history drifts zero, which
is a gap to be counted rather than a safe default.
"""

from __future__ import annotations

import math

import pytest

from arbsim.config import Config
from arbsim.core.profit import RoundTrip
from arbsim.sim.bot import RouteBot
from arbsim.sim.drift import MIN_SAMPLES, ExecutionDrift, latency_for

from .factories import make_route


def _fed(latency=2.0, seed=1, moves=None, count=40) -> ExecutionDrift:
    """A drift model with a price series walked through it."""
    drift = ExecutionDrift(latency_seconds=latency, seed=seed)
    price = 100.0
    moves = moves or [0.001] * count  # 10 bps per step
    for index, move in enumerate(moves):
        drift.observe(float(index), price)
        price *= 1.0 + move
    drift.observe(float(len(moves)), price)
    return drift


class TestTheSeriesIsBuiltFromRealMoves:
    def test_it_is_not_ready_without_enough_history(self):
        drift = _fed(count=2)
        assert drift.ready is False
        assert drift.draw_bps() == 0.0
        assert drift.typical_bps() == 0.0

    def test_it_becomes_ready_at_the_threshold(self):
        assert _fed(count=MIN_SAMPLES + 1).ready is True

    def test_a_flat_pool_drifts_nothing(self):
        """PIN read 0/0/0 at every horizon: nobody trades it."""
        drift = _fed(moves=[0.0] * 40)
        assert drift.ready is True
        assert drift.typical_bps() == pytest.approx(0.0)
        assert drift.draw_bps() == pytest.approx(0.0)

    def test_a_zero_or_negative_price_is_ignored(self):
        drift = ExecutionDrift(latency_seconds=2.0, seed=1)
        drift.observe(0.0, 0.0)
        drift.observe(1.0, -5.0)
        assert drift.count == 0

    def test_samples_are_normalised_by_elapsed_time(self):
        """A 40s gap and a 10s gap must be comparable observations."""
        slow = ExecutionDrift(latency_seconds=1.0, seed=1)
        slow.observe(0.0, 100.0)
        slow.observe(4.0, 102.0)  # 200 bps over 4s -> 100 per root second
        fast = ExecutionDrift(latency_seconds=1.0, seed=1)
        fast.observe(0.0, 100.0)
        fast.observe(1.0, 101.0)  # 100 bps over 1s -> 100 per root second
        assert slow._samples[0] == pytest.approx(fast._samples[0], rel=1e-6)


class TestScaling:
    def test_a_longer_latency_drifts_further(self):
        short = _fed(latency=1.0)
        long = _fed(latency=16.0)
        assert long.typical_bps() > short.typical_bps()

    def test_it_scales_as_the_square_root_of_time(self):
        """Measured against AKE's curve, sqrt over-predicts past 1s.

        Over-predicting drift understates profit, which is the direction
        to be wrong in.
        """
        one = _fed(latency=1.0).typical_bps()
        sixteen = _fed(latency=16.0).typical_bps()
        assert sixteen == pytest.approx(one * math.sqrt(16.0), rel=1e-6)

    def test_chain_latencies_reflect_block_times(self):
        """Ethereum's 12s blocks against BSC's sub-second ones."""
        assert latency_for("ethereum") > latency_for("bsc")
        assert latency_for("ethereum") > latency_for("base")
        assert latency_for("a chain we have never heard of") > 0


class TestTheDrawIsSymmetricAndReproducible:
    def test_the_same_seed_gives_the_same_sequence(self):
        a = [_fed(seed=7).draw_bps() for _ in range(1)]
        b = [_fed(seed=7).draw_bps() for _ in range(1)]
        assert a == b

    def test_different_seeds_diverge(self):
        # Varied moves, so the bootstrap has something to choose between:
        # with a uniform series every seed draws the same magnitude and the
        # test would pass or fail on the sign alone.
        varied = [0.0001 * (i % 17 + 1) for i in range(40)]
        draws_a = [_fed(seed=1, moves=varied).draw_bps() for _ in range(8)]
        draws_b = [_fed(seed=999, moves=varied).draw_bps() for _ in range(8)]
        assert draws_a != draws_b

    def test_without_follow_ups_every_draw_is_adverse(self):
        """No coin flip: an unconditional move is charged against the trade.

        A taker fires into an open gap and open gaps close; on the final
        12-hour recording the coin flip drew favourable moves for AKE and
        MUBARAK, which reverse by 90 bps, and booked them as winners.
        """
        drift = _fed(seed=3)
        draws = [drift.draw_bps() for _ in range(200)]
        assert all(d < 0 for d in draws)
        assert drift.adverse_draws == 200
        assert drift.symmetric_draws == 0

    def test_the_magnitude_comes_from_observed_moves(self):
        """Bootstrapped, so the real tail survives rather than a fitted one."""
        drift = _fed(moves=[0.001] * 30, latency=1.0)
        observed = {round(s, 6) for s in drift._samples}
        for _ in range(50):
            assert round(abs(drift.draw_bps()), 6) in observed


class TestTheBotAppliesIt:
    def _bot(self, model_drift=True) -> RouteBot:
        config = Config()
        config.execution.model_drift = model_drift
        return RouteBot(make_route(), config)

    def _trip(self) -> RoundTrip:
        trip = RoundTrip(label="t", notional_usd=1000.0)
        trip.usd_out = 1000.0
        trip.usd_in = 1002.0  # a thin 20 bps win
        return trip

    def test_a_route_without_history_is_counted_not_silently_passed(self):
        bot = self._bot()
        trip = self._trip()
        bot._apply_execution_drift(trip)
        assert bot.stats.undrifted_trades == 1
        assert trip.profit_usd == pytest.approx(2.0)

    def test_drift_can_turn_a_thin_win_into_a_loss(self):
        """The whole point: gas is paid either way, so an adverse move
        does not merely shrink the win."""
        bot = self._bot()
        bot.drift = _fed(moves=[0.01] * 30, latency=4.0, seed=2)  # 100 bps steps
        losses = 0
        for _ in range(40):
            trip = self._trip()
            bot._apply_execution_drift(trip)
            if trip.profit_usd < 0:
                losses += 1
        assert losses > 0

    def test_it_records_the_displacement_as_a_leg(self):
        bot = self._bot()
        bot.drift = _fed(seed=5)
        trip = self._trip()
        bot._apply_execution_drift(trip)
        assert any(leg.get("leg") == "execution drift" for leg in trip.legs)

    def test_turning_it_off_restores_the_old_behaviour(self):
        bot = self._bot(model_drift=False)
        bot.drift = _fed(seed=5)
        trip = self._trip()
        bot._apply_execution_drift(trip)
        assert trip.profit_usd == pytest.approx(2.0)
        assert bot.stats.drifted_trades == 0

    def test_gains_and_costs_are_tracked_apart(self):
        """Favourable moves come only from follow-ups where the gap widened."""
        bot = self._bot()
        drift = ExecutionDrift(latency_seconds=6.0, seed=11)
        price = 1.0
        for index in range(MIN_SAMPLES * 2 + 1):
            drift.observe(6.0 * index, price, gap_open=True, closing_direction=1)
            price *= 1.0005 if index % 2 else 0.9995  # closes, then widens
        bot.drift = drift
        for _ in range(60):
            bot._apply_execution_drift(self._trip())
        assert bot.stats.drifted_trades == 60
        assert bot.stats.drift_cost_usd > 0
        assert bot.stats.drift_gain_usd > 0

    def test_the_seed_is_stable_across_processes(self):
        """hash() on a string is randomised per run; crc32 is not.

        A "seeded" model built on hash() would reproduce nothing, which
        is worse than being openly unseeded.
        """
        first = RouteBot(make_route(), Config()).drift.seed
        second = RouteBot(make_route(), Config()).drift.seed
        assert first == second
        import zlib

        expected = Config().execution.drift_seed ^ zlib.crc32(
            make_route().route_id.encode()
        )
        assert first == expected
