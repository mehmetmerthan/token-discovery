"""Engine taker/maker cycle vs the independent reference (ref.py).

At least 1,000 random cases per topology x direction, plus named edge cases
(thin books that run out, a thin bridge book, pools too small for the size,
tiny notionals, notionals equal to the whole visible book).
"""

from __future__ import annotations

import math
import random
import zlib

import pytest

from . import harness as h
from . import ref

N = 1000
N_EDGE = 150
EDGES = ("thin_book", "thin_bridge", "small_pool", "tiny", "exact_book")

# Engine buys an exact bridge quantity by bisection to 1e-9 of the budget;
# everything else is closed form. Tolerances: 1e-6 of notional (1 ppm) and
# a cent-free absolute bound.
PPM_TOL = 1.0
ABS_TOL = 1e-4


@pytest.mark.parametrize("topology", h.TOPOLOGIES)
@pytest.mark.parametrize("direction", h.DIRECTIONS)
def test_taker_cycle_matches_reference(topology, direction):
    rng = random.Random(zlib.crc32(f"{topology}|{direction}".encode()))
    rows = [h.compare(h.generate(rng, topology, direction)) for _ in range(N)]
    for edge in EDGES:
        if edge == "thin_bridge" and topology != "triangular":
            continue
        rows += [h.compare(h.generate(rng, topology, direction, edge)) for _ in range(N_EDGE)]
    disagree = [r for r in rows if r["engine_ok"] != r["ref_ok"]]
    assert not disagree, disagree[:3]
    both = [r for r in rows if r["engine_ok"] and r["ref_ok"]]
    assert len(both) >= 0.5 * N
    assert any(not r["engine_ok"] for r in rows), "edge cases must exercise aborts"
    assert any(r["ref_profit"] > 0 for r in both) and any(r["ref_profit"] < 0 for r in both)
    worst = max(both, key=lambda r: r["ppm_of_notional"])
    assert worst["ppm_of_notional"] <= PPM_TOL, worst
    assert max(r["abs_diff"] for r in both) <= ABS_TOL
    assert max(r["cex_fee_diff"] for r in both) <= ABS_TOL
    assert max(r["gas_diff"] for r in both) == 0.0
    assert all(r["fills_consistent"] for r in both)


