"""KuCoin charges by symbol class, and the venue publishes the class.

The simulator applied one flat schedule -- the class-A 0.1% with the KCS
discount, 8 bps -- to every market. KuCoin's ticker feed carries the base
rate and a class coefficient of 1, 2 or 3 per symbol, and 13 of the 17
symbols that traded in the 16.8-hour run were class 2 or 3: 16 or 24 bps a
leg. Recomputing that run's ledger with the venue's numbers took $554.62 to
$469.64 and put 69 of its trades under the profit floor.

The same audit found that a triangular cycle which buys on the DEX and sells
at the CEX never bought the bridge asset back: every such trade paid one
exchange fee where the balanced cycle pays two.
"""

from __future__ import annotations

import asyncio

import pytest

from arbsim.config import Config
from arbsim.core.costs import (
    VenueFees,
    to_bps,
    triangular_trade_cost,
    two_point_trade_cost,
)
from arbsim.core.models import Direction, Strategy
from arbsim.core.orderbook import OrderBook
from arbsim.exchanges.kucoin import apply_tickers, fees_from_ticker
from arbsim.sim.engine import SimulationEngine
from arbsim.sim.execution import MarketView, execute_taker_cycle
from arbsim.sim.quoting import breakeven_spread_bps, venue_fees

from .factories import make_book, make_pool, make_route, make_symbol


def _ticker(coefficient: str, **extra) -> dict:
    return {
        "buy": "1.99",
        "sell": "2.01",
        "volValue": "1000000",
        "makerFeeRate": "0.001",
        "takerFeeRate": "0.001",
        "makerCoefficient": coefficient,
        "takerCoefficient": coefficient,
        **extra,
    }


class TestTheTickerCarriesTheFee:
    def test_rate_times_coefficient(self):
        assert fees_from_ticker(_ticker("3")) == pytest.approx((0.003, 0.003))
        assert fees_from_ticker(_ticker("2")) == pytest.approx((0.002, 0.002))

    def test_a_missing_coefficient_means_class_a(self):
        ticker = {"makerFeeRate": "0.001", "takerFeeRate": "0.001"}
        assert fees_from_ticker(ticker) == pytest.approx((0.001, 0.001))

    def test_a_missing_rate_is_unknown_not_free(self):
        assert fees_from_ticker({"buy": "1", "sell": "1.01"}) is None
        assert fees_from_ticker({"makerFeeRate": "0", "takerFeeRate": "0.001"}) is None
        assert fees_from_ticker({}) is None

    def test_apply_tickers_records_the_fee_and_its_source(self):
        symbols = {
            "AKE-USDT": make_symbol("AKE-USDT", base="AKE"),
            "ZAMA-USDT": make_symbol("ZAMA-USDT", base="ZAMA"),
        }
        tickers = {
            "AKE-USDT": _ticker("3"),
            "ZAMA-USDT": {"buy": "1.99", "sell": "2.01", "volValue": "5"},
        }
        updated = apply_tickers(symbols, tickers)
        assert updated["AKE-USDT"].taker_fee == pytest.approx(0.003)
        assert updated["AKE-USDT"].fee_source == "venue"
        assert updated["ZAMA-USDT"].taker_fee == 0.0
        assert updated["ZAMA-USDT"].fee_source == "assumed"


class TestTheRouteCarriesItsFees:
    def test_two_point_adopts_the_token_market(self):
        route = make_route()
        assert route.adopt_cex_fees((0.003, 0.003), None)
        assert route.cex_taker_fee == pytest.approx(0.003)
        assert route.cex_fee_source == "venue"

    def test_triangular_needs_the_bridge_market_too(self):
        route = make_route(strategy=Strategy.TRIANGULAR, bridge_symbol="BNB-USDT")
        route.adopt_cex_fees((0.003, 0.003), None)
        assert route.cex_fee_source == "assumed"
        route.adopt_cex_fees(None, (0.001, 0.001))
        assert route.cex_fee_source == "venue"
        assert route.bridge_taker_fee == pytest.approx(0.001)

    def test_unchanged_fees_report_no_change(self):
        route = make_route()
        route.adopt_cex_fees((0.002, 0.002), None)
        assert not route.adopt_cex_fees((0.002, 0.002), None)
        assert not route.adopt_cex_fees(None, None)

    def test_as_dict_shows_the_fee_and_its_source(self):
        route = make_route()
        route.adopt_cex_fees((0.003, 0.003), None)
        row = route.as_dict()
        assert row["cex_taker_fee_bps"] == pytest.approx(30.0)
        assert row["cex_fee_source"] == "venue"
        assert "max_notional_usd" in row


