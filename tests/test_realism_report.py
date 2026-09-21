"""One run says what each audit finding was worth, and labels stay honest.

Every trade carries what it would have booked under the assumptions the
audit removed -- the flat class-A fee schedule above all -- so a run can
be read against the runs before it without a second run. And a pool
reached from its quote side keeps saying where its reserves came from.
"""

from __future__ import annotations

import time

import pytest

from arbsim.config import Config
from arbsim.core.amm import AmmModel
from arbsim.core.models import Direction
from arbsim.discovery.pools import orient_to_token
from arbsim.report.aggregate import summarise
from arbsim.report.render import render_summary
from arbsim.sim.bot import RouteBot
from arbsim.sim.engine import SimulationResult
from arbsim.sim.execution import MarketView, execute_taker_cycle

from .factories import make_book, make_pool, make_route


class TestOrientationKeepsTheLabels:
    def test_an_inverted_pool_keeps_its_reserve_and_fee_source(self):
        pool = make_pool(
            base_symbol="WETH", quote_symbol="TKN",
            base_address="0xquote", quote_address="0xbase",
            amm_model=AmmModel.CONCENTRATED, reserve_source="synthetic",
        )
        pool.reserve_error = 0.37
        pool.fee_source = "declared"
        oriented = orient_to_token(pool, "0xbase")
        assert oriented is not None and oriented.base_address == "0xbase"
        assert oriented.reserve_source == "synthetic"
        assert oriented.reserve_error == pytest.approx(0.37)
        assert oriented.fee_source == "declared"


def _taker_trip(route, config, pool_price=1.90):
    pool = make_pool(price_native=pool_price, price_usd=pool_price, reserve_base=50_000_000.0)
    view = MarketView(
        route=route, pool=pool.to_pool(), token_book=make_book(mid=2.0, size_per_level=50_000.0),
        bridge_book=None, bridge_price_usd=1.0,
    )
    return execute_taker_cycle(view, Direction.BUY_DEX_SELL_CEX, 250.0, config)


class TestTheCounterfactual:
    def test_flat_fee_profit_restores_the_pre_audit_number(self):
        config = Config()
        route = make_route(gas_usd=0.0)
        route.adopt_cex_fees((0.003, 0.003), None)  # class 3: 24 bps after KCS
        bot = RouteBot(route, config)
        trip = _taker_trip(route, config)
        story = bot._counterfactual(trip)
        # The figures are rounded to the cent's hundredth in the record.
        assert story["cex_fees_paid_usd"] == pytest.approx(story["cex_fees_flat_usd"] * 3.0, abs=1e-5)
        assert story["flat_fee_profit_usd"] == pytest.approx(
            trip.profit_usd + story["cex_fees_paid_usd"] - story["cex_fees_flat_usd"], abs=1e-5
        )
        assert story["flat_fee_profit_usd"] > trip.profit_usd

    def test_a_class_a_market_has_no_fee_gap(self):
        config = Config()
        route = make_route(gas_usd=0.0)
        bot = RouteBot(route, config)
        trip = _taker_trip(route, config)
        story = bot._counterfactual(trip)
        assert story["flat_fee_profit_usd"] == pytest.approx(trip.profit_usd, abs=1e-5)

    def test_the_impact_and_drift_legs_are_read(self):
        config = Config()
        route = make_route(gas_usd=0.0)
        bot = RouteBot(route, config)
        trip = _taker_trip(route, config)
        trip.legs.append({"leg": "own impact", "bps": -3.0})
        trip.legs.append({"leg": "execution drift", "bps": 2.0, "usd": 0.05, "capped_usd": 0.4})
        story = bot._counterfactual(trip)
        assert story["own_impact_bps"] == pytest.approx(-3.0)
        assert story["own_impact_cost_usd"] == pytest.approx(250.0 * 3.0 / 10_000.0)
        assert story["drift_usd"] == pytest.approx(0.05)
        assert story["drift_capped_usd"] == pytest.approx(0.4)

    def test_a_settled_record_carries_it_to_the_file(self):
        config = Config()
        route = make_route(gas_usd=0.0)
        route.adopt_cex_fees((0.003, 0.003), None)
        bot = RouteBot(route, config)
        trip = _taker_trip(route, config)
        record = bot._settle(
            trip, style="taker", side=Direction.BUY_DEX_SELL_CEX.value,
            reference=1.9, bridge_price_usd=1.0, spread_bps=50.0, now=time.time(),
        )
        assert record is not None
        row = record.as_dict()
        assert row["flat_fee_profit_usd"] > row["profit_usd"]
        assert "counterfactual" in row


class TestTheReportShowsIt:
    def test_the_realism_section_is_rendered_for_traded_tokens(self):
        config = Config()
        route = make_route(gas_usd=0.0)
        route.adopt_cex_fees((0.003, 0.003), None)
        bot = RouteBot(route, config)
        trip = _taker_trip(route, config)
        bot._settle(
            trip, style="taker", side=Direction.BUY_DEX_SELL_CEX.value,
            reference=1.9, bridge_price_usd=1.0, spread_bps=50.0, now=time.time(),
        )
        result = SimulationResult(bots={route.route_id: bot}, started_at=0.0, ended_at=3600.0)
        summary = summarise(result, config)
        text = render_summary(summary)
        assert "REALISM ADJUSTMENTS" in text
        assert "FLAT-FEE$" in text
        token = summary.tokens[0]
        assert token.flat_fee_profit_usd > token.profit_usd
