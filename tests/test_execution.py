"""Tests for virtual execution of arbitrage cycles."""

from __future__ import annotations

import pytest

from arbsim.config import Config
from arbsim.core.amm import Pool
from arbsim.core.models import Direction, Strategy
from arbsim.core.orderbook import Level, OrderBook
from arbsim.sim.execution import (
    MarketView,
    execute_maker_cycle,
    execute_taker_cycle,
)

from .factories import make_book, make_pool, make_route


def zero_fee_config() -> Config:
    """A frictionless world, so cash flows can be checked in closed form."""
    config = Config()
    config.fees.cex_maker_fee = 0.0
    config.fees.cex_taker_fee = 0.0
    config.fees.holds_kcs = False
    config.fees.stable_conversion_fee = 0.0
    return config


def deep_pool(price: float = 2.0, fee: float = 0.0) -> Pool:
    """A pool so deep that price impact is numerically negligible."""
    return Pool(reserve_base=1e12, reserve_quote=1e12 * price, fee=fee)


def two_point_view(
    pool: Pool | None = None,
    book: OrderBook | None = None,
    gas_usd: float = 0.0,
) -> MarketView:
    route = make_route(strategy=Strategy.TWO_POINT, gas_usd=gas_usd)
    return MarketView(
        route=route,
        pool=pool if pool is not None else deep_pool(),
        token_book=book if book is not None else make_book(mid=2.0),
        bridge_book=None,
        bridge_price_usd=1.0,
    )


def triangular_view(
    pool: Pool | None = None,
    token_book: OrderBook | None = None,
    bridge_book: OrderBook | None = None,
    bridge_price_usd: float = 3_000.0,
    gas_usd: float = 0.0,
) -> MarketView:
    """A TKN/WETH pool balanced against TKN-USDT and ETH-USDT."""
    route = make_route(
        strategy=Strategy.TRIANGULAR, bridge_symbol="ETH-USDT", gas_usd=gas_usd
    )
    return MarketView(
        route=route,
        pool=pool if pool is not None else deep_pool(price=2.0 / 3_000.0),
        token_book=token_book if token_book is not None else make_book(mid=2.0),
        bridge_book=(
            bridge_book
            if bridge_book is not None
            else make_book(mid=3_000.0, symbol="ETH-USDT", size_per_level=50.0)
        ),
        bridge_price_usd=bridge_price_usd,
    )


class TestMakerBidCycle:
    def test_frictionless_profit_matches_closed_form(self):
        """Buy at P, sell on-chain at S: profit approaches N * (S/P - 1).

        The residual is the pool's own price impact, which is tiny but never
        zero for a finite pool -- and is always a cost, never a windfall.
        """
        config = zero_fee_config()
        view = two_point_view()
        notional, fill_price = 1_000.0, 1.976

        trip = execute_maker_cycle(view, "bid", notional, fill_price, config)

        expected = notional * (2.0 / fill_price - 1.0)
        assert not trip.aborted
        assert trip.profit_usd == pytest.approx(expected, rel=1e-6)
        assert trip.profit_usd < expected

    def test_no_spread_means_no_profit(self):
        config = zero_fee_config()
        trip = execute_maker_cycle(two_point_view(), "bid", 1_000.0, 2.0, config)
        assert trip.profit_usd == pytest.approx(0.0, abs=1e-5)
        assert trip.profit_usd <= 0.0

    def test_fees_erode_the_spread(self):
        """The same gap yields less once real fees apply."""
        free = execute_maker_cycle(
            two_point_view(), "bid", 1_000.0, 1.976, zero_fee_config()
        )
        charged = execute_maker_cycle(
            two_point_view(pool=deep_pool(fee=0.003)),
            "bid",
            1_000.0,
            1.976,
            Config(),
        )
        assert charged.profit_usd < free.profit_usd

    def test_gas_is_charged_once_per_swap(self):
        config = zero_fee_config()
        trip = execute_maker_cycle(
            two_point_view(gas_usd=0.75), "bid", 1_000.0, 2.0, config
        )
        assert trip.ledger.gas_usd == pytest.approx(0.75)
        assert trip.profit_usd == pytest.approx(-0.75, abs=1e-5)

    def test_slippage_is_booked_to_the_ledger(self):
        config = zero_fee_config()
        shallow = Pool(reserve_base=100_000.0, reserve_quote=200_000.0, fee=0.0)
        trip = execute_maker_cycle(
            two_point_view(pool=shallow), "bid", 1_000.0, 2.0, config
        )
        assert trip.ledger.dex_slippage_usd > 0
        assert trip.profit_usd < 0

    def test_stable_conversion_is_charged_when_required(self):
        config = zero_fee_config()
        config.fees.stable_conversion_fee = 0.001
        route = make_route(strategy=Strategy.TWO_POINT, needs_stable_conversion=True)
        view = MarketView(route, deep_pool(), make_book(mid=2.0), None, 1.0)
        trip = execute_maker_cycle(view, "bid", 1_000.0, 2.0, config)
        assert trip.ledger.cex_fees_usd == pytest.approx(1.0, rel=1e-6)

    def test_maker_fee_is_charged_on_the_limit_order(self):
        config = Config()
        trip = execute_maker_cycle(
            two_point_view(), "bid", 1_000.0, 2.0, config
        )
        # 10 bps less the 20% KCS discount = 8 bps of 1,000.
        assert trip.ledger.cex_fees_usd == pytest.approx(0.8, rel=1e-9)


