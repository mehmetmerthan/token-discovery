"""Independent audit tests: AMM maths, decoders, synthetic depth, gas.

Run:  ./venv/Scripts/python.exe -m pytest -q -o addopts="" -p no:cacheprovider audit2/review/amm-depth-gas/

Every test here is either a proof that the maths holds (passes) or a
reproduction of a defect (marked with 'DEFECT' in its name; it fails on
the current build and the failure message states the effect).
"""
from __future__ import annotations

import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from arbsim.core.amm import (  # noqa: E402
    AmmModel,
    Pool,
    Side,
    amount_in_for_out,
    amount_out,
    apply_swap,
    max_amount_in_for_impact,
    slippage_exact,
    slippage_pdf,
    spot_price,
)
from arbsim.core.costs import (  # noqa: E402
    CHAIN_GAS_USD,
    SWAP_GAS_UNITS,
    gas_for,
    gas_usd_from_price,
)
from arbsim.core.models import DexPool  # noqa: E402
from arbsim.discovery.pools import orient_to_token  # noqa: E402
from arbsim.exchanges.dexscreener import _reconcile_reserves  # noqa: E402
from arbsim.exchanges.evm_rpc import (  # noqa: E402
    TWO_POW_96,
    decode_int,
    decode_slot0,
    price_from_reserves,
    price_from_sqrt_price_x96,
)


# ---------------------------------------------------------------------------
# Constant product identities
# ---------------------------------------------------------------------------

POOLS = [
    Pool(reserve_base=1_000_000.0, reserve_quote=2_000.0, fee=0.0025),
    Pool(reserve_base=18_000_000.0, reserve_quote=300_000.0, fee=0.0001),
    Pool(reserve_base=5.0, reserve_quote=0.0003, fee=0.01),
    Pool(reserve_base=1e9, reserve_quote=1e-3, fee=0.003, concentration=3.0),
]


@pytest.mark.parametrize("pool", POOLS)
@pytest.mark.parametrize("side", [Side.BUY_BASE, Side.SELL_BASE])
@pytest.mark.parametrize("fraction", [1e-6, 1e-3, 0.05, 0.5])
def test_cpmm_out_identity(pool: Pool, side: Side, fraction: float) -> None:
    """out == x * spot * (1 - s_exact) * (1 - fee) to floating precision."""
    reserve_in, reserve_out = pool.reserves_for(side)
    x = reserve_in * fraction
    out = amount_out(pool, x, side)
    spot = reserve_out / reserve_in
    s = slippage_exact(pool, x, side)
    assert out == pytest.approx(x * spot * (1 - s) * (1 - pool.fee), rel=1e-12)
    # invariant on the *effective* reserves: (r_in + x(1-f)) * (r_out - out) == K_eff
    k_before = reserve_in * reserve_out
    k_after = (reserve_in + x * (1 - pool.fee)) * (reserve_out - out)
    assert k_after == pytest.approx(k_before, rel=1e-12)
    # pdf approximation understates exact impact, as documented
    assert slippage_pdf(pool, x, side) >= s * (1 - pool.fee) - 1e-15


@pytest.mark.parametrize("pool", POOLS)
@pytest.mark.parametrize("side", [Side.BUY_BASE, Side.SELL_BASE])
@pytest.mark.parametrize("fraction", [1e-6, 1e-3, 0.05, 0.5, 0.9])
def test_amount_in_for_out_inverts_amount_out(pool, side, fraction) -> None:
    _, reserve_out = pool.reserves_for(side)
    target = reserve_out * fraction
    x = amount_in_for_out(pool, target, side)
    assert amount_out(pool, x, side) == pytest.approx(target, rel=1e-10)


def test_amount_in_for_out_weighted_inverts() -> None:
    pool = Pool(reserve_base=1000.0, reserve_quote=5000.0, fee=0.003,
                model=AmmModel.WEIGHTED, weight_base=0.8, weight_quote=0.2)
    for side in (Side.BUY_BASE, Side.SELL_BASE):
        _, reserve_out = pool.reserves_for(side)
        target = reserve_out * 0.1
        x = amount_in_for_out(pool, target, side)
        assert amount_out(pool, x, side) == pytest.approx(target, rel=1e-10)


