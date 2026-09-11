"""Tests for the cost model (Eq. 6, 7, 9) and profit accounting (Eq. 8)."""

from __future__ import annotations

import pytest

from arbsim.core.costs import (
    CostLedger,
    VenueFees,
    dex_fee_for,
    from_bps,
    gas_for,
    kucoin_fees,
    to_bps,
    travel_cost,
    triangular_trade_cost,
    two_point_trade_cost,
)
from arbsim.core.profit import (
    RoundTrip,
    annualise,
    minimum_profitable_notional,
    monthly_equivalent,
    profit_from_spread,
    return_on_investment,
)


@pytest.fixture
def paper_fees() -> VenueFees:
    """The fee schedule of the paper's worked example."""
    return VenueFees(
        cex_limit_fee=0.002,
        cex_market_fee=0.001,
        dex_fee=0.002,
        gas_usd=0.0,
    )


class TestUnitConversion:
    def test_round_trip(self):
        assert from_bps(to_bps(0.0123)) == pytest.approx(0.0123)

    def test_known_values(self):
        assert to_bps(0.01) == pytest.approx(100.0)
        assert from_bps(120.0) == pytest.approx(0.012)


class TestKucoinFees:
    def test_kcs_discount_matches_the_paper(self):
        """20/10 bps becomes 16/8 bps with the 20% KCS discount."""
        maker, taker = kucoin_fees(0.002, 0.001)
        assert to_bps(maker) == pytest.approx(16.0)
        assert to_bps(taker) == pytest.approx(8.0)

    def test_no_discount_when_kcs_not_held(self):
        maker, taker = kucoin_fees(0.002, 0.001, holds_kcs=False)
        assert (maker, taker) == (0.002, 0.001)


class TestTradeCost:
    def test_eq6_two_point_excludes_taker_terms(self, paper_fees):
        """A resting limit order pays no taker fee and no slippage."""
        cost = two_point_trade_cost(paper_fees, dex_slippage=0.001)
        assert cost.cex_market_fee_bps == 0.0
        assert cost.cex_slippage_bps == 0.0
        assert cost.total_bps == pytest.approx(20.0 + 20.0 + 10.0)

    def test_eq7_triangular_sums_five_terms_to_65bps(self, paper_fees):
        cost = triangular_trade_cost(
            paper_fees, dex_slippage=0.001, cex_slippage=0.0005
        )
        assert cost.total_bps == pytest.approx(65.0)
        assert cost.cex_limit_fee_bps == pytest.approx(20.0)
        assert cost.cex_market_fee_bps == pytest.approx(10.0)
        assert cost.dex_fee_bps == pytest.approx(20.0)
        assert cost.cex_slippage_bps == pytest.approx(5.0)
        assert cost.dex_slippage_bps == pytest.approx(10.0)

    def test_triangular_always_costs_more_than_two_point(self, paper_fees):
        two_point = two_point_trade_cost(paper_fees, dex_slippage=0.001)
        triangular = triangular_trade_cost(
            paper_fees, dex_slippage=0.001, cex_slippage=0.0005
        )
        assert triangular.total_bps > two_point.total_bps

    def test_stable_conversion_is_added_only_when_requested(self):
        fees = VenueFees(0.0016, 0.0008, 0.003, stable_conversion_fee=0.0001)
        without = two_point_trade_cost(fees, dex_slippage=0.001)
        with_conversion = two_point_trade_cost(
            fees, dex_slippage=0.001, include_stable_conversion=True
        )
        assert with_conversion.total_bps - without.total_bps == pytest.approx(1.0)

    def test_total_usd_includes_fixed_gas(self, paper_fees):
        fees = VenueFees(0.002, 0.001, 0.002, gas_usd=2.5)
        cost = triangular_trade_cost(fees, 0.001, 0.0005)
        assert cost.total_usd(1_000.0) == pytest.approx(65.0 / 10_000 * 1_000 + 2.5)

    def test_breakeven_amortises_gas_over_notional(self):
        """Gas is what makes small trades unviable on expensive chains."""
        fees = VenueFees(0.0016, 0.0008, 0.003, gas_usd=2.50)
        cost = two_point_trade_cost(fees, dex_slippage=0.0)
        small = cost.breakeven_spread_bps(100.0)
        large = cost.breakeven_spread_bps(10_000.0)
        assert small > large
        assert small - cost.total_bps == pytest.approx(250.0)
        assert large - cost.total_bps == pytest.approx(2.5)

    def test_breakeven_is_infinite_for_zero_notional(self, paper_fees):
        cost = two_point_trade_cost(paper_fees, dex_slippage=0.0)
        assert cost.breakeven_spread_bps(0.0) == float("inf")

    def test_as_dict_is_serialisable(self, paper_fees):
        cost = triangular_trade_cost(paper_fees, 0.001, 0.0005)
        assert cost.as_dict()["total_bps"] == pytest.approx(65.0)


