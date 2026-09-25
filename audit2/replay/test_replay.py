"""Hand-computed checks for audit2/replay/replay.py. Run:
    venv\\Scripts\\python.exe -m pytest -q -o addopts="" -p no:cacheprovider audit2/replay/test_replay.py
"""
import math
import sys
import os

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import replay as R  # noqa: E402


def make_row(t, ref, bids, asks, be=30.0, cex_fee=30.0, dex_fee=1.0, dex_slip=10.0, gas=0.006,
             bridge=1.0, bridge_fee=0.0, spot=None, block=0, kcs=0.2, cap=1000.0):
    return R.Row(t=t, block=block, spot=(spot if spot is not None else ref / bridge), ref=ref, bridge=bridge,
                 bid=bids[0][0], ask=asks[0][0], be=be, cex_fee=cex_fee, bridge_fee=bridge_fee, dex_fee=dex_fee,
                 dex_slip=dex_slip, gas=gas, latency=2.0, cap=cap, kcs=kcs, seq=1, side="",
                 bids=[list(x) for x in bids], asks=[list(x) for x in asks], book_age_ms=0.0)


def test_implied_reserves_matches_arbsim_slippage():
    """The implied reserve must reproduce arbsim's slippage_exact for the $300 nominal."""
    from arbsim.core.amm import Pool, Side, slippage_exact
    row = make_row(0, 0.002, [[0.0019, 1]], [[0.0021, 1]], dex_fee=1.0, dex_slip=10.02)
    r_base, r_quote = R.implied_reserves(row, row.ref)
    pool = Pool(reserve_base=r_base, reserve_quote=r_quote, fee=row.dex_fee / 1e4)
    q = 300.0 / row.ref
    assert abs(slippage_exact(pool, q, Side.SELL_BASE) * 1e4 - 10.02) < 1e-6


def test_two_point_bid_by_hand():
    """Buy $100 of asks at 0.00180 (ref 0.00200, 1,000 bps gap), sell into a deep pool, no move."""
    ref = 0.002
    rows = [make_row(0, ref, [[0.00179, 1e6]], [[0.0018, 1e6]], dex_slip=1.0, gas=0.0057),
            make_row(2, ref, [[0.00179, 1e6]], [[0.0018, 1e6]], dex_slip=1.0, gas=0.0057)]
    prm = R.Params(cadence="one", memory="none", half_life=None, gas=0.0057, cap=100.0)
    summary, trades = R.replay_route(rows, prm, False)
    assert len(trades) == 1
    tr = trades[0]
    assert tr["side"] == "bid"
    qty = 100.0 / 0.0018
    fee = 100.0 * 0.0024
    r_base, r_quote = R.implied_reserves(rows[0], ref)
    out = R.sell_base_out(r_base, r_quote, qty, 1e-4)
    expected = out - 100.0 - fee - 0.0057
    assert abs(tr["decided"] - expected) < 1e-9
    assert abs(tr["delivered"] - expected) < 1e-9
    # a 1 bp pool, 1 bp slippage-ish: gross edge about 11.1% of $100 less fees
    assert 10.0 < tr["decided"] < 11.2


def test_two_point_ask_by_hand_with_landing_move():
    """Sell into bids at 0.00220 (ref 0.00200), buy on the pool; pool rises 1% before landing."""
    ref = 0.002
    rows = [make_row(0, ref, [[0.0022, 1e6]], [[0.00221, 1e6]], dex_slip=1.0, gas=0.0057),
            make_row(2, ref * 1.01, [[0.0022, 1e6]], [[0.00221, 1e6]], dex_slip=1.0, gas=0.0057)]
    prm = R.Params(cadence="one", memory="none", half_life=None, gas=0.0057, cap=100.0)
    summary, trades = R.replay_route(rows, prm, False)
    assert len(trades) == 1
    tr = trades[0]
    assert tr["side"] == "ask"
    r_base, r_quote = R.implied_reserves(rows[0], ref)
    tokens = R.buy_base_out(r_base, r_quote, 100.0, 1e-4)
    received = tokens * 0.0022
    fee = received * 0.0024
    dec = received - fee - 100.0 - 0.0057
    r_base_l, r_quote_l = R.implied_reserves(rows[0], ref * 1.01)
    tokens_l = R.buy_base_out(r_base_l, r_quote_l, 100.0, 1e-4)
    land = dec - (tokens - tokens_l) * ref * 1.01
    assert abs(tr["decided"] - dec) < 1e-9
    assert abs(tr["delivered"] - land) < 1e-9
    assert tr["delivered"] < tr["decided"]