@pytest.mark.parametrize("topology", h.TOPOLOGIES)
@pytest.mark.parametrize("side", ("bid", "ask"))
def test_maker_cycle_matches_reference(topology, side):
    """Not used by the shipped config (strategy.taker_only: true)."""
    rng = random.Random(zlib.crc32(f"{topology}|maker|{side}".encode()))
    rows = [h.compare_maker(h.generate(rng, topology, "buy_cex_sell_dex"), side, rng)
            for _ in range(N // 2)]
    rows += [h.compare_maker(h.generate(rng, topology, "buy_cex_sell_dex", "small_pool"), side, rng)
             for _ in range(N_EDGE)]
    assert not [r for r in rows if r["engine_ok"] != r["ref_ok"]]
    both = [r for r in rows if r["engine_ok"] and r["ref_ok"]]
    assert max(r["ppm_of_notional"] for r in both) <= PPM_TOL


# -- building blocks ----------------------------------------------------------


def test_fee_is_rate_times_class_times_kcs():
    from arbsim.config import Config
    from arbsim.exchanges.kucoin import fees_from_ticker
    from arbsim.sim.quoting import venue_fees

    for coef in (1, 2, 3):
        maker, taker = fees_from_ticker({"takerFeeRate": "0.001", "takerCoefficient": str(coef),
                                         "makerFeeRate": "0.001", "makerCoefficient": str(coef)})
        assert taker == pytest.approx(0.001 * coef)
        p = h.generate(random.Random(coef), "triangular", "buy_cex_sell_dex")
        p.taker_coef = coef
        route, view, config = h.engine_objects(p)
        fees = venue_fees(route, Config())
        assert fees.cex_market_fee == pytest.approx(ref.kucoin_taker_fee(0.001, coef))
        assert fees.effective_bridge_market_fee == pytest.approx(
            ref.kucoin_taker_fee(0.001, p.bridge_coef))
    # A ticker without a coefficient is read as class 1 (documented behaviour).
    assert fees_from_ticker({"takerFeeRate": "0.001", "makerFeeRate": "0.001"}) == (0.001, 0.001)


def test_synthetic_reserves_both_parsers():
    from arbsim.core.amm import spot_price
    from arbsim.exchanges.dexscreener import _reconcile_reserves

    rng = random.Random(3)
    for _ in range(2000):
        tvl = math.exp(rng.uniform(math.log(1e3), math.log(1e8)))
        price_usd = math.exp(rng.uniform(math.log(1e-8), math.log(1e4)))
        quote_usd = rng.choice((1.0, math.exp(rng.uniform(math.log(0.1), math.log(1e5)))))
        price_native = price_usd / quote_usd
        conc = rng.choice((1.0, 2.5))
        rb, rq, _model, c, source, _e = _reconcile_reserves(
            1.0, 1.0, price_native, price_usd, tvl, ("v3",), conc)
        eb, eq = ref.synthetic_balanced_reserves(tvl, price_native, price_usd)
        assert (rb, rq) == (pytest.approx(eb, rel=1e-12), pytest.approx(eq, rel=1e-12))
        assert c == conc and source == "synthetic"
        # value of each side is half the TVL
        assert rb * price_usd == pytest.approx(tvl / 2, rel=1e-12)
        assert rq * quote_usd == pytest.approx(tvl / 2, rel=1e-9)
        # chain re-pricing path (slot0 price only) gives the same construction
        pool = h.engine_objects(h.generate(rng, "two_point", "buy_cex_sell_dex"))[0].pool
        new_native = pool.price_native * rng.uniform(0.9, 1.1)
        repriced = pool.repriced(new_native)
        eb2, eq2 = ref.synthetic_balanced_reserves(
            pool.liquidity_usd, new_native, pool.price_usd * new_native / pool.price_native)
        assert repriced.reserve_base == pytest.approx(eb2, rel=1e-12)
        assert repriced.reserve_quote == pytest.approx(eq2, rel=1e-12)
        assert spot_price(repriced.to_pool()) == pytest.approx(new_native, rel=1e-12)


def test_chain_price_decoders():
    from arbsim.exchanges.evm_rpc import price_from_reserves, price_from_sqrt_price_x96

    rng = random.Random(5)
    for _ in range(2000):
        d0, d1 = rng.choice((6, 8, 9, 18)), rng.choice((6, 8, 9, 18))
        r0, r1 = rng.randint(1, 10**30), rng.randint(1, 10**30)
        assert price_from_reserves(r0, r1, d0, d1) == pytest.approx(
            (r1 / 10**d1) / (r0 / 10**d0), rel=1e-12)
        sp = rng.randint(2**60, 2**140)
        mine = (sp / 2**96) ** 2 * 10 ** (d0 - d1)
        assert price_from_sqrt_price_x96(sp, d0, d1) == pytest.approx(mine, rel=1e-9)


def test_gas_conversion():
    from arbsim.core.costs import gas_usd_from_price

    # 0.05 gwei x 150,000 gas x $600 = $0.0045
    assert gas_usd_from_price(0.05e9, 600.0, 150_000) == pytest.approx(0.0045)
    # 1 gwei x 150,000 x $2,500 = $0.375
    assert gas_usd_from_price(1e9, 2500.0, 150_000) == pytest.approx(0.375)


def test_worked_two_point_by_hand():
    """One case computed on paper, to anchor ref.py itself.

    Book: asks 1.00 x 100, 1.01 x 100; pool 10,000 TKN / 10,500 USDT, 0.25%.
    Class 3, KCS: fee 24 bps. Gas $0.10. Buy CEX $150, sell on the pool.
      CEX: 100 @ 1.00 = $100, then $50 / 1.01 = 49.504950 TKN -> 149.504950 TKN
      spend 150 x 1.0024 + 0.10 = $150.46
      pool: x_eff = 149.504950 x 0.9975 = 149.131188
            out = 10,500 x 149.131188 / 10,149.131188 = 154.286... USDT
    """
    from arbsim.core.models import Direction
    from arbsim.sim.execution import execute_taker_cycle

    tokens = 100 + 50 / 1.01
    xe = tokens * 0.9975
    out = 10_500 * xe / (10_000 + xe)
    expected = out - (150 * 1.0024 + 0.10)
    p = h.Params(topology="two_point", direction="buy_cex_sell_dex", token_mid_usd=0.995,
                 token_bids=[(0.99, 1000.0)], token_asks=[(1.00, 100.0), (1.01, 100.0)],
                 taker_rate=0.001, taker_coef=3, maker_rate=0.001, maker_coef=3,
                 pool_kind="v2", pool_fee=0.0025, concentration=1.0,
                 reserve_base=10_000.0, reserve_quote=10_500.0, liquidity_usd=21_000.0,
                 price_native=1.05, price_usd=1.05, gas_usd=0.10, notional=150.0)
    route, view, config = h.engine_objects(p)
    trip = execute_taker_cycle(view, Direction.BUY_CEX_SELL_DEX, 150.0, config)
    assert trip.profit_usd == pytest.approx(expected, abs=1e-9)
    assert h.reference_taker(p).profit == pytest.approx(expected, abs=1e-9)
    assert expected == pytest.approx(3.826, abs=0.001)


def test_observation_concentration_above_one_can_pay_more_than_the_pool_holds():
    """Latent, inactive with the shipped config (filters.concentration_factor
    1.0 in config.yaml): with concentration > 1 the model's output is
    bounded by reserve x concentration, not by the tokens the pool holds."""
    from arbsim.core.amm import Pool, Side, amount_out

    pool = Pool(reserve_base=100.0, reserve_quote=100.0, fee=0.003, concentration=10.0)
    out = amount_out(pool, 10_000.0, Side.BUY_BASE)
    assert out > pool.reserve_base  # 500 tokens out of a pool holding 100
