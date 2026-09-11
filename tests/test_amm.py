"""Tests for the AMM conservation functions."""

from __future__ import annotations

import math

import pytest

from arbsim.core.amm import (
    AmmModel,
    Pool,
    Side,
    amount_in_for_out,
    amount_out,
    apply_swap,
    max_amount_in_for_impact,
    opposite,
    price_after_sequence,
    price_after_swap,
    slippage_exact,
    slippage_pdf,
    spot_price,
    spot_price_for,
)


@pytest.fixture
def pool() -> Pool:
    """The paper's Fig. 1 pool: 750,000 USDT against 10 BTC."""
    return Pool(reserve_base=10.0, reserve_quote=750_000.0, fee=0.003)


class TestPoolValidation:
    @pytest.mark.parametrize(
        "kwargs",
        [
            {"reserve_base": 0.0, "reserve_quote": 1.0},
            {"reserve_base": 1.0, "reserve_quote": 0.0},
            {"reserve_base": -1.0, "reserve_quote": 1.0},
        ],
    )
    def test_rejects_non_positive_reserves(self, kwargs):
        with pytest.raises(ValueError, match="reserves must be positive"):
            Pool(**kwargs)

    @pytest.mark.parametrize("fee", [-0.1, 1.0, 1.5])
    def test_rejects_invalid_fee(self, fee):
        with pytest.raises(ValueError, match="fee must be in"):
            Pool(reserve_base=1.0, reserve_quote=1.0, fee=fee)

    def test_rejects_non_positive_weights(self):
        with pytest.raises(ValueError, match="weights must be positive"):
            Pool(reserve_base=1.0, reserve_quote=1.0, weight_base=0.0)

    def test_rejects_non_positive_concentration(self):
        with pytest.raises(ValueError, match="concentration must be positive"):
            Pool(reserve_base=1.0, reserve_quote=1.0, concentration=0.0)


class TestSpotPrice:
    def test_eq2_constant_product(self, pool):
        assert spot_price(pool) == pytest.approx(75_000.0)

    def test_direction_aware_price_is_reciprocal(self, pool):
        assert spot_price_for(pool, Side.SELL_BASE) == pytest.approx(75_000.0)
        assert spot_price_for(pool, Side.BUY_BASE) == pytest.approx(1 / 75_000.0)

    def test_weighted_pool_price_accounts_for_weights(self):
        """An 80/20 pool prices differently from its raw reserve ratio."""
        weighted = Pool(
            reserve_base=10.0,
            reserve_quote=750_000.0,
            model=AmmModel.WEIGHTED,
            weight_base=0.8,
            weight_quote=0.2,
        )
        # (r_q / w_q) / (r_b / w_b) = (750000/0.2) / (10/0.8)
        assert spot_price(weighted) == pytest.approx(300_000.0)

    def test_invariant_matches_conservation_function(self, pool):
        assert pool.invariant == pytest.approx(7_500_000.0)


class TestSlippage:
    def test_eq3_is_ratio_of_input_to_reserve(self, pool):
        assert slippage_pdf(pool, 1.0, Side.SELL_BASE) == pytest.approx(0.1)
        assert slippage_pdf(pool, 75_000.0, Side.BUY_BASE) == pytest.approx(0.1)

    def test_exact_slippage_never_exceeds_the_approximation(self, pool):
        """Eq. (3) understates the cost, so exact <= approximate always."""
        for amount in [0.001, 0.01, 0.1, 1.0, 5.0, 50.0]:
            approximate = slippage_pdf(pool, amount, Side.SELL_BASE)
            exact = slippage_exact(pool, amount, Side.SELL_BASE)
            assert exact <= approximate + 1e-12

    def test_approximations_converge_for_small_trades(self):
        zero_fee = Pool(reserve_base=10.0, reserve_quote=750_000.0, fee=0.0)
        tiny = 1e-7
        approximate = slippage_pdf(zero_fee, tiny, Side.SELL_BASE)
        exact = slippage_exact(zero_fee, tiny, Side.SELL_BASE)
        assert exact == pytest.approx(approximate, rel=1e-6)

    def test_slippage_is_monotone_in_size(self, pool):
        previous = -1.0
        for amount in [0.1, 0.5, 1.0, 2.0, 4.0]:
            current = slippage_exact(pool, amount, Side.SELL_BASE)
            assert current > previous
            previous = current

    def test_zero_input_has_zero_slippage(self, pool):
        assert slippage_exact(pool, 0.0, Side.SELL_BASE) == 0.0

    def test_rejects_negative_and_infinite_input(self, pool):
        with pytest.raises(ValueError, match="non-negative"):
            slippage_exact(pool, -1.0, Side.SELL_BASE)
        with pytest.raises(ValueError, match="finite"):
            amount_out(pool, math.inf, Side.SELL_BASE)


