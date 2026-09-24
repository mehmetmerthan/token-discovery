"""Our own swap moves the pool, and the next cycle must see that.

The pool snapshot is replaced from the feed or the chain every cycle, so
the move our own trade would have made was never in the price the next
trade was decided on. The impact is carried forward only where it makes
the next price worse, and only until real flow has moved the pool past
where our trade would have left it or the gap has closed.
"""

from __future__ import annotations

import time

import pytest

from arbsim.config import Config
from arbsim.core.amm import Pool, Side, apply_swap, spot_price
from arbsim.core.orderbook import Level, OrderBook
from arbsim.sim.bot import RouteBot

from .factories import make_pool, make_route


def _config(model_own_impact: bool = True) -> Config:
    config = Config()
    # Enough inventory for two same-direction cycles of a bounded size.
    config.capital.total_usd = 10_000.0
    config.capital.max_trade_usd = 250.0
    config.capital.max_participation_rate = 0.0
    config.execution.model_book_memory = False
    config.execution.model_own_impact = model_own_impact
    config.execution.model_drift = False
    return config


def _shallow(price: float = 2.0):
    """A pool where $250 moves the price by about twelve basis points."""
    return make_pool(price_native=price, price_usd=price, reserve_base=100_000.0)


def _book() -> OrderBook:
    return OrderBook(
        symbol="TKN-USDT",
        bids=(Level(2.059, 100_000.0), Level(1.90, 100_000.0)),
        asks=(Level(2.07, 100_000.0),),
        timestamp_ms=1,
    )


class TestPricingPool:
    def test_nothing_pending_returns_the_observed_pool(self):
        bot = RouteBot(make_route(pool=_shallow()), _config())
        pool = _shallow().to_pool()
        assert bot._pricing_pool(pool, Side.SELL_BASE) is pool

    def test_a_pending_sell_makes_the_next_sell_worse(self):
        bot = RouteBot(make_route(pool=_shallow()), _config())
        pool = _shallow().to_pool()
        bot._pending_swaps.append((Side.SELL_BASE, 1_000.0))
        priced = bot._pricing_pool(pool, Side.SELL_BASE)
        assert spot_price(priced) < spot_price(pool)

    def test_a_pending_sell_does_not_make_a_buy_cheaper(self):
        bot = RouteBot(make_route(pool=_shallow()), _config())
        pool = _shallow().to_pool()
        bot._pending_swaps.append((Side.SELL_BASE, 1_000.0))
        assert bot._pricing_pool(pool, Side.BUY_BASE) is pool

    def test_disabled_returns_the_observed_pool(self):
        bot = RouteBot(make_route(pool=_shallow()), _config(model_own_impact=False))
        pool = _shallow().to_pool()
        bot._pending_swaps.append((Side.SELL_BASE, 1_000.0))
        assert bot._pricing_pool(pool, Side.SELL_BASE) is pool

    def test_same_direction_swaps_compose(self):
        bot = RouteBot(make_route(pool=_shallow()), _config())
        pool = _shallow().to_pool()
        bot._pending_swaps.append((Side.SELL_BASE, 1_000.0))
        once = spot_price(bot._pricing_pool(pool, Side.SELL_BASE))
        bot._pending_swaps.append((Side.SELL_BASE, 1_000.0))
        twice = spot_price(bot._pricing_pool(pool, Side.SELL_BASE))
        assert twice < once


class TestReconciliation:
    def _bot_with_pending_sell(self):
        bot = RouteBot(make_route(pool=_shallow()), _config())
        pool = _shallow().to_pool()
        bot._pending_swaps.append((Side.SELL_BASE, 1_000.0))
        bot._update_impact_anchor(pool)
        return bot, pool

    def test_clears_once_the_market_has_moved_past_our_impact(self):
        bot, pool = self._bot_with_pending_sell()
        _, after = bot._impact_anchor
        moved = Pool(reserve_base=pool.reserve_base, reserve_quote=pool.reserve_base * after * 0.999, fee=pool.fee)
        bot._reconcile_own_impact(moved)
        assert bot._pending_swaps == []

    def test_keeps_it_while_the_market_moves_the_other_way(self):
        bot, pool = self._bot_with_pending_sell()
        wider = Pool(reserve_base=pool.reserve_base, reserve_quote=pool.reserve_quote * 1.01, fee=pool.fee)
        bot._reconcile_own_impact(wider)
        assert len(bot._pending_swaps) == 1

    def test_keeps_it_while_the_market_has_not_reached_it(self):
        bot, pool = self._bot_with_pending_sell()
        before, after = bot._impact_anchor
        halfway = Pool(reserve_base=pool.reserve_base, reserve_quote=pool.reserve_base * (before + after) / 2.0, fee=pool.fee)
        bot._reconcile_own_impact(halfway)
        assert len(bot._pending_swaps) == 1


