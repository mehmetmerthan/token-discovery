"""The engine audit of 2026-09-24: drift, own impact, the floor, believability
and book memory shared across routes.

Each class ports one of the auditor's reproduction tests, which asserted
the faulty behaviour, with its assertion inverted:

* the drift sample was opened by the screen's feed-priced gap, so a gap
  only the chain showed taught the model nothing and a gap only the stale
  feed showed taught it zero; a route short of samples drew a coin flip;
* our own swap was forgotten on any evaluation that did not trade,
  including the repeat-guard cycle where it was certainly still in the pool;
* a sent cycle that drifted into (0, floor) was erased with its fills and
  swap, and the next cycle ate the same order;
* a buy-on-exchange trade at its route's widest gap was refused because the
  screen and the check measured the gap on different prices;
* two routes on one market each ate the same resting order.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections import deque

import pytest

from arbsim.config import Config
from arbsim.core.amm import Side, spot_price
from arbsim.core.models import Direction
from arbsim.core.orderbook import Level, OrderBook
from arbsim.core.profit import RoundTrip
from arbsim.sim.bookmemory import BookMemory
from arbsim.sim.bot import OUTCOME_TOLERANCE_BPS, RouteBot, _screen_gap_in_trade_basis
from arbsim.sim.drift import MIN_SAMPLES, ExecutionDrift
from arbsim.sim.engine import SimulationEngine

from .factories import make_book, make_pool, make_route
from .test_chain_confirmation import StubDex, StubRpc, chain_price
from .test_conditional_drift import MutableKuCoin

DEEP = 50_000_000.0


def _book(bid=2.059, bid_size=125.0, ask=2.07, sequence=0) -> OrderBook:
    return OrderBook(
        symbol="TKN-USDT",
        bids=(Level(bid, bid_size), Level(1.90, 100_000.0)),
        asks=(Level(ask, 1_000.0), Level(2.10, 1_000.0)),
        timestamp_ms=1,
        sequence=sequence,
    )


def _pool(price, reserve=DEEP):
    return make_pool(price_native=price, price_usd=price, reserve_base=reserve).to_pool()


def _config(**execution) -> Config:
    config = Config()
    config.capital.total_usd = 10_000.0
    config.capital.max_participation_rate = 0.0
    config.rotation.enabled = False
    for key, value in execution.items():
        setattr(config.execution, key, value)
    return config


def _bot(config: Config, reserve=DEEP, pair="0xpair", **kwargs) -> RouteBot:
    pool = make_pool(price_native=2.0, price_usd=2.0, reserve_base=reserve)
    pool.pair_address = pair
    return RouteBot(make_route(pool=pool), config, **kwargs)


# -- 1. the drift sample is opened by the trade's own condition ------------


class TestDriftIsConditionedOnTheChain:
    def test_a_stale_feed_gap_opens_no_sample(self):
        """Audit F1: the feed shows 295 bps, the chain none. Nothing is
        learned from it, where the old model stored a 0.0 bps close."""
        bot = _bot(_config(model_drift=True))
        now = time.time()
        bot.screen(_pool(2.00), top_bid=2.059, top_ask=2.07, bridge_price_usd=1.0, now=now)
        bot.route.pool.price_usd = 2.059
        out = bot.evaluate(_pool(2.059), _book(), None, 1.0, now, price_source="chain")
        assert out == []
        assert bot.gap_open is False
        bot.observe_chain(now + 6.0, _pool(2.059))
        assert list(bot.drift._conditional) == []

    def test_a_chain_only_gap_that_is_traded_opens_a_sample(self):
        """Audit F2: the gap only the chain shows, marketable and then
        closed, is exactly the event the drift draw is for. The route has
        no follow-up of its own yet, so the cycle is held back (second
        engine review) -- but the sample opens all the same."""
        bot = _bot(_config(model_drift=True))
        now = time.time()
        bot.route.pool.price_usd = 2.047
        signal = bot.screen(_pool(2.047), top_bid=2.059, top_ask=2.07, bridge_price_usd=1.0, now=now)
        assert signal.needs_execution
        bot.route.pool.price_usd = 2.0
        traded = bot.evaluate(_pool(2.00), _book(), None, 1.0, now, price_source="chain")
        assert traded == []
        assert bot.stats.declined_no_own_followup == 1
        assert bot.gap_open and bot.gap_direction == 1
        bot.observe_chain(now + 6.0, _pool(2.059))
        samples = list(bot.drift._conditional)
        assert len(samples) == 1
        closing, elapsed = samples[0]
        assert closing == pytest.approx((2.059 / 2.0 - 1.0) * 10_000.0, rel=1e-6)
        assert elapsed == pytest.approx(6.0)

    def test_the_engine_follows_up_what_evaluation_found_not_the_screen(self):
        """The screen flags a gap the chain has already closed: no follow-up.

        Scheduled from the screen, the old engine read the pool again next
        cycle and recorded a zero-bps close for a gap that never existed.
        """
        config = Config()
        config.runtime.duration_seconds = 0.35
        config.runtime.poll_interval_seconds = 0.1
        pool = make_pool(
            price_native=2.0, price_usd=2.0, reserve_base=5_000_000.0,
            chain_id="base", base_address="0xbase", quote_address="0xquote",
        )
        pool.pair_address = "0xPOOL"
        route = make_route(pool=pool)
        kucoin = MutableKuCoin(
            {"TKN-USDT": {"buy": "2.059", "sell": "2.061"}},
            {"TKN-USDT": make_book(mid=2.06, size_per_level=50_000.0)},
        )
        # The chain already sits at the exchange price.
        rpc = StubRpc({"base:0xpool": chain_price("0xPOOL", 2.06)})
        engine = SimulationEngine(
            routes=[route], kucoin=kucoin, dexscreener=StubDex(), config=config, rpc=rpc
        )

        def on_tick(report, _):
            kucoin.tickers = {"TKN-USDT": {"buy": "1.999", "sell": "2.001"}}

        asyncio.run(engine.run(on_tick=on_tick))
        assert engine.followup_confirmations == 0
        assert engine.bots[route.route_id].drift.conditional_count == 0


class TestNoCoinFlip:
    def test_a_route_short_of_samples_borrows_the_runs_pooled_ones(self):
        shared: deque = deque(maxlen=4096)
        other = ExecutionDrift(latency_seconds=2.0, seed=1, pooled=shared)
        for index in range(MIN_SAMPLES + 1):
            # Each open gap closes by 90 bps within 2 s: AKE's reversal.
            other.observe(6.0 * index, 1.0, gap_open=True, closing_direction=1)
            other.observe(6.0 * index + 2.0, 1.009)
        assert len(shared) >= MIN_SAMPLES
        fresh = ExecutionDrift(latency_seconds=2.0, seed=2, pooled=shared)
        for index in range(MIN_SAMPLES + 1):
            fresh.observe(float(index), 1.0 + index * 1e-4)  # ready, no follow-ups
        draws = [fresh.draw_bps() for _ in range(20)]
        assert all(draw == pytest.approx(-90.0, rel=1e-6) for draw in draws)
        assert fresh.pooled_draws == 20 and fresh.adverse_draws == 0

    def test_the_route_that_owns_the_reversals_is_charged_them(self):
        """Review of 2026-09-24: AKE collects 3-7 follow-ups in twelve hours,
        never the eight the old rule waited for, so it drew from a pool of
        mostly non-reversing routes and was booked a winner in half the
        seeds. With four of its own at 100 bps it now pays 100 bps on every
        draw, whatever POP's forty zeros say."""
        shared: deque = deque(maxlen=4096)
        for _ in range(40):
            shared.append((0.0, 2.0, "POP"))
        ake = ExecutionDrift(latency_seconds=2.0, seed=4, pooled=shared, owner="AKE")
        for index in range(4):
            ake.observe(6.0 * index, 1.0, gap_open=True, closing_direction=1)
            ake.observe(6.0 * index + 2.0, 1.01)
        assert ake.conditional_count == 4 < MIN_SAMPLES
        draws = [ake.draw_bps() for _ in range(400)]
        assert all(draw == pytest.approx(-100.0, rel=1e-6) for draw in draws)
        assert ake.conditional_draws == 400 and ake.pooled_draws == 0
        assert ake.typical_closing_bps() == pytest.approx(100.0, rel=1e-6)

    def test_a_single_own_follow_up_outranks_the_pool(self):
        shared: deque = deque(maxlen=4096)
        for _ in range(40):
            shared.append((0.0, 2.0, "POP"))
        mubarak = ExecutionDrift(latency_seconds=2.0, seed=7, pooled=shared, owner="MUBARAK")
        mubarak.observe(0.0, 1.0, gap_open=True, closing_direction=1)
        mubarak.observe(2.0, 1.0075)
        assert all(mubarak.draw_bps() == pytest.approx(-75.0, rel=1e-6) for _ in range(50))
        assert mubarak.pooled_draws == 0

    def test_one_busy_route_cannot_drown_the_pool(self):
        """POP's standing gap gave 36 of 45 pooled samples at ~0 bps on the
        final recording. A route with none of its own picks a route first,
        then its sample, so AKE's four reversals weigh as much as POP's
        forty zeros."""
        shared: deque = deque(maxlen=4096)
        for _ in range(40):
            shared.append((0.0, 2.0, "POP"))
        for _ in range(4):
            shared.append((100.0, 2.0, "AKE"))
        fresh = ExecutionDrift(latency_seconds=2.0, seed=4, pooled=shared, owner="TOKEN")
        for index in range(MIN_SAMPLES + 1):
            fresh.observe(float(index), 1.0)
        assert fresh.conditional_count == 0
        draws = [fresh.draw_bps() for _ in range(400)]
        reversals = sum(1 for draw in draws if draw == pytest.approx(-100.0))
        assert 0.4 < reversals / len(draws) < 0.6

    def test_with_no_follow_ups_anywhere_the_move_is_only_ever_adverse(self):
        drift = ExecutionDrift(latency_seconds=2.0, seed=5)
        price = 1.0
        for index in range(60):
            drift.observe(float(index), price)
            price *= 1.002 if index % 3 else 0.997
        draws = [drift.draw_bps() for _ in range(200)]
        assert all(draw < 0 for draw in draws)
        assert drift.symmetric_draws == 0
        assert drift.adverse_draws == 200

    def test_a_bot_with_pooled_samples_drifts_where_it_used_to_pass(self):
        """A route with no chain history of its own is no longer undrifted
        when the run has follow-ups from other routes."""
        shared: deque = deque(maxlen=4096)
        for _ in range(MIN_SAMPLES):
            shared.append((40.0, 6.0))
        bot = _bot(_config(model_drift=True), drift_pool=shared)
        trip = RoundTrip(label="t", notional_usd=1_000.0)
        trip.usd_out = 1_000.0
        trip.usd_in = 1_002.0
        bot._apply_execution_drift(trip)
        assert bot.stats.undrifted_trades == 0
        assert trip.profit_usd == pytest.approx(2.0 - 4.0)


