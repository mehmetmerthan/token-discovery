"""Hand-computed checks for replay3 (run: python -m pytest audit3/replay -q -o addopts="")."""

import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import replay3 as R  # noqa: E402


def approx(a, b, tol=1e-9):
    return abs(a - b) <= tol * max(1.0, abs(a), abs(b))


def test_walks():
    base, spent, consumed, ex = R.walk_buy(((1.0, 10.0), (1.1, 10.0)), 15.0)
    assert approx(base, 10.0 + 5.0 / 1.1) and approx(spent, 15.0) and not ex
    assert consumed == [(1.0, 10.0), (1.1, 5.0 / 1.1)]
    sold, got, consumed, ex = R.walk_sell(((1.0, 10.0), (0.9, 10.0)), 12.0)
    assert approx(got, 10.0 + 2 * 0.9) and not ex
    _, _, _, ex = R.walk_sell(((1.0, 1.0),), 2.0)
    assert ex


def test_two_point_buy_cex_by_hand():
    # buy $50 at 0.99, sell into a 1:1 pool with 25 bps fee, class-1 fee x 0.8
    pool = R.PoolState(1_000_000.0, 1_000_000.0, 0.0025)
    c = R.price_cycle("buy_cex", 50.0, ((0.98, 1000.0),), ((0.99, 1000.0),), pool,
                      1.0, False, 0.0008, 0.0008, 0.006)
    base = 50.0 / 0.99
    x = base * 0.9975
    out = 1_000_000.0 * x / (1_000_000.0 + x)
    assert approx(c.profit, out - 50.0 - 50.0 * 0.0008 - 0.006)
    assert c.dex_side == "sell_base" and approx(c.dex_amount, base)


def test_two_point_buy_dex_by_hand():
    pool = R.PoolState(1_000_000.0, 1_000_000.0, 0.0025)
    c = R.price_cycle("buy_dex", 50.0, ((1.02, 1000.0),), ((1.03, 1000.0),), pool,
                      1.0, False, 0.0024, 0.0008, 0.006)
    x = 50.0 * 0.9975
    base = 1_000_000.0 * x / (1_000_000.0 + x)
    got = base * 1.02
    assert approx(c.profit, got - got * 0.0024 - 50.0 - 0.006)


def test_triangular_both_ways_by_hand():
    # pool quoted in BNB at 0.001 BNB/token, BNB $800: token $0.80
    pool = R.PoolState(1_000_000.0, 1_000.0, 0.0001)
    bnb = 800.0
    c = R.price_cycle("buy_cex", 80.0, ((0.78, 1e6),), ((0.79, 1e6),), pool,
                      bnb, True, 0.0024, 0.0008, 0.006)
    base = 80.0 / 0.79
    x = base * (1 - 0.0001)
    out_bnb = 1_000.0 * x / (1_000_000.0 + x)
    usd = out_bnb * bnb
    assert approx(c.profit, usd - usd * 0.0008 - 80.0 - 80.0 * 0.0024 - 0.006)
    c2 = R.price_cycle("buy_dex", 80.0, ((0.82, 1e6),), ((0.83, 1e6),), pool,
                       bnb, True, 0.0024, 0.0008, 0.006)
    q_in = 80.0 / bnb
    xin = q_in * (1 - 0.0001)
    base2 = 1_000_000.0 * xin / (1_000.0 + xin)
    got = base2 * 0.82
    cost = q_in * bnb
    assert approx(c2.profit, got - got * 0.0024 - cost - cost * 0.0008 - 0.006)


def test_reprice_same_pool_equals_decided():
    pool = R.PoolState(2_000_000.0, 1_000_000.0, 0.0025)
    for d, bids, asks in (("buy_cex", ((0.49, 1e5),), ((0.495, 1e5),)),
                          ("buy_dex", ((0.51, 1e5),), ((0.515, 1e5),))):
        c = R.price_cycle(d, 40.0, bids, asks, pool, 1.0, False, 0.001, 0.001, 0.01)
        again = R.reprice_dex(c, pool, bids, asks, 1.0, False, 0.001, 0.001, 0.01)
        assert approx(again, c.profit, 1e-7), (d, again, c.profit)


def test_reprice_pool_moved_against_us():
    pool = R.PoolState(2_000_000.0, 1_000_000.0, 0.0025)
    c = R.price_cycle("buy_cex", 40.0, ((0.49, 1e5),), ((0.495, 1e5),), pool,
                      1.0, False, 0.001, 0.001, 0.01)
    lower = R.PoolState(2_000_000.0, 990_000.0, 0.0025)  # pool fell 1%
    worse = R.reprice_dex(c, lower, (), (), 1.0, False, 0.001, 0.001, 0.01)
    assert worse < c.profit
    base = c.dex_amount
    assert approx(c.profit - worse, (1_000_000.0 - 990_000.0) * base * 0.9975 / (2_000_000.0 + base * 0.9975), 1e-6)