@pytest.mark.parametrize("pool", POOLS)
@pytest.mark.parametrize("budget", [0.0005, 0.005, 0.05])
def test_max_amount_in_for_impact_hits_budget_exactly(pool, budget) -> None:
    for side in (Side.BUY_BASE, Side.SELL_BASE):
        x = max_amount_in_for_impact(pool, budget, side)
        assert slippage_exact(pool, x, side) == pytest.approx(budget, rel=1e-12)


def test_apply_swap_compounds_like_a_real_pool() -> None:
    pool = POOLS[0]
    x = 10_000.0
    one_shot = amount_out(pool, 2 * x, Side.SELL_BASE)
    p1, o1 = apply_swap(pool, x, Side.SELL_BASE)
    _, o2 = apply_swap(p1, x, Side.SELL_BASE)
    # two half-trades pay slightly less impact but more than a single one? No:
    # the fee accrues to the pool between them; the sum is within 1 bp and
    # never *more* than the single trade by more than that.
    assert abs((o1 + o2) / one_shot - 1.0) < 1e-4
    # the spot price after the sale is lower
    assert spot_price(p1) < spot_price(pool)


def test_concentration_scales_impact_not_price() -> None:
    plain = Pool(reserve_base=1000.0, reserve_quote=1000.0, fee=0.0)
    conc = Pool(reserve_base=1000.0, reserve_quote=1000.0, fee=0.0, concentration=4.0)
    assert spot_price(plain) == spot_price(conc)
    assert slippage_exact(conc, 10.0, Side.SELL_BASE) < slippage_exact(plain, 10.0, Side.SELL_BASE)
    # x/(r*c + x)
    assert slippage_exact(conc, 10.0, Side.SELL_BASE) == pytest.approx(10.0 / (4000.0 + 10.0))


# ---------------------------------------------------------------------------
# Decoders: sqrtPriceX96, reserves, and the slot0 tick
# ---------------------------------------------------------------------------


def test_sqrt_price_x96_decodes_known_values() -> None:
    # raw price token1/token0 = 4 -> sqrt = 2 -> sqrtPriceX96 = 2 * 2**96
    assert price_from_sqrt_price_x96(2 * TWO_POW_96, 18, 18) == pytest.approx(4.0)
    # decimals undo: dec0=18, dec1=6 -> price * 1e12
    assert price_from_sqrt_price_x96(2 * TWO_POW_96, 18, 6) == pytest.approx(4e12)
    assert price_from_sqrt_price_x96(2 * TWO_POW_96, 6, 18) == pytest.approx(4e-12)
    # a realistic USDC(6)/WETH(18) value: sqrtPriceX96 ~ 1.4e30 -> ~ 3.2e-4 raw*1e12... check
    sq = int(math.sqrt(3.6e-16) * TWO_POW_96)  # raw token1/token0 = 3.6e-16 (WETH per 1e-6 USDC)
    price = price_from_sqrt_price_x96(sq, 6, 18)  # WETH per USDC
    assert price == pytest.approx(3.6e-16 * 1e6 / 1e18 * 1e18 / 1e6 * 1e-12 * 1e12, rel=1e-6)


def test_price_from_reserves_orientation() -> None:
    # 1,000 token0 (18 dec) vs 2,000 token1 (6 dec) -> 2 token1 per token0
    assert price_from_reserves(1000 * 10**18, 2000 * 10**6, 18, 6) == pytest.approx(2.0)


def test_DEFECT_decode_int_negative_tick_from_abi_word() -> None:
    """slot0().tick is an int24 ABI-encoded as a sign-extended 256-bit word.

    ``decode_int(..., bits=24)`` only subtracts 2**24 from a value >= 2**23,
    which is right for a bare 24-bit integer but wrong for the 256-bit word
    the chain returns.  A negative tick decodes to a number near 2**256.
    The tick is discarded by every caller today (``sqrt_price_x96, _ =``),
    so this has no effect on prices; it is a latent defect only.
    """
    tick = -200_000
    word_tick = (1 << 256) + tick  # two's complement in a 256-bit word
    sqrt_word = 5 * TWO_POW_96
    raw = "0x" + f"{sqrt_word:064x}" + f"{word_tick:064x}" + "00" * 32 * 5
    got_sqrt, got_tick = decode_slot0(raw)
    assert got_sqrt == sqrt_word
    assert got_tick == tick, f"tick decoded as {got_tick}, expected {tick}"


# ---------------------------------------------------------------------------
# Synthetic balanced reserves and pool orientation
# ---------------------------------------------------------------------------