class TestLatencyScaling:
    def test_a_favourable_move_is_scaled_down_to_a_shorter_latency(self):
        """A gap that widened 8 bps over 4 s had widened ~4 bps after 1 s."""
        drift = ExecutionDrift(latency_seconds=1.0, seed=1)
        for index in range(MIN_SAMPLES + 1):
            drift.observe(4.0 * index, 0.9992**index, gap_open=True, closing_direction=1)
        draw = drift.draw_bps()
        assert draw > 0
        assert draw == pytest.approx(8.0 * math.sqrt(1.0 / 4.0), rel=1e-2)

    def test_an_adverse_move_is_still_charged_whole(self):
        drift = ExecutionDrift(latency_seconds=1.0, seed=1)
        for index in range(MIN_SAMPLES + 1):
            drift.observe(4.0 * index, 1.0008**index, gap_open=True, closing_direction=1)
        assert drift.draw_bps() == pytest.approx(-8.0, rel=1e-3)

    def test_the_favourable_cap_still_applies(self):
        bot = _bot(_config(model_drift=True))
        bot.spread_samples.extend([20.0] * 199)
        bot.spread_samples.add(100.0)
        for index in range(10):
            bot.drift.observe(float(index), 1.0 + index * 1e-4)
        bot.drift.draw_bps = lambda: 30.0
        trip = RoundTrip(label="t", notional_usd=250.0)
        trip.usd_out = 250.0
        trip.usd_in = 250.0 * (1 + 90 / 10_000.0)
        trip.ledger.gas_usd = 250.0 * 5 / 10_000.0
        bot._apply_execution_drift(trip)
        assert trip.realised_spread_bps == pytest.approx(95.0)
        assert bot.stats.drift_gain_capped == 1