class TestVenueFees:
    def test_uses_the_route_fee_with_the_kcs_discount(self):
        route = make_route()
        route.adopt_cex_fees((0.003, 0.003), None)
        fees = venue_fees(route, Config())
        assert to_bps(fees.cex_market_fee) == pytest.approx(24.0)
        assert to_bps(fees.cex_limit_fee) == pytest.approx(24.0)

    def test_falls_back_to_the_configured_schedule(self):
        fees = venue_fees(make_route(), Config())
        assert to_bps(fees.cex_market_fee) == pytest.approx(8.0)
        assert to_bps(fees.effective_bridge_market_fee) == pytest.approx(8.0)

    def test_the_bridge_market_keeps_its_own_class(self):
        route = make_route(strategy=Strategy.TRIANGULAR, bridge_symbol="BNB-USDT")
        route.adopt_cex_fees((0.003, 0.003), (0.001, 0.001))
        fees = venue_fees(route, Config())
        assert to_bps(fees.cex_market_fee) == pytest.approx(24.0)
        assert to_bps(fees.effective_bridge_market_fee) == pytest.approx(8.0)


class TestCostByStyle:
    def test_a_two_point_taker_pays_the_market_fee_once(self):
        fees = VenueFees(cex_limit_fee=0.0016, cex_market_fee=0.0024, dex_fee=0.0)
        taker = two_point_trade_cost(fees, 0.0, style="taker")
        maker = two_point_trade_cost(fees, 0.0, style="maker")
        assert taker.cex_market_fee_bps == pytest.approx(24.0)
        assert taker.cex_limit_fee_bps == 0.0
        assert maker.cex_limit_fee_bps == pytest.approx(16.0)
        assert maker.cex_market_fee_bps == 0.0

    def test_slippage_no_longer_smuggles_in_a_second_fee(self):
        fees = VenueFees(cex_limit_fee=0.0016, cex_market_fee=0.0008, dex_fee=0.0)
        cost = two_point_trade_cost(fees, 0.0, cex_slippage=0.0005, style="maker")
        assert cost.cex_market_fee_bps == 0.0
        assert cost.cex_slippage_bps == pytest.approx(5.0)

    def test_triangular_taker_charges_both_legs_at_their_own_fee(self):
        fees = VenueFees(
            cex_limit_fee=0.0024,
            cex_market_fee=0.0024,
            dex_fee=0.0,
            bridge_market_fee=0.0008,
        )
        taker = triangular_trade_cost(fees, 0.0, 0.0, style="taker")
        assert taker.cex_limit_fee_bps == 0.0
        assert taker.cex_market_fee_bps == pytest.approx(32.0)
        maker = triangular_trade_cost(fees, 0.0, 0.0, style="maker")
        assert maker.cex_limit_fee_bps == pytest.approx(24.0)
        assert maker.cex_market_fee_bps == pytest.approx(8.0)

    def test_the_papers_single_schedule_is_unchanged(self):
        fees = VenueFees(cex_limit_fee=0.002, cex_market_fee=0.001, dex_fee=0.002)
        assert triangular_trade_cost(fees, 0.001, 0.0005).total_bps == pytest.approx(65.0)


class TestBreakEvenMovesWithTheClass:
    def test_class_three_costs_sixteen_bps_more_per_leg(self):
        config = Config()
        cheap = make_route(gas_usd=0.0)
        cheap.adopt_cex_fees((0.001, 0.001), None)
        dear = make_route(gas_usd=0.0)
        dear.adopt_cex_fees((0.003, 0.003), None)
        delta = breakeven_spread_bps(dear, config, 300.0, 0.0, 0.0) - breakeven_spread_bps(
            cheap, config, 300.0, 0.0, 0.0
        )
        assert delta == pytest.approx(16.0)

    def test_the_ake_shape(self):
        """Class-3 token leg on a class-1 bridge: 16 bps dearer than assumed."""
        config = Config()
        assumed = make_route(strategy=Strategy.TRIANGULAR, bridge_symbol="BNB-USDT", gas_usd=0.0)
        real = make_route(strategy=Strategy.TRIANGULAR, bridge_symbol="BNB-USDT", gas_usd=0.0)
        real.adopt_cex_fees((0.003, 0.003), (0.001, 0.001))
        delta = breakeven_spread_bps(real, config, 300.0, 0.0, 0.0) - breakeven_spread_bps(
            assumed, config, 300.0, 0.0, 0.0
        )
        assert delta == pytest.approx(16.0)


