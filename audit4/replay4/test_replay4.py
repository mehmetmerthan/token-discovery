"""Hand-calculated tests for the audit4 replay.

    venv/Scripts/python.exe -m pytest audit4/replay4 -q -o addopts=""
"""

import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from market import Costs, Pool, best_size, marginal_edge, price_buy_cex, price_buy_dex, walk, walk_limit  # noqa: E402
from data import Row  # noqa: E402
from sim import BookMemory, RouteSim, Variant  # noqa: E402


def approx(a, b, rel=1e-9, abs_=1e-9):
    return a == pytest.approx(b, rel=rel, abs=abs_)


# ---------------------------------------------------------------- market ---

def test_walk_and_limit():
    asks = [(1.0, 5.0), (1.01, 5.0), (1.03, 100.0)]
    f, v, w = walk(asks, 7.0)
    assert f == 7.0 and approx(v, 5 * 1.0 + 2 * 1.01) and w == 1.01
    f, v, w, taken = walk_limit(asks, 20.0, 1.02, "buy")
    assert f == 10.0 and approx(v, 5 + 5 * 1.01) and taken == [(1.0, 5.0), (1.01, 5.0)]
    bids = [(0.99, 3.0), (0.98, 3.0)]
    f, v, w, taken = walk_limit(bids, 5.0, 0.985, "sell")
    assert f == 3.0 and approx(v, 2.97)


def test_pool_constant_product_by_hand():
    p = Pool(1000.0, 2000.0, 0.003)
    assert p.price == 2.0
    out = p.sell_base(10.0)
    e = 10 * 0.997
    assert approx(out, 2000 * e / (1000 + e))
    q_in = p.buy_base_for_out(10.0)
    assert approx(q_in, 2000 * 10 / (990 * 0.997))
    assert approx(p.buy_base_with(q_in), 10.0, rel=1e-12)
    after = p.after_sell_base(10.0)
    assert approx(after.rb * after.rq, (1000 + 10) * (2000 - out))
    s = p.shifted(math.log(1.01))
    assert approx(s.price, 2.02) and approx(s.rb * s.rq, 2e6)


def test_buy_cex_two_point_by_hand():
    asks = [(1.0, 100.0)]
    pool = Pool(10_000.0, 10_200.0, 0.003)
    c = Costs(cex_fee=0.001, gas_usd=0.01, conv=0.0001)
    leg = price_buy_cex(asks, pool, c, 10.0)
    cost = 10 * 1.0 * 1.001
    e = 10 * 0.997
    out = 10_200 * e / (10_000 + e) * (1 - 0.0001)
    assert approx(leg.usd_in, cost) and approx(leg.usd_out, out)
    assert approx(leg.profit, out - cost - 0.01)


def test_buy_dex_two_point_with_tax_by_hand():
    bids = [(1.05, 100.0)]
    pool = Pool(10_000.0, 10_000.0, 0.0025)
    c = Costs(cex_fee=0.002, gas_usd=0.02, tax_buy=0.01)
    leg = price_buy_dex(bids, pool, c, 10.0)
    g = 10 / 0.99  # tokens that must leave the pool so 10 reach us
    a = 10_000 * g / ((10_000 - g) * 0.9975)
    proceeds = 10 * 1.05 * 0.998
    assert approx(leg.usd_in, a) and approx(leg.usd_out, proceeds)
    assert approx(leg.profit, proceeds - a - 0.02)


def test_triangular_bridge_legs_by_hand():
    # pool quoted in a native coin worth ~$500; bridge book two levels
    pool = Pool(100_000.0, 200.0, 0.003)   # 0.002 native per token = $1.00
    asks = [(0.99, 1000.0)]
    bb = [(500.0, 0.01), (499.0, 10.0)]
    c = Costs(cex_fee=0.001, bridge_fee=0.0008)
    leg = price_buy_cex(asks, pool, c, 20.0, bridge_bids=bb, bridge_mid=500.5)
    e = 20 * 0.997
    nat = 200 * e / (100_000 + e)
    usd = (0.01 * 500 + (nat - 0.01) * 499) * (1 - 0.0008)
    assert approx(leg.usd_out, usd)
    assert approx(leg.profit, usd - 20 * 0.99 * 1.001)
    ba = [(501.0, 10.0)]
    bids = [(1.01, 1000.0)]
    leg2 = price_buy_dex(bids, pool, c, 20.0, bridge_asks=ba, bridge_mid=500.5)
    q_in = 200 * 20 / ((100_000 - 20) * 0.997)
    assert approx(leg2.usd_in, q_in * 501 * 1.0008)
    assert approx(leg2.profit, 20 * 1.01 * 0.999 - q_in * 501 * 1.0008)