# -- 2. own impact survives cycles that do not trade -----------------------


RESERVE = 50_000.0  # $100k a side: a $257 swap moves the pool ~51 bps


def _impact_bot(half_life: float = 300.0) -> RouteBot:
    config = _config(model_book_memory=False, model_own_impact=True, model_drift=False)
    config.own_impact.half_life_seconds = half_life
    return _bot(config, reserve=RESERVE)


class TestOwnImpactIsKept:
    def test_the_repeat_guard_does_not_erase_our_swap(self):
        """Audit E: the pool has not moved since our trade, which is when
        our swap is most certainly still in it."""
        bot = _impact_bot()
        now = time.time()
        one = bot.evaluate(_pool(2.0, RESERVE), _book(), None, 1.0, now)
        assert len(one) == 1 and bot._pending_swaps
        again = bot.evaluate(_pool(2.0, RESERVE), _book(), None, 1.0, now + 6.0)
        assert again == []
        assert bot.stats.rejected_stale_repeat >= 1
        assert len(bot._pending_swaps) == 1

    def _run(self, with_quiet_cycle: bool):
        bot = _impact_bot()
        now = time.time()
        one = bot.evaluate(_pool(2.0, RESERVE), _book(), None, 1.0, now)
        assert len(one) == 1
        if with_quiet_cycle:
            quiet = bot.evaluate(_pool(2.0, RESERVE), _book(bid=2.010), None, 1.0, now + 6.0)
            assert quiet == []
        three = bot.evaluate(_pool(2.0012, RESERVE), _book(), None, 1.0, now + 12.0)
        return three

    def test_one_quiet_cycle_does_not_erase_our_swap(self):
        """Audit E: trade 3 booked $1.24 more than with the impact kept."""
        control = self._run(with_quiet_cycle=False)
        quiet = self._run(with_quiet_cycle=True)
        assert len(control) == 1 and len(quiet) == 1
        assert any(leg.get("leg") == "own impact" for leg in quiet[0].legs)
        assert quiet[0].profit_usd == pytest.approx(control[0].profit_usd, abs=0.01)

    def test_the_observed_pool_moving_past_our_swap_still_clears_it(self):
        bot = _impact_bot()
        now = time.time()
        bot.evaluate(_pool(2.0, RESERVE), _book(), None, 1.0, now)
        _, after = bot._impact_anchor
        bot.evaluate(_pool(after * 1.001, RESERVE), _book(bid=2.0), None, 1.0, now + 6.0)
        assert bot._pending_swaps == []
        assert bot.stats.own_impact_reconciled == 1