class TestTravelCost:
    def test_eq9_sums_withdrawal_and_wrapping(self):
        cost = travel_cost(
            rotated_usd=10_000.0,
            withdrawal_fee_usd=5.0,
            wrapping_fee_rate=0.0025,
            wrapping_fixed_usd=0.5,
        )
        assert cost.withdrawal_usd == pytest.approx(5.0)
        assert cost.wrapping_usd == pytest.approx(25.5)
        assert cost.total_usd == pytest.approx(30.5)

    def test_economies_of_scale_in_rotation(self):
        """The paper's dD6K beat dMFP by rotating larger amounts less often.

        Fixed fees dominate small rotations, so cost per dollar moved falls
        as the rotation size grows.
        """
        small = travel_cost(1_000.0, withdrawal_fee_usd=5.0)
        large = travel_cost(20_000.0, withdrawal_fee_usd=5.0)
        assert large.as_bps_of(20_000.0) < small.as_bps_of(1_000.0)

    def test_rejects_negative_notional(self):
        with pytest.raises(ValueError):
            travel_cost(-1.0, 1.0)


class TestProfitEq8:
    def test_reproduces_the_worked_example(self, paper_fees):
        """rho 120 bps, cost 65 bps, 797.6 notional -> ~4.39 USDT."""
        cost = triangular_trade_cost(paper_fees, 0.001, 0.0005)
        profit = profit_from_spread(120.0, cost, notional_usd=797.6)
        assert profit.realised_spread_bps == pytest.approx(55.0)
        assert profit.profit_usd == pytest.approx(4.3868, abs=1e-3)
        assert profit.is_profitable

    def test_drift_erodes_the_realised_spread(self, paper_fees):
        """Price drift between quote and execution is a real cost."""
        cost = triangular_trade_cost(paper_fees, 0.001, 0.0005)
        clean = profit_from_spread(120.0, cost, 1_000.0)
        drifted = profit_from_spread(
            120.0, cost, 1_000.0, dex_drift_bps=30.0, cex_drift_bps=20.0
        )
        assert drifted.realised_spread_bps == pytest.approx(5.0)
        assert drifted.profit_usd < clean.profit_usd

    def test_drift_can_turn_a_trade_unprofitable(self, paper_fees):
        cost = triangular_trade_cost(paper_fees, 0.001, 0.0005)
        profit = profit_from_spread(120.0, cost, 1_000.0, dex_drift_bps=80.0)
        assert not profit.is_profitable

    def test_gas_reduces_the_net_spread(self):
        fees = VenueFees(0.0016, 0.0008, 0.003, gas_usd=2.0)
        cost = two_point_trade_cost(fees, dex_slippage=0.001)
        profit = profit_from_spread(120.0, cost, 1_000.0)
        assert profit.net_spread_bps < profit.realised_spread_bps
        assert profit.net_spread_bps == pytest.approx(
            profit.realised_spread_bps - 20.0
        )

    def test_net_spread_is_zero_for_zero_notional(self, paper_fees):
        cost = two_point_trade_cost(paper_fees, 0.0)
        assert profit_from_spread(120.0, cost, 0.0).net_spread_bps == 0.0


class TestMinimumNotional:
    def test_solves_for_the_gas_breakeven_size(self):
        fees = VenueFees(0.0016, 0.0008, 0.003, gas_usd=2.50)
        cost = two_point_trade_cost(fees, dex_slippage=0.0)
        minimum = minimum_profitable_notional(120.0, cost)
        # margin = 120 - (16 + 30) = 74 bps; 2.50 / 0.0074
        assert minimum == pytest.approx(2.50 / 0.0074, rel=1e-9)
        assert profit_from_spread(120.0, cost, minimum).profit_usd == pytest.approx(
            0.0, abs=1e-9
        )

    def test_infinite_when_spread_does_not_cover_variable_costs(self):
        fees = VenueFees(0.0016, 0.0008, 0.003, gas_usd=2.50)
        cost = two_point_trade_cost(fees, dex_slippage=0.0)
        assert minimum_profitable_notional(10.0, cost) == float("inf")

    def test_zero_when_there_is_no_gas(self, paper_fees):
        cost = two_point_trade_cost(paper_fees, dex_slippage=0.0)
        assert minimum_profitable_notional(120.0, cost) == 0.0