def test_memory_price_and_moved():
    m = R.Memory("exact")
    asks = ((1.00, 10.0), (1.01, 7.0))
    assert m.effective("asks", asks, 0.0) == asks
    m.record("asks", [(1.00, 4.0)], asks, 0.0)
    assert m.effective("asks", asks, 6.0) == ((1.00, 6.0), (1.01, 7.0))
    # the order moves to 1.02 with the same size 10: follow it
    moved = ((1.01, 7.0), (1.02, 10.0))
    assert m.effective("asks", moved, 12.0) == ((1.01, 7.0), (1.02, 6.0))
    # price mode forgets it
    p = R.Memory("price")
    p.effective("asks", asks, 0.0)
    p.record("asks", [(1.00, 4.0)], asks, 0.0)
    assert p.effective("asks", moved, 6.0) == moved
    # pct1 follows a 0.5% size change, exact does not
    for mode, expect in (("exact", ((1.02, 10.05),)), ("pct1", ((1.02, 6.05),))):
        q = R.Memory(mode)
        q.effective("asks", ((1.00, 10.0),), 0.0)
        q.record("asks", [(1.00, 4.0)], ((1.00, 10.0),), 0.0)
        got = q.effective("asks", ((1.02, 10.05),), 6.0)
        assert all(approx(a[1], b[1]) for a, b in zip(got, expect)), (mode, got)


def _row(t, spot, bid, ask, size=1_000.0):
    return R.Row(t=t, spot=spot, reference=spot, bridge=1.0,
                 bids=((bid, size),), asks=((ask, size),), sequence=int(t),
                 cex_fee=0.001, bridge_fee=0.001, dex_fee=0.0025,
                 reserve_base=5_000_000.0, gas_usd=0.006, max_notional=1000.0, kcs=0.2)


def test_replay_needs_followup_and_memory_stops_reeating():
    # pool at 1.00; a resting ask at 0.99 (100 bps under) that never moves
    rows = [_row(float(t), 1.0, 0.985, 0.99, size=50.0) for t in range(0, 120)]
    cell = R.Cell(cadence=6, memory="exact", half_life=0.0, bucket=0.0)
    out = R.replay(rows, False, cell)
    # first qualifying tick opens a follow-up, second trades; the ask is then
    # consumed ($49.50 of it) and the rest is below the floor/break-even
    assert out["trades"] == 1, out
    none = R.replay(rows, False, R.Cell(cadence=6, memory="none", half_life=0.0, bucket=0.0))
    # without memory the repeat guard (reference must move 5 bps) still blocks it
    assert none["trades"] == 1


def test_replay_gate_counts():
    rows = []
    for t in range(0, 3600):
        spot = 1.0 + 0.002 * math.sin(t / 30.0)  # the pool wanders +/- 20 bps
        rows.append(_row(float(t), spot, 0.985, 0.99, size=30.0))
    out = R.replay(rows, False, R.Cell(cadence=6, memory="none", half_life=0.0, bucket=0.0))
    assert out["trades"] > 10 and out["still_6s"] == 1.0