class TestOwnImpactDecays:
    def _impact_bps(self, bot, now):
        observed = _pool(2.0, RESERVE)
        priced = bot._pricing_pool(observed, Side.BUY_BASE, now)
        return (spot_price(priced) / spot_price(observed) - 1.0) * 10_000.0

    def test_the_impact_halves_over_one_half_life(self):
        bot = _impact_bot(half_life=300.0)
        bot._pending_swaps.append((Side.BUY_BASE, 500.0, 1_000.0))
        full = self._impact_bps(bot, 1_000.0)
        half = self._impact_bps(bot, 1_300.0)
        assert full > 0
        assert half == pytest.approx(full / 2.0, rel=0.02)

    def test_a_long_decayed_swap_is_dropped(self):
        bot = _impact_bot(half_life=300.0)
        bot._pending_swaps.append((Side.BUY_BASE, 500.0, 1_000.0))
        bot._update_impact_anchor(_pool(2.0, RESERVE), 1_000.0)
        bot._decay_own_impact(1_000.0 + 11 * 300.0)
        assert bot._pending_swaps == []
        assert bot.stats.own_impact_expired == 1

    def test_zero_half_life_never_decays(self):
        bot = _impact_bot(half_life=0.0)
        bot._pending_swaps.append((Side.BUY_BASE, 500.0, 1_000.0))
        assert self._impact_bps(bot, 1_000.0) == pytest.approx(
            self._impact_bps(bot, 100_000.0)
        )
        bot._decay_own_impact(100_000.0)
        assert len(bot._pending_swaps) == 1

    def test_the_half_life_is_configured(self):
        assert Config().own_impact.half_life_seconds == 2_000.0
        assert Config.load("config.yaml").own_impact.half_life_seconds == 2_000.0

    def test_the_default_decays_no_faster_than_any_measured_pool(self):
        """Review of 2026-09-24: the slowest measured pool kept 90% of a
        move at 300 s. Our swap must keep at least that much, or the next
        cycle is priced on a pool that has forgotten it too soon."""
        half_life = Config().own_impact.half_life_seconds
        assert 0.5 ** (300.0 / half_life) >= 0.90