def test_marginal_edge_matches_small_trade():
    asks = [(1.0, 1e6)]
    bids = [(0.999, 1e6)]
    pool = Pool(1e7, 1.01e7, 0.003)
    c = Costs(cex_fee=0.001)
    e = marginal_edge("buy_cex", bids, asks, pool, c, False)
    leg = price_buy_cex(asks, pool, c, 1e-3)
    assert approx(e, leg.profit / leg.usd_in, rel=1e-5)


def test_best_size_finds_interior_optimum():
    asks = [(1.0, 1e9)]
    pool = Pool(10_000.0, 10_300.0, 0.003)
    c = Costs(cex_fee=0.001, gas_usd=0.0)
    q, leg = best_size(lambda q: price_buy_cex(asks, pool, c, q), 1.0, 5_000.0)
    # optimum: marginal revenue = marginal cost; d/dq [rq*e/(rb+e)] = 1.001
    k = 0.997
    e_star = math.sqrt(10_300 * 10_000 * k / 1.001) - 10_000
    assert approx(q, e_star / k, rel=1e-4)


# ----------------------------------------------------------------- memory ---

def test_book_memory_keeps_taken_size_and_follows_a_moved_order():
    m = BookMemory("size", 300.0)
    lv = [(1.0, 10.0), (1.01, 5.0)]
    m.take("asks", [(1.0, 4.0)], lv)
    assert m.apply("asks", lv) == [(1.0, 6.0), (1.01, 5.0)]
    # the order moves to 0.999 with its size unchanged: still ours to subtract
    m.observe("asks", [(0.999, 10.0), (1.01, 5.0)], 5.0)
    assert m.apply("asks", [(0.999, 10.0), (1.01, 5.0)]) == [(0.999, 6.0), (1.01, 5.0)]
    # it leaves for good: forgotten after the relocation window
    m.observe("asks", [(1.01, 5.0)], 6.0)
    m.observe("asks", [(1.01, 5.0)], 400.0)
    assert m.apply("asks", [(0.999, 10.0), (1.01, 5.0)]) == [(0.999, 10.0), (1.01, 5.0)]


def test_book_memory_price_mode_forgets_when_level_leaves():
    m = BookMemory("price", 300.0)
    m.take("bids", [(0.99, 3.0)], [(0.99, 3.0)])
    assert m.apply("bids", [(0.99, 3.0)]) == []
    m.observe("bids", [(0.98, 3.0)], 1.0)
    assert m.apply("bids", [(0.99, 3.0)]) == [(0.99, 3.0)]


# -------------------------------------------------------------------- sim ---

def mkrow(t, bid, ask, spot, block, rb=1e6, fee=0.0025, gas=0.01, bsize=1e6, asize=1e6):
    r = Row()
    r.t, r.got, r.bts = t, t, t
    r.bids = [(bid, bsize)]
    r.asks = [(ask, asize)]
    r.spot, r.ref, r.bmid = spot, spot, 1.0
    r.bbids = r.basks = None
    r.fee, r.rb, r.rq = fee, rb, rb * spot
    r.block, r.gas, r.L = block, gas, None
    return r


META = {"chain": "bsc", "strategy": "two_point", "cex_taker_fee_bps": 10.0, "kcs_discount": 0.0,
        "venue": "kucoin", "token": "TKN", "max_notional_usd": None}


def test_instant_trades_a_standing_gap_once_with_persistent_impact():
    # pool 1.03, book 0.999/1.000: buy on the exchange, sell into the pool
    rows = [mkrow(float(t), 0.999, 1.0, 1.03, 100 + t, rb=20_000) for t in range(60)]
    v = Variant("t", execution="instant", impact="persist", bucket_usd=None, repeat_bps=None,
                memory="none", margin_bps=0.0, max_slip=None)
    s = RouteSim(rows, META, {}, v).run()
    # after the first trade the pool sits at the break-even price: no second trade pays
    assert len(s.trades) >= 1
    first = s.trades[0]
    assert first.direction == "buy_cex" and first.realised == first.decided > 0
    assert sum(x.realised for x in s.trades[1:]) < 0.05 * first.realised


def test_no_impact_retrades_the_same_gap_every_second():
    rows = [mkrow(float(t), 0.999, 1.0, 1.03, 100 + t, rb=20_000) for t in range(30)]
    v = Variant("t", execution="instant", impact="none", bucket_usd=None, repeat_bps=None,
                memory="none", margin_bps=0.0, max_slip=None)
    s = RouteSim(rows, META, {}, v).run()
    assert len(s.trades) == 30