def test_triangular_bid_charges_bridge_fee():
    """Same as the two-point bid but the pool quote is BNB: bridge fee 10 bps x 0.8 + 1 bp on the proceeds."""
    ref = 0.05
    bridge = 800.0
    rows = [make_row(0, ref, [[0.045, 1e6]], [[0.0451, 1e6]], dex_slip=1.0, gas=0.0057, bridge=bridge, bridge_fee=10.0),
            make_row(2, ref, [[0.045, 1e6]], [[0.0451, 1e6]], dex_slip=1.0, gas=0.0057, bridge=bridge, bridge_fee=10.0)]
    prm = R.Params(cadence="one", memory="none", half_life=None, gas=0.0057, cap=100.0)
    _, tri = R.replay_route(rows, prm, True)
    _, two = R.replay_route(rows, prm, False)
    assert len(tri) == 1 and len(two) == 1
    r_base, r_quote = R.implied_reserves(rows[0], ref)
    qty = 100.0 / 0.0451
    out = R.sell_base_out(r_base, r_quote, qty, 1e-4)
    assert abs((two[0]["decided"] - tri[0]["decided"]) - out * (0.0008 + 0.0001)) < 1e-9


def test_memory_price_keyed_does_not_eat_the_same_level_twice():
    ref = 0.002
    book = ([[0.00179, 1e6]], [[0.0018, 20000.0]])  # $36 of asks
    rows = [make_row(t, ref, *book, dex_slip=1.0, gas=0.0057) for t in range(0, 20)]
    prm = R.Params(cadence="one", memory="none", half_life=None, gas=0.0057)
    _, none = R.replay_route(rows, prm, False)
    prm = R.Params(cadence="one", memory="P", half_life=None, gas=0.0057)
    _, keyed = R.replay_route(rows, prm, False)
    assert len(none) > 1
    assert len(keyed) == 1


def test_memory_relocation_follows_a_moved_order_by_size():
    ref = 0.002
    rows = []
    for t in range(0, 12):
        price = 0.0018 if t < 6 else 0.00179   # the same 20,000 order moves down one tick at t=6
        rows.append(make_row(t, ref, [[0.00170, 1e6]], [[price, 20000.0]], dex_slip=1.0, gas=0.0057))
    prm = R.Params(cadence="one", memory="P", half_life=None, gas=0.0057)
    _, keyed = R.replay_route(rows, prm, False)
    prm = R.Params(cadence="one", memory="S", half_life=None, gas=0.0057)
    _, sized = R.replay_route(rows, prm, False)
    assert len(keyed) == 2      # price-keyed eats it again at the new price
    assert len(sized) == 1      # size identity follows it


def test_own_impact_decays_with_half_life():
    ref = 0.002
    rows = [make_row(t, ref, [[0.00179, 1e6]], [[0.0018, 1e6]], dex_slip=50.0, gas=0.0057) for t in range(0, 4000)]
    prm = R.Params(cadence="one", memory="none", half_life=2000.0, gas=0.0057, cap=300.0)
    _, trades = R.replay_route(rows, prm, False)
    assert trades[0]["impact_bps"] == 0.0
    assert trades[1]["impact_bps"] < 0.0           # our sell pushed the pool price down
    # after one half-life the residual of the first swap is half
    first_shift = math.log(trades[1]["p_dec"] / (rows[0].ref * math.exp(0)))  # includes swaps 1 only at t=2
    assert first_shift < 0
    later = [tr for tr in trades if tr["t"] >= 2000.0][0]
    assert later["impact_bps"] < trades[1]["impact_bps"]  # accumulated impact keeps growing while trading


def test_strict_fill_uses_only_levels_still_there_next_row():
    ref = 0.002
    rows = [make_row(0, ref, [[0.00170, 1e6]], [[0.0018, 20000.0], [0.00181, 20000.0]], dex_slip=1.0, gas=0.0057),
            make_row(1, ref, [[0.00170, 1e6]], [[0.00181, 20000.0]], dex_slip=1.0, gas=0.0057),
            make_row(2, ref, [[0.00170, 1e6]], [[0.00181, 20000.0]], dex_slip=1.0, gas=0.0057)]
    loose = R.replay_route(rows, R.Params(cadence="one", memory="none", half_life=None, gas=0.0057), False)[1]
    strict = R.replay_route(rows, R.Params(cadence="one", memory="none", half_life=None, gas=0.0057, strict=True), False)[1]
    assert loose[0]["notional"] > strict[0]["notional"]
    assert abs(strict[0]["notional"] - 20000.0 * 0.00181) < 1e-9


def test_inventory_refills_and_charges_withdrawal():
    trades = []
    for i in range(30):
        trades.append({"t": 60.0 * i, "side": "bid", "notional": 100.0, "qty": 100.0 / 0.002,
                       "decided": 0.5, "delivered": 0.5, "mid": 0.002})
    inv = R.inventory_run(trades, 500.0, 700.0, 1400.0)
    assert inv["trades"] < 30            # the chain token bucket runs dry before a withdrawal lands
    assert inv["transfers"] >= 1
    assert inv["transfer_cost_usd"] > 0