# -- 3. the floor decides whether to send, not whether to book -------------


def _floor_book() -> OrderBook:
    # A small resting bid above the pool: one clip worth ~$20.
    return OrderBook(
        symbol="TKN-USDT",
        bids=(Level(2.06, 10.0), Level(1.90, 100_000.0)),
        asks=(Level(2.07, 1_000.0), Level(2.10, 1_000.0)),
        timestamp_ms=1,
        sequence=0,
    )


def _floor_bot(drift: bool) -> RouteBot:
    return _bot(_config(model_drift=drift, model_own_impact=True))


def _prime(bot: RouteBot, closing_bps: float) -> None:
    for _ in range(MIN_SAMPLES):
        bot.drift._samples.append(1.0)
        bot.drift._conditional.append((closing_bps, 6.0))


class TestTheFloorIsADecision:
    def _decided(self):
        probe = _floor_bot(drift=False)
        decided = probe.evaluate(_pool(2.0), _floor_book(), None, 1.0, time.time())
        assert len(decided) == 1
        return decided[0]

    def test_a_sent_cycle_that_drifts_under_the_floor_is_booked(self):
        """Audit B: decided $0.47, landed $0.05. It happened, so it counts,
        and what it took stays taken."""
        decided = self._decided()
        closing = (decided.profit_usd - 0.05) / decided.notional_usd * 10_000.0
        bot = _floor_bot(drift=True)
        _prime(bot, closing)
        now = time.time()
        first = bot.evaluate(_pool(2.0), _floor_book(), None, 1.0, now)
        assert len(first) == 1
        assert first[0].profit_usd == pytest.approx(0.05, abs=1e-6)
        assert bot.stats.taker_executions == 1
        assert bot.stats.sent_below_floor == 1
        assert bot.stats.declined_below_floor == 0
        assert bot.book_memory.remembered("TKN-USDT") > 0
        assert bot._pending_swaps
        assert bot.last_trade_reference > 0
        assert bot.traded_notional_usd == pytest.approx(decided.notional_usd)

        # Past the repeat guard; the 10-token bid is gone from our view.
        bot.drift._conditional.clear()
        for _ in range(MIN_SAMPLES):
            bot.drift._conditional.append((0.0, 6.0))
        second = bot.evaluate(_pool(2.002), _floor_book(), None, 1.0, now + 6.0)
        assert second == []

    def test_a_sent_cycle_that_drifts_into_a_loss_is_booked(self):
        decided = self._decided()
        closing = (decided.profit_usd + 0.20) / decided.notional_usd * 10_000.0
        bot = _floor_bot(drift=True)
        _prime(bot, closing)
        booked = bot.evaluate(_pool(2.0), _floor_book(), None, 1.0, time.time())
        assert len(booked) == 1
        assert booked[0].profit_usd == pytest.approx(-0.20, abs=1e-6)
        assert bot.stats.sent_below_floor == 1

    def test_a_cycle_decided_under_the_floor_is_not_sent(self):
        decided = self._decided()
        bot = _floor_bot(drift=False)
        bot.config.capital.min_profit_usd = decided.profit_usd + 0.01
        out = bot.evaluate(_pool(2.0), _floor_book(), None, 1.0, time.time())
        assert out == []
        assert bot.stats.declined_below_floor == 1
        assert bot.stats.taker_executions == 0
        assert bot.book_memory.remembered("TKN-USDT") == 0


# -- 4. believability compares like with like ------------------------------


def _believable_bot():
    config = Config()
    config.capital.max_participation_rate = 0.0
    config.execution.model_drift = False
    config.rotation.enabled = False
    bot = _bot(config)
    for _ in range(100):
        bot.spread_samples.add(10.0)
    return bot