class TestMakerAskCycle:
    def test_frictionless_profit_matches_closed_form(self):
        """Sell at P, buy back on-chain at S: profit = N * (1 - S/P)."""
        config = zero_fee_config()
        view = two_point_view()
        notional, fill_price = 1_000.0, 2.024

        trip = execute_maker_cycle(view, "ask", notional, fill_price, config)

        expected = notional * (1.0 - 2.0 / fill_price)
        assert trip.profit_usd == pytest.approx(expected, rel=1e-6)
        assert trip.profit_usd < expected

    def test_repurchases_exactly_the_quantity_sold(self):
        """A balanced cycle must close flat, not leave directional exposure."""
        config = zero_fee_config()
        trip = execute_maker_cycle(two_point_view(), "ask", 1_000.0, 2.024, config)
        sold = next(leg for leg in trip.legs if leg["leg"] == "cex_limit_sell")
        bought = next(leg for leg in trip.legs if leg["leg"] == "dex_buy_token")
        assert bought["token_out"] == pytest.approx(sold["token_quantity"])

    def test_aborts_when_the_pool_cannot_supply_the_quantity(self):
        config = zero_fee_config()
        tiny = Pool(reserve_base=1.0, reserve_quote=2.0, fee=0.0)
        trip = execute_maker_cycle(
            two_point_view(pool=tiny), "ask", 1_000.0, 2.0, config
        )
        assert trip.aborted
        assert "shallow" in trip.aborted_reason


class TestMakerCycleGuards:
    @pytest.mark.parametrize(
        "notional,price", [(0.0, 2.0), (1_000.0, 0.0), (-5.0, 2.0)]
    )
    def test_rejects_degenerate_fills(self, notional, price):
        trip = execute_maker_cycle(
            two_point_view(), "bid", notional, price, Config()
        )
        assert trip.aborted

    def test_rejects_an_unknown_side(self):
        trip = execute_maker_cycle(two_point_view(), "sideways", 100.0, 2.0, Config())
        assert trip.aborted
        assert "unknown side" in trip.aborted_reason

    def test_rejects_an_invalid_book(self):
        empty = OrderBook(symbol="TKN-USDT", bids=(), asks=())
        trip = execute_maker_cycle(
            two_point_view(book=empty), "bid", 100.0, 2.0, Config()
        )
        assert trip.aborted


class TestTakerCycle:
    def test_profits_when_the_dex_is_cheaper(self):
        """Pool at 1.90 against a book at 2.00: buy on-chain, sell at the CEX."""
        config = zero_fee_config()
        view = two_point_view(pool=deep_pool(price=1.90))
        trip = execute_taker_cycle(view, Direction.BUY_DEX_SELL_CEX, 1_000.0, config)
        assert not trip.aborted
        assert trip.profit_usd > 0
        # ~1,000 buys 526.3 tokens at 1.90, sold near 2.00 -> ~52 profit.
        assert trip.profit_usd == pytest.approx(51.0, abs=3.0)

    def test_profits_when_the_cex_is_cheaper(self):
        config = zero_fee_config()
        view = two_point_view(pool=deep_pool(price=2.10))
        trip = execute_taker_cycle(view, Direction.BUY_CEX_SELL_DEX, 1_000.0, config)
        assert trip.profit_usd > 0

    def test_loses_when_prices_agree(self):
        """With no gap, crossing both spreads must lose."""
        config = zero_fee_config()
        trip = execute_taker_cycle(
            two_point_view(), Direction.BUY_DEX_SELL_CEX, 1_000.0, config
        )
        assert trip.profit_usd < 0

    def test_taker_fees_are_charged(self):
        trip = execute_taker_cycle(
            two_point_view(pool=deep_pool(price=1.90, fee=0.003)),
            Direction.BUY_DEX_SELL_CEX,
            1_000.0,
            Config(),
        )
        assert trip.ledger.cex_fees_usd > 0
        assert trip.ledger.dex_fees_usd == pytest.approx(3.0, rel=1e-9)

    def test_aborts_when_the_book_is_too_thin(self):
        thin = make_book(mid=2.0, levels=1, size_per_level=0.5)
        view = two_point_view(pool=deep_pool(price=1.5), book=thin)
        trip = execute_taker_cycle(
            view, Direction.BUY_DEX_SELL_CEX, 100_000.0, zero_fee_config()
        )
        assert trip.aborted

    @pytest.mark.parametrize("notional", [0.0, -10.0])
    def test_rejects_non_positive_notional(self, notional):
        trip = execute_taker_cycle(
            two_point_view(), Direction.BUY_DEX_SELL_CEX, notional, Config()
        )
        assert trip.aborted