def test_live_swap_reverts_when_pool_closes_before_landing():
    rows = [mkrow(0.0, 0.999, 1.0, 1.03, 100, rb=1e6)]
    rows += [mkrow(float(t), 0.999, 1.0, 1.0, 100 + t, rb=1e6) for t in range(1, 10)]
    v = Variant("t", execution="live", bucket_usd=None, margin_bps=0.0)
    s = RouteSim(rows, META, {}, v).run()
    assert len(s.trades) == 1 and s.trades[0].reverted
    assert approx(s.trades[0].realised, -0.01 * 0.4)


def test_live_hedge_limit_and_market_unwind():
    # decision: pool 1.02, ask 1.000 with 1e6 size. After landing the ask jumps
    # to 1.01 (beyond the 25 bps limit): the whole hedge is unwound at market.
    rows = [mkrow(0.0, 0.999, 1.0, 1.02, 100, rb=1e6)]
    rows += [mkrow(float(t), 1.009, 1.01, 1.02, 100 + t, rb=1e6) for t in range(1, 12)]
    v = Variant("t", execution="live", bucket_usd=None, margin_bps=0.0, max_notional=100.0,
                repeat_bps=None, impact="persist")
    s = RouteSim(rows, META, {}, v).run()
    tr = s.trades[0]
    assert not tr.reverted and approx(tr.unfilled, tr.qty)
    # realised: pool proceeds at landing (same pool, no footprint yet) minus the
    # exchange buy at 1.01 with fee, minus gas
    pool = Pool(1e6, 1.02e6, 0.0025)
    out = pool.sell_base(tr.qty)
    assert approx(tr.realised, out - tr.qty * 1.01 * 1.001 - 0.01, rel=1e-9)


def test_cex_first_resizes_the_swap_to_the_fill():
    rows = [mkrow(0.0, 0.999, 1.0, 1.02, 100, rb=1e6, asize=30.0)]
    # 0.3 s later only 30 tokens at 1.0 (book events absent: next row is used)
    rows += [mkrow(float(t), 0.999, 1.0, 1.02, 100 + t, rb=1e6, asize=30.0) for t in range(1, 12)]
    v = Variant("t", execution="cex_first", bucket_usd=None, margin_bps=0.0, max_notional=100.0,
                repeat_bps=None, max_slip=None)
    s = RouteSim(rows, META, {}, v).run()
    tr = s.trades[0]
    assert approx(tr.qty, 30.0) and tr.unfilled == 0.0


def test_inventory_caps_size_and_refills_after_patience():
    rows = [mkrow(float(t), 0.999, 1.0, 1.03, 100 + t, rb=1e7) for t in range(4000)]
    v = Variant("t", execution="instant", impact="none", bucket_usd=100.0, repeat_bps=None,
                memory="none", margin_bps=0.0, patience_s=600.0, wd_delay=900.0, dep_delay=600.0,
                earn_multiple=None, max_slip=None)
    s = RouteSim(rows, META, {}, v).run()
    # the pool-side token bucket (100 tokens) empties within a few trades, then
    # trading stops until a transfer lands (>= 600 s patience + 900 s delay)
    early = [x for x in s.trades if x.t < 600]
    assert sum(x.qty for x in early) <= 100.0 + 1e-6
    assert s.inv.transfers >= 1
    assert any(x.t > 1500 for x in s.trades)


def test_margin_aware_size_takes_only_units_above_the_margin():
    asks = [(1.0, 1e9)]
    pool = Pool(10_000.0, 10_300.0, 0.003)
    c = Costs(cex_fee=0.001, gas_usd=0.0)
    m = 0.003
    q, leg = best_size(lambda q: price_buy_cex(asks, pool, c, q), 1.0, 5_000.0,
                       key=lambda L: L.profit - m * L.usd_in)
    k = 0.997
    e_star = math.sqrt(10_300 * 10_000 * k / (1.001 * (1 + m))) - 10_000
    assert approx(q, e_star / k, rel=1e-4)


def test_inrange_virtual_reserve_by_hand():
    from data import _inrange
    # token0 = base (18 decimals), token1 = USDC (6); 2.0 USDC per token; L = 1e15
    x = _inrange({"v3_liquidity": 1e15}, 2.0, (True, 18, 6, "v3"))
    sq = math.sqrt(2.0 * 10 ** (6 - 18))
    assert approx(x, 1e15 / sq / 1e18)
    y_usdc = 1e15 * sq / 1e6
    assert approx(y_usdc / x, 2.0, rel=1e-9)
    # base is token1: price of base in token0 units = 2.0 -> p1_per_0 = 0.5
    x1 = _inrange({"v3_liquidity": 1e15}, 2.0, (False, 6, 18, "v3"))
    sq1 = math.sqrt(0.5 * 10 ** (18 - 6))
    assert approx(x1, 1e15 * sq1 / 1e18)