class TestBelievability:
    def test_a_buy_on_exchange_trade_at_its_widest_gap_is_booked(self):
        """Audit H: screen 250.0 bps (1 - ask/pool), trade implies 256.4
        (pool/ask - 1). Same gap, now the same answer as the sell side."""
        bot = _believable_bot()
        now = time.time()
        bot.screen(_pool(2.0), top_bid=1.94, top_ask=1.95, bridge_price_usd=1.0, now=now)
        book = OrderBook(
            "TKN-USDT",
            bids=(Level(1.94, 1_000.0),),
            asks=(Level(1.95, 100.0), Level(2.10, 1_000.0)),
        )
        out = bot.evaluate(_pool(2.0), book, None, 1.0, now)
        assert len(out) == 1
        assert bot.stats.rejected_implausible_outcome == 0

    def test_the_sell_side_at_its_widest_gap_is_still_booked(self):
        bot = _believable_bot()
        now = time.time()
        bot.screen(_pool(2.0), top_bid=2.05, top_ask=2.06, bridge_price_usd=1.0, now=now)
        book = OrderBook(
            "TKN-USDT",
            bids=(Level(2.05, 100.0), Level(1.90, 100_000.0)),
            asks=(Level(2.06, 1_000.0),),
        )
        assert len(bot.evaluate(_pool(2.0), book, None, 1.0, now)) == 1

    def _trip(self, implied_bps: float) -> RoundTrip:
        trip = RoundTrip(label="t", notional_usd=250.0)
        trip.usd_out = 250.0
        trip.usd_in = 250.0 * (1.0 + implied_bps / 10_000.0)
        return trip

    def test_the_basis_conversion(self):
        assert _screen_gap_in_trade_basis(250.0, Direction.BUY_CEX_SELL_DEX) == pytest.approx(
            (2.0 / 1.95 - 1.0) * 10_000.0, rel=1e-9
        )
        assert _screen_gap_in_trade_basis(250.0, Direction.BUY_DEX_SELL_CEX) == 250.0

    def test_a_gap_wider_than_ever_seen_is_still_refused(self):
        bot = _believable_bot()
        bot.spread_samples.add(250.0)
        buy = Direction.BUY_CEX_SELL_DEX
        widest = _screen_gap_in_trade_basis(250.0, buy)
        assert bot._outcome_is_believable(self._trip(widest - 0.1), buy)
        assert not bot._outcome_is_believable(self._trip(widest + 0.5), buy)
        sell = Direction.BUY_DEX_SELL_CEX
        assert bot._outcome_is_believable(self._trip(249.9), sell)
        assert not bot._outcome_is_believable(self._trip(250.5), sell)

    def test_the_audits_cases_pass_on_the_conversion_alone(self):
        """Review of 2026-09-24: the 5 bps slack was never needed. POP's
        widest screen 256.2 converts to 262.94 against 262.8 implied; 360.0
        to 373.44 against 373.2; 250.0 to 256.41 against 256.4."""
        buy = Direction.BUY_CEX_SELL_DEX
        for screened, implied in ((256.2, 262.8), (360.0, 373.2), (250.0, 256.4)):
            assert implied <= _screen_gap_in_trade_basis(screened, buy)
        assert OUTCOME_TOLERANCE_BPS <= 0.01


# -- 5. one book memory per market, shared by every route on it ------------