class TestAmountOut:
    def test_matches_uniswap_v2_closed_form(self, pool):
        amount_in = 1.0
        after_fee = amount_in * (1 - pool.fee)
        expected = (
            pool.reserve_quote * after_fee / (pool.reserve_base + after_fee)
        )
        assert amount_out(pool, amount_in, Side.SELL_BASE) == pytest.approx(expected)

    def test_output_identity_holds_exactly(self, pool):
        """out = x * spot * (1 - s) * (1 - f) -- the basis of Eq. (34)."""
        for amount in [0.001, 0.05, 1.0, 3.0]:
            received = amount_out(pool, amount, Side.SELL_BASE)
            identity = (
                amount
                * spot_price(pool)
                * (1 - slippage_exact(pool, amount, Side.SELL_BASE))
                * (1 - pool.fee)
            )
            assert received == pytest.approx(identity, rel=1e-12)

    def test_output_identity_holds_for_buy_side(self, pool):
        for amount in [10.0, 5_000.0, 75_000.0]:
            received = amount_out(pool, amount, Side.BUY_BASE)
            identity = (
                amount
                * spot_price_for(pool, Side.BUY_BASE)
                * (1 - slippage_exact(pool, amount, Side.BUY_BASE))
                * (1 - pool.fee)
            )
            assert received == pytest.approx(identity, rel=1e-12)

    def test_output_is_always_below_the_marginal_rate(self, pool):
        amount = 2.0
        assert amount_out(pool, amount, Side.SELL_BASE) < amount * spot_price(pool)

    def test_output_never_drains_the_reserve(self, pool):
        enormous = pool.reserve_base * 1e9
        assert amount_out(pool, enormous, Side.SELL_BASE) < pool.reserve_quote

    def test_zero_in_zero_out(self, pool):
        assert amount_out(pool, 0.0, Side.SELL_BASE) == 0.0

    def test_weighted_pool_reduces_to_cpmm_at_equal_weights(self, pool):
        weighted = Pool(
            reserve_base=pool.reserve_base,
            reserve_quote=pool.reserve_quote,
            fee=pool.fee,
            model=AmmModel.WEIGHTED,
            weight_base=0.5,
            weight_quote=0.5,
        )
        assert amount_out(weighted, 1.0, Side.SELL_BASE) == pytest.approx(
            amount_out(pool, 1.0, Side.SELL_BASE)
        )

    def test_weighted_pool_identity_holds(self):
        """The Balancer path must satisfy the same output identity."""
        weighted = Pool(
            reserve_base=1_000.0,
            reserve_quote=40_000.0,
            fee=0.003,
            model=AmmModel.WEIGHTED,
            weight_base=0.8,
            weight_quote=0.2,
        )
        amount = 5.0
        received = amount_out(weighted, amount, Side.SELL_BASE)
        identity = (
            amount
            * spot_price(weighted)
            * (1 - slippage_exact(weighted, amount, Side.SELL_BASE))
            * (1 - weighted.fee)
        )
        assert received == pytest.approx(identity, rel=1e-10)


class TestAmountInForOut:
    @pytest.mark.parametrize("amount", [0.01, 0.5, 2.0])
    def test_round_trips_with_amount_out(self, pool, amount):
        received = amount_out(pool, amount, Side.SELL_BASE)
        assert amount_in_for_out(pool, received, Side.SELL_BASE) == pytest.approx(
            amount, rel=1e-9
        )

    def test_round_trips_on_weighted_pools(self):
        weighted = Pool(
            reserve_base=1_000.0,
            reserve_quote=40_000.0,
            fee=0.003,
            model=AmmModel.WEIGHTED,
            weight_base=0.8,
            weight_quote=0.2,
        )
        received = amount_out(weighted, 5.0, Side.SELL_BASE)
        assert amount_in_for_out(weighted, received, Side.SELL_BASE) == pytest.approx(
            5.0, rel=1e-9
        )

    def test_rejects_draining_the_pool(self, pool):
        with pytest.raises(ValueError, match="cannot withdraw"):
            amount_in_for_out(pool, pool.reserve_quote, Side.SELL_BASE)

    def test_zero_out_needs_zero_in(self, pool):
        assert amount_in_for_out(pool, 0.0, Side.SELL_BASE) == 0.0