class TestInTheBot:
    def _two_trades(self, model_own_impact: bool):
        """Buy on the DEX twice while the observed pool drifts the other way."""
        bot = RouteBot(make_route(pool=_shallow()), _config(model_own_impact))
        now = time.time()
        first = bot.evaluate(_shallow(2.0).to_pool(), _book(), None, 1.0, now)
        # The observed pool moves 6 bps *away* from where our buy would have
        # pushed it: past the repeat guard, gap wider, impact still pending.
        second = bot.evaluate(_shallow(2.0 * 0.9994).to_pool(), _book(), None, 1.0, now + 6.0)
        return bot, first, second

    def test_the_second_trade_is_priced_worse_with_impact(self):
        with_impact, one, two = self._two_trades(True)
        without, one_w, two_w = self._two_trades(False)
        assert len(two) == 1 and len(two_w) == 1
        assert one[0].profit_usd == pytest.approx(one_w[0].profit_usd)
        assert two[0].profit_usd < two_w[0].profit_usd
        assert with_impact.stats.impacted_trades == 1
        assert any(leg["leg"] == "own impact" for leg in two[0].legs)

    def test_a_cycle_priced_with_our_swap_but_not_sent_is_not_a_trade(self):
        """Review of 2026-09-24: the count was taken when the cycle was
        priced, before the floor decided whether to send it, so a declined
        cycle read as a trade (POP: 26 trades, 7 with an own-impact leg,
        counter 11). Trades are now counted as they settle; priced cycles
        are counted apart."""
        bot, first, _ = self._two_trades(True)
        assert len(first) == 1
        bot.config.capital.min_profit_usd = 1_000_000.0
        third = bot.evaluate(
            _shallow(2.0 * 0.9988).to_pool(), _book(), None, 1.0, time.time() + 12.0
        )
        assert third == []
        booked_with_impact = sum(
            1
            for trade in bot.trades
            if any(leg["leg"] == "own impact" for leg in trade.legs)
        )
        assert bot.stats.impacted_trades == booked_with_impact == 1
        assert bot.stats.impacted_cycles == 2

    def test_the_repeat_guard_and_drift_see_the_observed_pool(self):
        bot = RouteBot(make_route(pool=_shallow()), _config())
        now = time.time()
        observed = _shallow(2.0).to_pool()
        # Small enough that the cycle still books; the point is what the
        # guards saw, not whether the trade paid.
        bot._pending_swaps.append((Side.BUY_BASE, 500.0))
        bot._update_impact_anchor(observed)
        bot.evaluate(observed, _book(), None, 1.0, now, price_source="chain")
        assert bot.drift._last[1] == pytest.approx(spot_price(observed))
        assert bot.last_trade_reference == pytest.approx(spot_price(observed))

    def test_a_gap_closed_on_the_feed_does_not_forget_the_impact(self):
        """The exchange can close a gap as well as the pool can; only the
        observed pool moving past our swap, or time, removes it."""
        bot = RouteBot(make_route(pool=_shallow()), _config())
        bot._pending_swaps.append((Side.BUY_BASE, 5_000.0))
        bot._update_impact_anchor(_shallow().to_pool())
        # Top of book sitting on the DEX price: no edge at all.
        bot.screen(_shallow().to_pool(), 1.999, 2.001, 1.0, time.time())
        assert len(bot._pending_swaps) == 1

    def test_a_deep_pool_is_barely_affected(self):
        deep = make_pool(price_native=2.0, price_usd=2.0, reserve_base=50_000_000.0)
        bot = RouteBot(make_route(pool=deep), _config())
        pool = deep.to_pool()
        bot._pending_swaps.append((Side.SELL_BASE, 100.0))
        priced = bot._pricing_pool(pool, Side.SELL_BASE)
        assert abs(spot_price(priced) / spot_price(pool) - 1.0) * 10_000 < 0.1