def test_reconcile_reserves_synthetic_prices_exactly_and_halves_tvl() -> None:
    # V3-labelled pool: total balances 10M base and 300 quote, quoted at 0.00005
    out = _reconcile_reserves(
        reserve_base=10_000_000.0, reserve_quote=300.0, price_native=0.00005,
        price_usd=0.04, liquidity_usd=600_000.0, labels=("v3",), concentration_factor=1.0,
    )
    assert out is not None
    rb, rq, model, conc, source, err = out
    assert model is AmmModel.CONCENTRATED and source == "synthetic"
    assert rq / rb == pytest.approx(0.00005)
    assert rb * 0.04 == pytest.approx(300_000.0)  # half the TVL in base, valued in USD
    assert rq * (0.04 / 0.00005) == pytest.approx(300_000.0)  # the other half in quote


def test_reconcile_reserves_reported_for_v2_within_tolerance() -> None:
    out = _reconcile_reserves(
        reserve_base=1_000_000.0, reserve_quote=2_000.0, price_native=0.002 * 1.01,
        price_usd=1.0, liquidity_usd=4_000.0, labels=(), concentration_factor=1.0,
    )
    assert out is not None and out[4] == "reported" and out[2] is AmmModel.CPMM


def test_orient_to_token_inverts_consistently() -> None:
    pool = DexPool(
        pair_address="0xabc", chain_id="bsc", dex_id="pancakeswap", labels=("v3",),
        base_symbol="WBNB", base_address="0xB", quote_symbol="TOK", quote_address="0xT",
        price_native=20_000.0, price_usd=800.0, reserve_base=10.0, reserve_quote=200_000.0,
        liquidity_usd=16_000.0, volume_24h_usd=0.0, txns_24h=0, created_at_ms=0,
    )
    flipped = orient_to_token(pool, "0xt")
    assert flipped is not None
    assert flipped.base_symbol == "TOK" and flipped.quote_symbol == "WBNB"
    assert flipped.price_native == pytest.approx(1 / 20_000.0)
    assert flipped.price_usd == pytest.approx(800.0 / 20_000.0)  # $0.04 per TOK
    assert flipped.reserve_base == 200_000.0 and flipped.reserve_quote == 10.0
    assert flipped.reserve_quote / flipped.reserve_base == pytest.approx(flipped.price_native)


def test_repriced_synthetic_keeps_tvl_and_new_price() -> None:
    pool = DexPool(
        pair_address="0xabc", chain_id="bsc", dex_id="pancakeswap", labels=("v3",),
        base_symbol="POP", base_address="0xP", quote_symbol="USDT", quote_address="0xU",
        price_native=0.002, price_usd=0.002, reserve_base=150_000_000.0, reserve_quote=300_000.0,
        liquidity_usd=600_000.0, volume_24h_usd=0.0, txns_24h=0, created_at_ms=0,
        amm_model=AmmModel.CONCENTRATED, reserve_source="synthetic",
    )
    rep = pool.repriced(price_native=0.0021, fee_bps=1.0)
    assert rep.reserve_source == "chain_synthetic"
    assert rep.price_usd == pytest.approx(0.0021)
    assert rep.reserve_quote / rep.reserve_base == pytest.approx(0.0021)
    assert rep.reserve_quote == pytest.approx(300_000.0)  # half the TVL in USDT
    assert rep.fee == pytest.approx(0.0001) and rep.fee_source == "declared"


# ---------------------------------------------------------------------------
# Gas
# ---------------------------------------------------------------------------


def test_gas_usd_from_price_matches_hand_calculation() -> None:
    # 0.05 gwei x 150k gas x BNB $780 = 0.05e9 * 150000 / 1e18 * 780 = $0.00585
    assert gas_usd_from_price(0.05e9, 780.0) == pytest.approx(0.00585, rel=1e-9)
    assert SWAP_GAS_UNITS == 150_000
    assert gas_usd_from_price(0, 780.0) == 0.0


def test_fallback_gas_table_bsc_and_ethereum_are_the_measured_values() -> None:
    assert gas_for("bsc") == pytest.approx(0.006)
    assert gas_for("ethereum") == pytest.approx(0.05)
    assert gas_for("avalanche") == pytest.approx(0.05)  # unmeasured; see chain_check
    assert CHAIN_GAS_USD["tron"] == 1.50