class TestApplySwap:
    def test_invariant_grows_by_the_fee(self, pool):
        """K must never fall: the fee accrues to the pool."""
        updated, _ = apply_swap(pool, 1.0, Side.SELL_BASE)
        assert updated.invariant >= pool.invariant

    def test_zero_fee_pool_preserves_the_invariant(self):
        zero_fee = Pool(reserve_base=10.0, reserve_quote=750_000.0, fee=0.0)
        updated, _ = apply_swap(zero_fee, 1.0, Side.SELL_BASE)
        assert updated.invariant == pytest.approx(zero_fee.invariant, rel=1e-12)

    def test_selling_base_lowers_the_price(self, pool):
        assert price_after_swap(pool, 1.0, Side.SELL_BASE) < spot_price(pool)

    def test_buying_base_raises_the_price(self, pool):
        assert price_after_swap(pool, 75_000.0, Side.BUY_BASE) > spot_price(pool)

    def test_reserves_move_by_gross_input(self, pool):
        updated, received = apply_swap(pool, 1.0, Side.SELL_BASE)
        assert updated.reserve_base == pytest.approx(pool.reserve_base + 1.0)
        assert updated.reserve_quote == pytest.approx(
            pool.reserve_quote - received
        )

    def test_splitting_a_swap_is_worse_once_a_fee_applies(self, pool):
        """Two half swaps yield less than one whole swap of the same size.

        The fee is charged on each input, and the second half trades against
        reserves the first half already moved, so splitting strictly loses.
        """
        single = amount_out(pool, 2.0, Side.SELL_BASE)
        stepped, first = apply_swap(pool, 1.0, Side.SELL_BASE)
        _, second = apply_swap(stepped, 1.0, Side.SELL_BASE)
        assert first + second < single

    def test_splitting_is_neutral_without_a_fee(self):
        """With no fee the constant product makes splitting exactly neutral."""
        zero_fee = Pool(reserve_base=10.0, reserve_quote=750_000.0, fee=0.0)
        single = amount_out(zero_fee, 2.0, Side.SELL_BASE)
        stepped, first = apply_swap(zero_fee, 1.0, Side.SELL_BASE)
        _, second = apply_swap(stepped, 1.0, Side.SELL_BASE)
        assert first + second == pytest.approx(single, rel=1e-12)