class TestTriangularCycles:
    def test_maker_bid_closes_through_the_bridge_market(self):
        config = zero_fee_config()
        view = triangular_view()
        trip = execute_maker_cycle(view, "bid", 1_000.0, 1.976, config)
        legs = [leg["leg"] for leg in trip.legs]
        assert "dex_sell_token" in legs
        assert "cex_market_sell_bridge" in legs
        assert not trip.aborted

    def test_maker_ask_buys_the_bridge_back(self):
        config = zero_fee_config()
        trip = execute_maker_cycle(triangular_view(), "ask", 1_000.0, 2.024, config)
        legs = [leg["leg"] for leg in trip.legs]
        assert "dex_buy_token" in legs
        assert "cex_market_buy_bridge" in legs

    def test_triangular_is_costlier_than_two_point_for_the_same_gap(self):
        """Eq. (7) carries an extra taker fee and extra slippage over Eq. (6)."""
        config = Config()
        two_point = execute_maker_cycle(
            two_point_view(pool=deep_pool(fee=0.003)), "bid", 1_000.0, 1.976, config
        )
        triangular = execute_maker_cycle(
            triangular_view(pool=deep_pool(price=2.0 / 3_000.0, fee=0.003)),
            "bid",
            1_000.0,
            1.976,
            config,
        )
        assert triangular.profit_usd < two_point.profit_usd

    def test_aborts_without_a_bridge_book(self):
        view = triangular_view(bridge_book=OrderBook("ETH-USDT", (), ()))
        trip = execute_maker_cycle(view, "bid", 1_000.0, 1.976, zero_fee_config())
        assert trip.aborted

    def test_aborts_when_the_bridge_price_is_missing(self):
        view = triangular_view(bridge_price_usd=0.0)
        trip = execute_maker_cycle(view, "bid", 1_000.0, 1.976, zero_fee_config())
        assert trip.aborted

    def test_aborts_when_bridge_depth_is_exhausted(self):
        thin = OrderBook(
            symbol="ETH-USDT",
            bids=(Level(2_999.0, 0.0001),),
            asks=(Level(3_001.0, 0.0001),),
        )
        view = triangular_view(bridge_book=thin)
        trip = execute_maker_cycle(view, "bid", 10_000.0, 1.976, zero_fee_config())
        assert trip.aborted

    def test_taker_cycle_round_trips_the_bridge(self):
        config = zero_fee_config()
        view = triangular_view(pool=deep_pool(price=1.90 / 3_000.0))
        trip = execute_taker_cycle(view, Direction.BUY_DEX_SELL_CEX, 1_000.0, config)
        assert not trip.aborted
        assert trip.profit_usd > 0


class TestBridgeWalkInversion:
    def test_buying_an_exact_quantity_respects_the_book(self):
        """Buying a bridge quantity must cost at least the best-ask value."""
        config = zero_fee_config()
        view = triangular_view()
        trip = execute_maker_cycle(view, "ask", 1_000.0, 2.024, config)
        leg = next(
            leg for leg in trip.legs if leg["leg"] == "cex_market_buy_bridge"
        )
        assert leg["average_price"] >= view.bridge_book.best_ask - 1e-9
        assert leg["bridge_out"] > 0


class TestLedgerConsistency:
    def test_ledger_costs_reconcile_with_the_profit_gap(self):
        """Profit must equal the frictionless profit less every booked cost."""
        config = Config()
        pool = Pool(reserve_base=500_000.0, reserve_quote=1_000_000.0, fee=0.003)
        view = two_point_view(pool=pool, gas_usd=0.05)
        notional, fill_price = 1_000.0, 1.976

        trip = execute_maker_cycle(view, "bid", notional, fill_price, config)
        frictionless = notional * (2.0 / fill_price - 1.0)
        booked = trip.ledger.total_usd

        assert trip.profit_usd == pytest.approx(frictionless - booked, rel=5e-3)

    def test_every_cost_line_is_populated_for_a_triangular_cycle(self):
        config = Config()
        pool = Pool(reserve_base=5_000_000.0, reserve_quote=3_333.0, fee=0.003)
        view = triangular_view(pool=pool, gas_usd=0.05)
        trip = execute_maker_cycle(view, "bid", 1_000.0, 1.976, config)
        ledger = trip.ledger
        assert ledger.cex_fees_usd > 0
        assert ledger.dex_fees_usd > 0
        assert ledger.dex_slippage_usd > 0
        assert ledger.gas_usd == pytest.approx(0.05)