class TestSharedBookMemory:
    def test_two_routes_on_one_market_cannot_eat_the_same_order(self):
        """Audit E2: routes on pools A and B each took the 125 @ 2.059 bid,
        booking $514.75 against a $257.38 level."""
        memories: dict[str, BookMemory] = {}
        config = _config(model_book_memory=True, model_own_impact=False, model_drift=False)
        a = _bot(config, pair="0xpoolA", book_memories=memories)
        b = _bot(config, pair="0xpoolB", book_memories=memories)
        assert a.route.route_id != b.route.route_id
        assert a.book_memory is b.book_memory
        now = time.time()
        book = _book()
        ra = a.evaluate(_pool(2.0), book, None, 1.0, now)
        rb = b.evaluate(_pool(2.0), book, None, 1.0, now)
        assert len(ra) == 1
        assert rb == []
        assert ra[0].notional_usd <= 2.059 * 125.0 + 1e-6

    def test_a_bot_built_alone_keeps_a_private_memory(self):
        config = _config()
        a = _bot(config, pair="0xpoolA")
        b = _bot(config, pair="0xpoolB")
        assert a.book_memory is not b.book_memory

    def test_the_engine_shares_memory_and_the_drift_pool(self):
        config = Config()
        pool_a = make_pool(chain_id="base")
        pool_a.pair_address = "0xpoolA"
        pool_b = make_pool(chain_id="base")
        pool_b.pair_address = "0xpoolB"
        engine = SimulationEngine(
            routes=[make_route(pool=pool_a), make_route(pool=pool_b)],
            kucoin=MutableKuCoin({}, {}),
            dexscreener=StubDex(),
            config=config,
        )
        first, second = engine.bots.values()
        assert first.book_memory is second.book_memory
        assert first.drift.pooled is second.drift.pooled is engine.drift_pool

    def test_in_one_engine_tick_the_second_route_sees_the_first_routes_fills(self):
        config = Config()
        config.runtime.duration_seconds = 0.35
        config.runtime.poll_interval_seconds = 0.1
        config.capital.max_participation_rate = 0.0
        config.rotation.enabled = False
        routes = []
        for address in ("0xPOOLA", "0xPOOLB"):
            pool = make_pool(
                price_native=2.0, price_usd=2.0, reserve_base=5_000_000.0,
                chain_id="base", base_address="0xbase", quote_address="0xquote",
            )
            pool.pair_address = address
            routes.append(make_route(pool=pool))
        kucoin = MutableKuCoin(
            {"TKN-USDT": {"buy": "2.059", "sell": "2.07"}}, {"TKN-USDT": _book()}
        )
        rpc = StubRpc(
            {
                "base:0xpoola": chain_price("0xPOOLA", 2.0),
                "base:0xpoolb": chain_price("0xPOOLB", 2.0),
            }
        )
        engine = SimulationEngine(
            routes=routes, kucoin=kucoin, dexscreener=StubDex(), config=config, rpc=rpc
        )
        result = asyncio.run(engine.run())
        booked = sum(trade.notional_usd for trade in result.trades)
        assert len(result.trades) == 1
        assert booked <= 2.059 * 125.0 + 1e-6

    def test_with_a_sequenced_book_the_second_route_prices_the_reduced_book(self):
        """Review of 2026-09-24: every KuCoin snapshot carries a sequence,
        and the refusal keyed by market alone turned the second route away
        in any tick the first had filled, so the reduced book the docstrings
        describe was priced only in tests with sequence 0. Refused per route,
        route B takes what route A left and nothing A took."""
        config = Config()
        config.runtime.duration_seconds = 0.35
        config.runtime.poll_interval_seconds = 0.1
        config.capital.max_participation_rate = 0.0
        config.rotation.enabled = False
        routes = []
        for address in ("0xPOOLA", "0xPOOLB"):
            pool = make_pool(
                price_native=2.0, price_usd=2.0, reserve_base=5_000_000.0,
                chain_id="base", base_address="0xbase", quote_address="0xquote",
            )
            pool.pair_address = address
            routes.append(make_route(pool=pool))
        book = OrderBook(
            symbol="TKN-USDT",
            bids=(Level(2.059, 125.0), Level(2.055, 2_000.0), Level(1.90, 100_000.0)),
            asks=(Level(2.07, 1_000.0), Level(2.10, 1_000.0)),
            timestamp_ms=1,
            sequence=12_345,
        )
        kucoin = MutableKuCoin({"TKN-USDT": {"buy": "2.059", "sell": "2.07"}}, {"TKN-USDT": book})
        rpc = StubRpc(
            {
                "base:0xpoola": chain_price("0xPOOLA", 2.0),
                "base:0xpoolb": chain_price("0xPOOLB", 2.0),
            }
        )
        engine = SimulationEngine(
            routes=routes, kucoin=kucoin, dexscreener=StubDex(), config=config, rpc=rpc
        )
        result = asyncio.run(engine.run())
        assert {trade.route_id for trade in result.trades} == {r.route_id for r in routes}
        assert len(result.trades) == 2
        booked = sum(trade.notional_usd for trade in result.trades)
        assert booked <= 2.059 * 125.0 + 2.055 * 2_000.0 + 1e-6
