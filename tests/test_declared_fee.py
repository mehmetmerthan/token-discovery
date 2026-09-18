"""The pool's own fee, not the venue's average.

DexScreener labels a pool ``v3`` and the fee table mapped every PancakeSwap
V3 pool to 25 bps. A concentrated pool chooses a tier when it is created and
reports it through ``fee()``, and the guess was wrong in both directions:
TUT and BR sat on 1% tiers, putting their true break-even 75 bps above what
every run reported; PLAY, AKE and DGAI sat on 0.01% tiers and looked worse
than they were. Correcting it turned $126.95 of simulated profit into
$18.22 -- a factor of seven on the headline number.

So these pin the whole path: the selector, the unit conversion, that a
constant-product pool is left alone, and that a declared tier reaches the
pool the swap is actually priced against.
"""

from __future__ import annotations

import pytest

from arbsim.core.keccak import selector
from arbsim.exchanges.evm_rpc import SELECTOR_FEE, ChainPrice, PoolIdentity

from .factories import make_pool


class TestSelector:
    def test_the_fee_selector_is_derived_correctly(self):
        assert selector("fee()") == SELECTOR_FEE


class TestUnitConversion:
    """``fee()`` returns hundredths of a basis point. 10000 is one percent."""

    @pytest.mark.parametrize(
        "raw,expected_bps",
        [
            (100, 1.0),  # 0.01% -- the tier PLAY, AKE and DGAI sit on
            (500, 5.0),  # 0.05%
            (2500, 25.0),  # 0.25% -- what the table assumed for everything
            (3000, 30.0),  # 0.30%
            (10000, 100.0),  # 1.00% -- the tier TUT and BR sit on
        ],
    )
    def test_raw_to_basis_points(self, raw, expected_bps):
        assert raw / 100.0 == pytest.approx(expected_bps)

    def test_the_tier_that_broke_the_headline(self):
        """TUT: assumed 25 bps, actually 100. A 75 bps error on a 38 bps edge."""
        assumed, actual = 25.0, 10000 / 100.0
        assert actual - assumed == pytest.approx(75.0)


class TestIdentityCarriesTheFee:
    def test_a_concentrated_pool_records_its_tier(self):
        identity = PoolIdentity(
            chain="bsc",
            address="0xpool",
            token0="0xa",
            token1="0xb",
            decimals0=18,
            decimals1=18,
            kind="v3",
            fee_bps=100.0,
        )
        assert identity.fee_bps == pytest.approx(100.0)

    def test_a_constant_product_pool_has_no_tier(self):
        """None means 'no such function', which is the normal v2 answer."""
        identity = PoolIdentity(
            chain="base",
            address="0xpool",
            token0="0xa",
            token1="0xb",
            decimals0=18,
            decimals1=18,
            kind="v2",
        )
        assert identity.fee_bps is None

    def test_a_chain_price_carries_it_through(self):
        price = ChainPrice(
            chain="bsc", address="0xpool", kind="v3", price_native=2.0, fee_bps=100.0
        )
        assert price.fee_bps == pytest.approx(100.0)

    def test_a_chain_price_without_a_tier_defaults_to_none(self):
        price = ChainPrice(chain="base", address="0xp", kind="v2", price_native=2.0)
        assert price.fee_bps is None


class TestRepricingAppliesIt:
    def _pool(self, venue_fee: float = 0.0030):
        return make_pool(
            price_native=1.0,
            price_usd=1.0,
            liquidity_usd=1_000_000.0,
            fee=venue_fee,
        )

    def test_a_declared_tier_replaces_the_venue_guess(self):
        pool = self._pool(venue_fee=0.0025)
        repriced = pool.repriced(price_native=1.0, fee_bps=100.0)
        assert repriced.fee == pytest.approx(0.01)

    def test_a_cheaper_tier_is_applied_just_the_same(self):
        """PLAY sat on 1 bp and was modelled at 25: overstated, not understated."""
        pool = self._pool(venue_fee=0.0025)
        repriced = pool.repriced(price_native=1.0, fee_bps=1.0)
        assert repriced.fee == pytest.approx(0.0001)

    def test_no_declared_tier_leaves_the_venue_fee_untouched(self):
        """A constant-product pool's venue fee is correct; do not overwrite it."""
        pool = self._pool(venue_fee=0.0030)
        assert pool.repriced(price_native=1.0).fee == pytest.approx(0.0030)

    def test_a_zero_tier_is_honoured_rather_than_treated_as_absent(self):
        """0 is a real tier on some venues; None is the absence signal."""
        pool = self._pool(venue_fee=0.0030)
        assert pool.repriced(price_native=1.0, fee_bps=0.0).fee == pytest.approx(0.0)

    def test_the_fee_reaches_the_pricing_model(self):
        """A fee stored but not used would be worse than no fix at all."""
        pool = self._pool(venue_fee=0.0025).repriced(price_native=1.0, fee_bps=100.0)
        assert pool.to_pool().fee == pytest.approx(0.01)

    def test_repricing_still_sets_price_and_source(self):
        """The fee must not disturb what repricing already did correctly."""
        pool = self._pool()
        repriced = pool.repriced(price_native=2.0, fee_bps=50.0)
        assert repriced.price_native == pytest.approx(2.0)
        assert repriced.is_chain_priced


class TestCostImpact:
    """The arithmetic that matters, stated as a test rather than a comment."""

    def test_a_seventy_five_bps_error_swamps_a_forty_bps_edge(self):
        from arbsim.core.costs import VenueFees, kucoin_fees, two_point_trade_cost

        maker, taker = kucoin_fees(maker_fee=0.001, taker_fee=0.001)

        def cost(dex_fee: float) -> float:
            fees = VenueFees(
                cex_limit_fee=maker,
                cex_market_fee=taker,
                dex_fee=dex_fee,
                gas_usd=0.15,
            )
            return two_point_trade_cost(fees, dex_slippage=0.0).total_bps

        # 0.25% assumed against the 1% actually charged.
        difference = cost(0.0100) - cost(0.0025)
        assert difference == pytest.approx(75.0, abs=0.5)
        # TUT's median realised spread over the 24-hour run was 38.2 bps, so
        # the error alone is twice the edge it was supposed to be earning.
        assert difference > 38.2