def test_arrival_fill_on_a_vanished_level():
    # an ask 100 bps under the pool shows at t, and is gone one second later
    # (the next level is 20 bps under the pool): the decided trade is priced
    # on the first, the arrival fill on the second
    rows = []
    for t in range(0, 60):
        if t % 12 == 6:
            asks = ((0.99, 40.0), (0.998, 1000.0))
        else:
            asks = ((0.998, 1000.0),)
        rows.append(R.Row(t=float(t), spot=1.0 + 0.001 * (t // 6), reference=1.0 + 0.001 * (t // 6),
                          bridge=1.0, bids=((0.985, 1000.0),), asks=asks, sequence=t,
                          cex_fee=0.001, bridge_fee=0.001, dex_fee=0.0025, reserve_base=5e6,
                          gas_usd=0.006, max_notional=1000.0, kcs=0.2))
    base = R.Cell(cadence=6, memory="none", half_life=0.0, bucket=0.0, require_followup=False)
    plain = R.replay(rows, False, base)
    arr = R.replay(rows, False, R.Cell(**{**base.__dict__, "arrival": 0.2}))
    assert plain["trades"] >= 1 and arr["trades"] == plain["trades"]
    assert arr["arrived"] < arr["delivered"], (arr["arrived"], arr["delivered"])


def test_transfer_tax_in_both_legs_by_hand():
    # 4.5% each way (LUCIC): a sell tax keeps tokens out of the pool, a buy
    # tax keeps tokens from reaching us
    pool = R.PoolState(1_000_000.0, 1_000_000.0, 0.0025)
    c = R.price_cycle("buy_cex", 50.0, ((0.98, 1000.0),), ((0.99, 1000.0),), pool,
                      1.0, False, 0.0008, 0.0008, 0.006, 0.0, 0.045, 0.045)
    base = 50.0 / 0.99
    x = base * (1 - 0.045) * 0.9975
    out = 1_000_000.0 * x / (1_000_000.0 + x)
    assert approx(c.profit, out - 50.0 - 50.0 * 0.0008 - 0.006)
    assert approx(R.reprice_dex(c, pool, ((0.98, 1000.0),), ((0.99, 1000.0),), 1.0, False,
                                0.0008, 0.0008, 0.006, 0.0, 0.045, 0.045), c.profit)
    d = R.price_cycle("buy_dex", 50.0, ((1.02, 1000.0),), ((1.03, 1000.0),), pool,
                      1.0, False, 0.0024, 0.0008, 0.006, 0.0, 0.045, 0.045)
    x = 50.0 * 0.9975
    got = 1_000_000.0 * x / (1_000_000.0 + x) * (1 - 0.045) * 1.02
    assert approx(d.profit, got - got * 0.0024 - 50.0 - 0.006)
    assert approx(R.reprice_dex(d, pool, ((1.02, 1000.0),), ((1.03, 1000.0),), 1.0, False,
                                0.0024, 0.0008, 0.006, 0.0, 0.045, 0.045), d.profit)


def test_replay_tax_removes_a_standing_gap_its_own_size():
    # a taxed token's pool sits 4% above the exchange ask for good: untaxed it
    # looks like an edge, with a 4.5% sell tax it is not one
    rows = []
    for t in range(0, 600):
        ref = 1.04 * (1.0 + 0.001 * ((t // 6) % 2))  # moves 10 bps so the repeat rule passes
        rows.append(R.Row(t=float(t), spot=ref, reference=ref, bridge=1.0,
                          bids=((0.985, 1000.0),), asks=((0.99, 1000.0),), sequence=t,
                          cex_fee=0.001, bridge_fee=0.001, dex_fee=0.0025, reserve_base=5e6,
                          gas_usd=0.006, max_notional=1000.0, kcs=0.2))
    cell = R.Cell(cadence=6, memory="none", half_life=0.0, bucket=0.0)
    assert R.replay(rows, False, cell)["trades"] > 10
    taxed = R.replay(rows, False, R.Cell(**{**cell.__dict__, "tax_buy": 0.045, "tax_sell": 0.045}))
    assert taxed["trades"] == 0, taxed


def test_swap_first_ioc_hedge_by_hand():
    pool = R.PoolState(1_000_000.0, 1_000_000.0, 0.0025)
    asks, bids = ((0.99, 1000.0),), ((0.98, 1000.0),)
    c = R.price_cycle("buy_cex", 50.0, bids, asks, pool, 1.0, False, 0.0008, 0.0008, 0.006)
    # nothing moved: the live design books what was decided
    p, halted, consumed, left = R.hedge_ioc(c, pool, bids, asks, 1.0, False, 0.0008, 0.0008, 0.006)
    assert approx(p, c.profit) and not halted and left == 0.0
    # the ask left; the next one (1.01) is beyond the 25 bps limit: no fill,
    # the whole amount is a half-done cycle marked at the touch
    p2, halted2, consumed2, left2 = R.hedge_ioc(c, pool, bids, ((1.01, 1000.0),), 1.0, False,
                                                0.0008, 0.0008, 0.006)
    base = 50.0 / 0.99
    x = base * 0.9975
    out = 1_000_000.0 * x / (1_000_000.0 + x)
    assert halted2 and consumed2 == [] and approx(left2, base)
    assert approx(p2, out - 0.006 - base * 1.01 * 1.0008)
    # buy_dex, same book: equal to decided; a bid 20 bps lower still fills
    d = R.price_cycle("buy_dex", 50.0, ((1.02, 1000.0),), ((1.03, 1000.0),), pool,
                      1.0, False, 0.0024, 0.0008, 0.006)
    p3, h3, _, _ = R.hedge_ioc(d, pool, ((1.02, 1000.0),), ((1.03, 1000.0),), 1.0, False,
                               0.0024, 0.0008, 0.006)
    assert approx(p3, d.profit) and not h3
    p4, h4, _, _ = R.hedge_ioc(d, pool, ((1.02 * 0.998, 1000.0),), ((1.03, 1000.0),), 1.0, False,
                               0.0024, 0.0008, 0.006)
    assert not h4 and p4 < p3


def test_swap_first_leftover_walks_the_book():
    # the IOC takes the 10 tokens still bid at 1.02; the rest is an immediate
    # unwind into the 1.00 level (beyond the 25 bps limit), not the touch
    pool = R.PoolState(1_000_000.0, 1_000_000.0, 0.0025)
    d = R.price_cycle("buy_dex", 50.0, ((1.02, 1000.0),), ((1.03, 1000.0),), pool,
                      1.0, False, 0.0024, 0.0008, 0.006)
    p, halted, consumed, left = R.hedge_ioc(d, pool, ((1.02, 10.0), (1.00, 1000.0)), ((1.03, 1000.0),),
                                            1.0, False, 0.0024, 0.0008, 0.006)
    x = 50.0 * 0.9975
    base = 1_000_000.0 * x / (1_000_000.0 + x)
    assert halted and consumed == [(1.02, 10.0)] and approx(left, base - 10.0)
    assert approx(p, 10.0 * 1.02 * (1 - 0.0024) + (base - 10.0) * 1.00 * (1 - 0.0024) - 50.0 - 0.006)


def test_fresh_landing_waits_for_the_next_block():
    # Ethereum-like: a new block every 12 rows; the pool drops 2% in block 1.
    # A decision in block 0 cannot land in block 0: with the fresh landing the
    # swap meets block 1's pool, with the stale reading it re-reads block 0.
    rows = []
    for t in range(0, 120):
        blk = t // 12
        spot = 1.0 if blk == 0 else 0.98
        rows.append(R.Row(t=float(t), spot=spot, reference=spot, bridge=1.0,
                          bids=((0.975, 1000.0),), asks=((0.985, 1000.0),), sequence=t,
                          cex_fee=0.001, bridge_fee=0.001, dex_fee=0.0025, reserve_base=5e6,
                          gas_usd=0.006, max_notional=1000.0, kcs=0.2, block=blk))
    base = dict(cadence=6, memory="none", half_life=0.0, bucket=0.0, require_followup=False)
    stale = R.replay(rows, False, R.Cell(**base, fresh_pool=False))
    fresh = R.replay(rows, False, R.Cell(**base, fresh_pool=True))
    assert stale["trades"] == fresh["trades"] == 1
    assert stale["delivered"] > 0 > fresh["delivered"], (stale["delivered"], fresh["delivered"])
    # Solana-like: the aggregate price is 5 s old; the landing waits for a
    # price observed at or after decision + latency
    j = R._landing([R.Row(t=float(t), spot=1.0, reference=1.0, bridge=1.0, bids=(), asks=(), sequence=0,
                          cex_fee=0.0, bridge_fee=0.0, dex_fee=0.0, reserve_base=1.0, gas_usd=0.0,
                          max_notional=None, kcs=0.2, obs_age=float(t % 5)) for t in range(20)],
                   [float(t) for t in range(20)], 0, 2.0, True, 60.0)
    assert j == 5  # t=2,3,4 re-read the price observed at t=0; t=5 is a new one


def test_bridge_leg_walks_the_recorded_bridge_book():
    # triangular buy_cex: the pool pays out bridge units, sold into the bridge
    # book (3.7 bps half spread here) instead of mid - 1 bp
    pool = R.PoolState(1_000_000.0, 1_000.0, 0.0001)
    args = ("buy_cex", 80.0, ((0.78, 1e6),), ((0.79, 1e6),), pool, 800.0, True, 0.0024, 0.0008, 0.006, 0.0001)
    R.BRIDGE_BOOK.clear()
    plain = R.price_cycle(*args)
    R.BRIDGE_BOOK.update(bids=((800.0 * (1 - 0.00037), 1e6),), asks=((800.0 * (1 + 0.00037), 1e6),))
    walked = R.price_cycle(*args)
    R.BRIDGE_BOOK.clear()
    base = 80.0 / 0.79
    x = base * (1 - 0.0001)
    out_bnb = 1_000.0 * x / (1_000_000.0 + x)
    usd = out_bnb * 800.0 * (1 - 0.00037)
    assert approx(walked.profit, usd - usd * 0.0008 - 80.0 - 80.0 * 0.0024 - 0.006)
    assert walked.profit < plain.profit