class TestTransactionOrdering:
    """Section 2.3 and Table 1: sequence changes the resulting price."""

    @pytest.fixture
    def mempool_pool(self) -> Pool:
        return Pool(reserve_base=10.0, reserve_quote=750_000.0, fee=0.0)

    def test_eq12_matches_closed_form_for_a_base_trade(self, mempool_pool):
        """Eq. (12): after a base-side trade, price = (r1+x1)^2 / (r1*r2)."""
        amount = 1.0
        # Read in quote-per-base, the closed form is (r1*r2)/(r1+x1)^2 with
        # r1 the base reserve: the price falls as base enters the pool.
        expected = (mempool_pool.reserve_base * mempool_pool.reserve_quote) / (
            (mempool_pool.reserve_base + amount) ** 2
        )
        assert price_after_swap(
            mempool_pool, amount, Side.SELL_BASE
        ) == pytest.approx(expected, rel=1e-12)

    def test_eq18_matches_closed_form_for_a_quote_trade(self, mempool_pool):
        """Eq. (18): after a quote-side trade, price = (r2+x2)^2 / (r1*r2)."""
        amount = 75_000.0
        expected = ((mempool_pool.reserve_quote + amount) ** 2) / (
            mempool_pool.reserve_base * mempool_pool.reserve_quote
        )
        assert price_after_swap(
            mempool_pool, amount, Side.BUY_BASE
        ) == pytest.approx(expected, rel=1e-12)

    def test_fair_and_fee_ordering_diverge(self, mempool_pool):
        """Table 1: the same two trades give two different prices."""
        base_trade = 0.1 * mempool_pool.reserve_base
        quote_trade = 0.1 * mempool_pool.reserve_quote
        fair = price_after_sequence(
            mempool_pool,
            [(base_trade, Side.SELL_BASE), (quote_trade, Side.BUY_BASE)],
        )
        fee_ordered = price_after_sequence(
            mempool_pool,
            [(quote_trade, Side.BUY_BASE), (base_trade, Side.SELL_BASE)],
        )
        assert fair != pytest.approx(fee_ordered, rel=1e-6)

    def test_divergence_grows_with_volume(self, mempool_pool):
        """Fig. 1: ordering barely matters for small trades, a lot for large."""
        divergences = []
        for fraction in [0.01, 0.05, 0.10]:
            base_trade = fraction * mempool_pool.reserve_base
            quote_trade = fraction * mempool_pool.reserve_quote
            fair = price_after_sequence(
                mempool_pool,
                [(base_trade, Side.SELL_BASE), (quote_trade, Side.BUY_BASE)],
            )
            fee_ordered = price_after_sequence(
                mempool_pool,
                [(quote_trade, Side.BUY_BASE), (base_trade, Side.SELL_BASE)],
            )
            divergences.append(abs(fair / fee_ordered - 1.0))
        assert divergences == sorted(divergences)
        assert divergences[0] < 0.005
        assert 0.03 < divergences[-1] < 0.05

    def test_divergence_matches_published_magnitude(self, mempool_pool):
        """Fig. 1 tops out near 3.6% at 10% of reserves."""
        base_trade = 0.1 * mempool_pool.reserve_base
        quote_trade = 0.1 * mempool_pool.reserve_quote
        fair = price_after_sequence(
            mempool_pool,
            [(base_trade, Side.SELL_BASE), (quote_trade, Side.BUY_BASE)],
        )
        fee_ordered = price_after_sequence(
            mempool_pool,
            [(quote_trade, Side.BUY_BASE), (base_trade, Side.SELL_BASE)],
        )
        assert abs(fair / fee_ordered - 1.0) * 100 == pytest.approx(3.6, abs=0.2)


class TestDepthCaps:
    def test_impact_cap_is_respected(self, pool):
        for budget in [0.0005, 0.005, 0.05]:
            amount = max_amount_in_for_impact(pool, budget, Side.SELL_BASE)
            assert slippage_exact(pool, amount, Side.SELL_BASE) == pytest.approx(
                budget, rel=1e-6
            )

    def test_impact_cap_on_weighted_pool(self):
        weighted = Pool(
            reserve_base=1_000.0,
            reserve_quote=40_000.0,
            fee=0.003,
            model=AmmModel.WEIGHTED,
            weight_base=0.8,
            weight_quote=0.2,
        )
        amount = max_amount_in_for_impact(weighted, 0.01, Side.SELL_BASE)
        assert slippage_exact(weighted, amount, Side.SELL_BASE) == pytest.approx(
            0.01, rel=1e-4
        )

    @pytest.mark.parametrize("budget", [0.0, 1.0, -0.5])
    def test_rejects_invalid_budget(self, pool, budget):
        with pytest.raises(ValueError, match="max_slippage"):
            max_amount_in_for_impact(pool, budget, Side.SELL_BASE)

    def test_deeper_pool_allows_larger_trade(self):
        shallow = Pool(reserve_base=10.0, reserve_quote=750_000.0)
        deep = Pool(reserve_base=100.0, reserve_quote=7_500_000.0)
        assert max_amount_in_for_impact(
            deep, 0.005, Side.SELL_BASE
        ) > max_amount_in_for_impact(shallow, 0.005, Side.SELL_BASE)


class TestConcentration:
    def test_concentration_deepens_effective_reserves(self):
        base = Pool(reserve_base=10.0, reserve_quote=750_000.0)
        concentrated = Pool(
            reserve_base=10.0, reserve_quote=750_000.0, concentration=5.0
        )
        assert slippage_exact(concentrated, 1.0, Side.SELL_BASE) < slippage_exact(
            base, 1.0, Side.SELL_BASE
        )

    def test_concentration_does_not_move_the_spot_price(self):
        """Depth scaling must never change what the pool is quoting."""
        concentrated = Pool(
            reserve_base=10.0, reserve_quote=750_000.0, concentration=5.0
        )
        assert spot_price(concentrated) == pytest.approx(75_000.0)


def test_opposite_flips_the_side():
    assert opposite(Side.BUY_BASE) is Side.SELL_BASE
    assert opposite(Side.SELL_BASE) is Side.BUY_BASE
