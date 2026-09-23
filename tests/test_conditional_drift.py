"""Drift in flight is drawn from what the gap did next, not from a coin.

A taker fires only when a gap is open, and a gap that is open is more
likely to close than to widen while the transaction lands. The engine now
reads the pool again on the cycle after a route's gap was open, whether or
not the screen flags it, and the drift model draws from those signed
follow-ups once it has enough of them.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from arbsim.config import Config
from arbsim.sim.bot import RouteBot
from arbsim.sim.drift import MIN_SAMPLES, ExecutionDrift
from arbsim.sim.engine import SimulationEngine

from .factories import make_book, make_pool, make_route
from .test_chain_confirmation import StubDex, StubRpc, chain_price


class TestTheDriftModel:
    def test_open_gap_followups_build_the_conditional_sample(self):
        drift = ExecutionDrift(latency_seconds=4.0, seed=1)
        price = 1.0
        for index in range(MIN_SAMPLES + 2):
            drift.observe(6.0 * index, price, gap_open=True, closing_direction=1)
            price *= 1.001  # the pool climbs toward the CEX bid: closing
        assert drift.conditional_count == MIN_SAMPLES + 1
        assert drift.conditional_ready
        draws = [drift.draw_bps() for _ in range(20)]
        assert all(draw < 0 for draw in draws)
        assert drift.conditional_draws == 20
        assert drift.symmetric_draws == 0
        assert drift.typical_closing_bps() > 0

    def test_a_widening_gap_is_a_favourable_draw(self):
        drift = ExecutionDrift(latency_seconds=4.0, seed=1)
        price = 1.0
        for index in range(MIN_SAMPLES + 2):
            drift.observe(6.0 * index, price, gap_open=True, closing_direction=1)
            price *= 0.999  # the pool falls away from the CEX bid: widening
        assert all(drift.draw_bps() > 0 for _ in range(10))

    def test_the_direction_sign_is_honoured(self):
        """CEX ask below the pool: closing means the pool falls."""
        drift = ExecutionDrift(latency_seconds=4.0, seed=1)
        price = 1.0
        for index in range(MIN_SAMPLES + 2):
            drift.observe(6.0 * index, price, gap_open=True, closing_direction=-1)
            price *= 0.999
        assert all(drift.draw_bps() < 0 for _ in range(10))

    def test_without_gap_flags_the_draw_is_adverse_only(self):
        """The coin flip is gone: with no follow-ups anywhere, a move is
        charged against the trade, never credited to it."""
        drift = ExecutionDrift(latency_seconds=4.0, seed=3)
        price = 1.0
        for index in range(40):
            drift.observe(6.0 * index, price)
            price *= 1.001 if index % 2 else 0.999
        assert drift.conditional_count == 0
        draws = [drift.draw_bps() for _ in range(40)]
        assert all(draw < 0 for draw in draws)
        assert drift.adverse_draws == 40
        assert drift.symmetric_draws == 0

    def test_a_follow_up_only_closes_the_sample_once(self):
        drift = ExecutionDrift(latency_seconds=4.0, seed=1)
        drift.observe(0.0, 1.0, gap_open=True, closing_direction=1)
        drift.observe(6.0, 1.001)  # closes the sample; gap no longer open
        drift.observe(12.0, 1.002)  # nothing to close
        assert drift.conditional_count == 1

    def test_a_late_follow_up_is_dropped(self):
        drift = ExecutionDrift(latency_seconds=4.0, seed=1)
        drift.observe(0.0, 1.0, gap_open=True, closing_direction=1)
        drift.observe(100.0, 1.01)
        assert drift.conditional_count == 0

    def test_a_shorter_latency_never_scales_the_move_down(self):
        """AKE's reversal completes within 2 s: +8 bps over 4 s is charged whole at 1 s."""
        drift = ExecutionDrift(latency_seconds=1.0, seed=1)
        for index in range(MIN_SAMPLES + 1):
            drift.observe(4.0 * index, 1.0008**index, gap_open=True, closing_direction=1)
        assert drift.draw_bps() == pytest.approx(-8.0, rel=1e-3)
        assert drift.typical_closing_bps() == pytest.approx(8.0, rel=1e-3)

    def test_a_longer_latency_scales_the_move_up_by_root_time(self):
        """+8 bps over 4 s at a 16 s latency is doubled."""
        drift = ExecutionDrift(latency_seconds=16.0, seed=1)
        for index in range(MIN_SAMPLES + 1):
            drift.observe(4.0 * index, 1.0008**index, gap_open=True, closing_direction=1)
        assert drift.draw_bps() == pytest.approx(-16.0, rel=1e-3)