class TestTheBridgeIsBoughtBack:
    """A cycle that spends the bridge on chain must repurchase it at the CEX.

    Otherwise the position closes short of bridge and long of settlement,
    and the trade is booked one exchange leg cheaper than a balanced one.
    Every buy-DEX-sell-CEX triangular trade in the 16.8-hour run paid 8 bps
    of exchange fee where the opposite direction paid 16.
    """

    def _view(self, config: Config) -> MarketView:
        pool = make_pool(
            base_symbol="TKN",
            quote_symbol="WETH",
            price_native=0.001,
            price_usd=3.0,
            reserve_base=5_000_000.0,
        )
        route = make_route(
            strategy=Strategy.TRIANGULAR, bridge_symbol="ETH-USDT", pool=pool, gas_usd=0.0
        )
        route.adopt_cex_fees((0.003, 0.003), (0.001, 0.001))
        return MarketView(
            route=route,
            pool=pool.to_pool(),
            token_book=make_book(mid=3.2, size_per_level=50_000.0),
            bridge_book=make_book(mid=3_000.0, size_per_level=5_000.0, symbol="ETH-USDT"),
            bridge_price_usd=3_000.0,
        )

    def test_buy_dex_sell_cex_has_two_exchange_legs(self):
        config = Config()
        trip = execute_taker_cycle(self._view(config), Direction.BUY_DEX_SELL_CEX, 300.0, config)
        legs = [leg["leg"] for leg in trip.legs]
        assert "cex_market_sell_token" in legs
        assert "cex_market_buy_bridge" in legs
        assert not trip.aborted

    def test_each_leg_pays_its_own_market_fee(self):
        config = Config()
        trip = execute_taker_cycle(self._view(config), Direction.BUY_DEX_SELL_CEX, 300.0, config)
        by_leg = {leg["leg"]: leg for leg in trip.legs}
        token = by_leg["cex_market_sell_token"]
        bridge = by_leg["cex_market_buy_bridge"]
        assert token["fee_usd"] / token["usd_in"] == pytest.approx(0.0024 / (1 - 0.0024), rel=1e-6)
        assert bridge["fee_usd"] / bridge["usd_out"] == pytest.approx(0.0008 / (1 + 0.0008), rel=1e-6)

    def test_the_bridge_bought_back_is_what_was_spent(self):
        config = Config()
        trip = execute_taker_cycle(self._view(config), Direction.BUY_DEX_SELL_CEX, 300.0, config)
        by_leg = {leg["leg"]: leg for leg in trip.legs}
        assert by_leg["cex_market_buy_bridge"]["bridge_out"] == pytest.approx(
            by_leg["dex_buy_token"]["bridge_in"]
        )

    def test_the_bridge_is_not_charged_twice(self):
        """Its USD cost is the repurchase, not the repurchase plus its mid value."""
        config = Config()
        view = self._view(config)
        trip = execute_taker_cycle(view, Direction.BUY_DEX_SELL_CEX, 300.0, config)
        by_leg = {leg["leg"]: leg for leg in trip.legs}
        repurchase = by_leg["cex_market_buy_bridge"]["usd_out"]
        assert trip.usd_out == pytest.approx(repurchase, rel=1e-9)  # gas is 0 here
        assert repurchase == pytest.approx(300.0, rel=0.01)

    def test_a_thin_bridge_book_aborts_the_cycle(self):
        config = Config()
        view = self._view(config)
        thin = OrderBook("ETH-USDT", make_book(mid=3_000.0).bids, ())
        view = MarketView(view.route, view.pool, view.token_book, thin, 3_000.0)
        trip = execute_taker_cycle(view, Direction.BUY_DEX_SELL_CEX, 300.0, config)
        assert trip.aborted


class StubKuCoin:
    def __init__(self, tickers: dict, books: dict) -> None:
        self._tickers = tickers
        self._books = books

    async def fetch_tickers(self) -> dict:
        return self._tickers

    async def fetch_orderbooks(self, symbols, depth=100) -> dict:
        return {s: self._books[s] for s in symbols if s in self._books}


class StubDexScreener:
    async def refresh_pools(self, pools) -> dict:
        return {}


class TestTheEngineReadsTheFeeEveryTick:
    def test_a_reclassified_market_is_repriced_mid_run(self):
        config = Config()
        config.runtime.duration_seconds = 0.25
        config.runtime.poll_interval_seconds = 0.1
        route = make_route(pool=make_pool(price_native=2.0, price_usd=2.0))
        tickers = {"TKN-USDT": _ticker("3")}
        engine = SimulationEngine(
            routes=[route],
            kucoin=StubKuCoin(tickers, {"TKN-USDT": make_book(mid=2.0)}),
            dexscreener=StubDexScreener(),
            config=config,
        )
        assert route.cex_fee_source == "assumed"
        asyncio.run(engine.run())
        assert route.cex_taker_fee == pytest.approx(0.003)
        assert route.cex_fee_source == "venue"

    def test_a_ticker_without_a_rate_leaves_the_schedule_alone(self):
        config = Config()
        config.runtime.duration_seconds = 0.25
        config.runtime.poll_interval_seconds = 0.1
        route = make_route(pool=make_pool(price_native=2.0, price_usd=2.0))
        route.adopt_cex_fees((0.002, 0.002), None)
        tickers = {"TKN-USDT": {"buy": "1.99", "sell": "2.01"}}
        engine = SimulationEngine(
            routes=[route],
            kucoin=StubKuCoin(tickers, {"TKN-USDT": make_book(mid=2.0)}),
            dexscreener=StubDexScreener(),
            config=config,
        )
        asyncio.run(engine.run())
        assert route.cex_taker_fee == pytest.approx(0.002)