class TestRoundTrip:
    def test_accumulates_cash_flows(self):
        trip = RoundTrip(label="x", notional_usd=1_000.0)
        trip.spend(1_000.0, "buy")
        trip.receive(1_010.0, "sell")
        assert trip.profit_usd == pytest.approx(10.0)
        assert trip.realised_spread_bps == pytest.approx(100.0)
        assert trip.is_profitable

    def test_losing_trip_is_reported_as_such(self):
        trip = RoundTrip(notional_usd=1_000.0)
        trip.spend(1_000.0, "buy")
        trip.receive(990.0, "sell")
        assert not trip.is_profitable
        assert trip.realised_spread_bps == pytest.approx(-100.0)

    def test_abort_marks_and_returns_self(self):
        trip = RoundTrip().abort("no depth")
        assert trip.aborted
        assert trip.aborted_reason == "no depth"

    def test_zero_notional_gives_zero_spread(self):
        trip = RoundTrip()
        trip.receive(5.0, "gift")
        assert trip.realised_spread_bps == 0.0

    def test_legs_are_recorded_in_order(self):
        trip = RoundTrip()
        trip.spend(1.0, "a")
        trip.receive(2.0, "b")
        assert [leg["leg"] for leg in trip.legs] == ["a", "b"]


class TestCostLedger:
    def test_totals_partition_correctly(self):
        ledger = CostLedger(
            cex_fees_usd=1.0,
            dex_fees_usd=2.0,
            cex_slippage_usd=0.5,
            dex_slippage_usd=0.25,
        )
        ledger.add_gas("base", 0.02)
        ledger.add_travel(travel_cost(1_000.0, 5.0, 0.0025))
        assert ledger.trading_costs_usd == pytest.approx(3.75)
        assert ledger.travel_costs_usd == pytest.approx(7.5)
        assert ledger.total_usd == pytest.approx(3.75 + 0.02 + 7.5)

    def test_merge_is_additive(self):
        first = CostLedger(cex_fees_usd=1.0)
        first.add_gas("base", 0.1)
        second = CostLedger(dex_fees_usd=2.0)
        second.add_gas("base", 0.2)
        second.add_gas("bsc", 0.3)
        first.merge(second)
        assert first.cex_fees_usd == pytest.approx(1.0)
        assert first.dex_fees_usd == pytest.approx(2.0)
        assert first.per_chain_gas_usd["base"] == pytest.approx(0.3)
        assert first.per_chain_gas_usd["bsc"] == pytest.approx(0.3)

    def test_travel_counts_are_tracked(self):
        ledger = CostLedger()
        ledger.add_travel(travel_cost(100.0, 1.0))
        ledger.add_travel(travel_cost(100.0, 1.0, wrapping_fixed_usd=0.5))
        assert ledger.withdrawal_count == 2
        assert ledger.wrapping_count == 1


class TestReferenceTables:
    def test_version_label_selects_the_right_fee(self):
        assert dex_fee_for("pancakeswap", ["v2"]) == pytest.approx(0.0025)
        assert dex_fee_for("uniswap", ["v2"]) == pytest.approx(0.0030)

    def test_unknown_dex_falls_back_to_the_conservative_default(self):
        assert dex_fee_for("some-new-amm", []) == pytest.approx(0.0030)

    def test_gas_lookup_and_override(self):
        assert gas_for("ethereum") > gas_for("base")
        assert gas_for("ethereum", {"ethereum": 0.01}) == pytest.approx(0.01)

    def test_unknown_chain_uses_the_default_gas(self):
        assert gas_for("nonexistent-chain") == pytest.approx(0.50)


class TestReturns:
    def test_roi(self):
        assert return_on_investment(250.0, 1_000.0) == pytest.approx(0.25)
        assert return_on_investment(1.0, 0.0) == 0.0

    def test_monthly_equivalent_matches_the_papers_reporting(self):
        """dMFP earned 24.91% over 35 days; scaled to 30 days that is ~21.4%."""
        assert monthly_equivalent(0.2491, 35.0) == pytest.approx(0.2135, abs=1e-3)

    def test_annualise_is_linear_not_compounded(self):
        assert annualise(0.10, 30.0) == pytest.approx(0.10 * 365 / 30)

    def test_zero_period_returns_zero(self):
        assert annualise(0.5, 0.0) == 0.0
        assert monthly_equivalent(0.5, 0.0) == 0.0