class TestTheBotFeedsIt:
    def test_the_screen_does_not_open_the_gap(self):
        """The screen sees the feed, ~30 s behind; only the chain-confirmed
        evaluation decides whether the trade condition holds."""
        bot = RouteBot(make_route(), Config())
        pool = make_pool(price_native=2.0).to_pool()
        bot.screen(pool, 2.05, 2.06, 1.0, time.time())  # CEX above the pool
        assert not bot.gap_open
        bot.screen(pool, 1.94, 1.95, 1.0, time.time())  # CEX below the pool
        assert not bot.gap_open

    def test_a_chain_confirmed_marketable_candidate_opens_it(self):
        big = dict(price_usd=2.0, reserve_base=5_000_000.0)
        bot = RouteBot(make_route(pool=make_pool(price_native=2.0, **big)), Config())
        now = time.time()
        above = make_book(mid=2.06, size_per_level=50_000.0)  # CEX bid above
        bot.evaluate(make_pool(price_native=2.0, **big).to_pool(), above, None, 1.0, now,
                     price_source="chain")
        assert bot.gap_open and bot.gap_direction == 1
        below = make_book(mid=1.94, size_per_level=50_000.0)  # CEX ask below
        bot2 = RouteBot(make_route(pool=make_pool(price_native=2.0, **big)), Config())
        bot2.evaluate(make_pool(price_native=2.0, **big).to_pool(), below, None, 1.0, now,
                      price_source="chain")
        assert bot2.gap_open and bot2.gap_direction == -1

    def test_a_feed_priced_evaluation_does_not_open_it(self):
        big = dict(price_usd=2.0, reserve_base=5_000_000.0)
        bot = RouteBot(make_route(pool=make_pool(price_native=2.0, **big)), Config())
        bot.evaluate(make_pool(price_native=2.0, **big).to_pool(),
                     make_book(mid=2.06, size_per_level=50_000.0), None, 1.0, time.time())
        assert not bot.gap_open

    def test_a_gap_below_the_trade_condition_is_not_open(self):
        """15 bps clears the screen's 10 bps but not a taker's cost.

        Conditioned on the screen, the follow-up sample was noise around
        zero and every route reported a typical closing move of 0.00.
        """
        bot = RouteBot(make_route(), Config())
        pool = make_pool(price_native=2.0).to_pool()
        signal = bot.screen(pool, 2.003, 2.004, 1.0, time.time())
        assert signal.needs_execution  # the screen still looks
        assert not bot.gap_open  # but the drift model does not count it

    def test_observe_chain_closes_the_open_sample(self):
        big = dict(price_usd=2.0, reserve_base=5_000_000.0)
        bot = RouteBot(make_route(pool=make_pool(price_native=2.0, **big)), Config())
        now = time.time()
        bot.evaluate(make_pool(price_native=2.0, **big).to_pool(),
                     make_book(mid=2.06, size_per_level=50_000.0), None, 1.0, now,
                     price_source="chain")
        assert bot.gap_open
        bot.observe_chain(now + 6.0, make_pool(price_native=2.01, **big).to_pool())
        assert bot.drift.conditional_count == 1
        assert bot.stats.followup_observations == 1
        assert not bot.gap_open  # a follow-up read opens nothing
        bot.observe_chain(now + 12.0, make_pool(price_native=2.02, **big).to_pool())
        assert bot.drift.conditional_count == 1


class MutableKuCoin:
    """Tickers the test can change between cycles."""

    def __init__(self, tickers: dict, books: dict) -> None:
        self.tickers = tickers
        self._books = books

    async def fetch_tickers(self) -> dict:
        return dict(self.tickers)

    async def fetch_orderbooks(self, symbols, depth=100) -> dict:
        return {s: self._books[s] for s in symbols if s in self._books}


class TestTheEngineFollowsUp:
    def test_a_route_flagged_last_cycle_is_read_again(self):
        config = Config()
        config.runtime.duration_seconds = 0.35
        config.runtime.poll_interval_seconds = 0.1
        pool = make_pool(
            price_native=2.0, price_usd=2.0, reserve_base=5_000_000.0,
            chain_id="base", base_address="0xbase", quote_address="0xquote",
        )
        pool.pair_address = "0xPOOL"
        route = make_route(pool=pool)
        # Cycle 0: the CEX sits 3% above the pool. Later cycles: no gap.
        kucoin = MutableKuCoin(
            {"TKN-USDT": {"buy": "2.059", "sell": "2.061"}},
            {"TKN-USDT": make_book(mid=2.06, size_per_level=50_000.0)},
        )
        rpc = StubRpc({"base:0xpool": chain_price("0xPOOL", 2.0)})
        engine = SimulationEngine(
            routes=[route], kucoin=kucoin, dexscreener=StubDex(), config=config, rpc=rpc
        )
        reads_when_unflagged = []

        def on_tick(report, _):
            kucoin.tickers = {"TKN-USDT": {"buy": "1.999", "sell": "2.001"}}
            reads_when_unflagged.append((report.index, report.routes_evaluated, rpc.calls))

        asyncio.run(engine.run(on_tick=on_tick))
        # After cycle 0 nothing is flagged, yet the pool was read once more.
        assert engine.followup_confirmations >= 1
        assert engine.bots[route.route_id].stats.followup_observations >= 1
        assert engine.bots[route.route_id].drift.conditional_count >= 1
        later = [evaluated for index, evaluated, _ in reads_when_unflagged if index >= 1]
        assert later and all(evaluated == 0 for evaluated in later)
