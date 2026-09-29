"""Minimal reproductions for the review of audit3/replay/replay3.py and its
batch runner. Imports audit3's modules read-only.

    venv/Scripts/python.exe -m pytest audit4/review/replay3 -q -o addopts=""
"""

import json
import math
import sys
from dataclasses import asdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / "audit3" / "replay"))
sys.path.insert(0, str(ROOT / "audit3"))
sys.path.insert(0, str(HERE))

import replay3 as R  # noqa: E402
import run_batch as B  # noqa: E402
import replay3_patched as P  # noqa: E402


def approx(a, b, tol=1e-9):
    return abs(a - b) <= tol * max(1.0, abs(a), abs(b))


# ---------------------------------------------------------------------------
# F1  run_batch: the quote-side withdrawal fee of a triangular route is the
#     USDT fee (or 1.0) in units, multiplied by the bridge's USD price
# ---------------------------------------------------------------------------


def _tri_row(t, bridge=4000.0):
    return {"t": t, "route": "mexc:XUSDT:ethereum", "strategy": "triangular", "spot": 0.0005 / bridge * 4000.0,
            "reference": 2.0, "bridge": bridge, "bids": [[1.99, 1000.0]], "asks": [[2.01, 1000.0]],
            "cex_taker_fee_bps": 5.0, "bridge_taker_fee_bps": 10.0, "dex_fee_bps": 30.0, "dex_slip_bps": 10.0,
            "gas_usd": 0.03, "max_notional_usd": 1000.0, "kcs_discount": 0.2, "nominal": 300.0,
            "block": int(t)}


def test_f1_triangular_quote_withdrawal_fee_priced_at_bridge(tmp_path, monkeypatch):
    rows = tmp_path / "rows.jsonl"
    rows.write_text("\n".join(json.dumps(_tri_row(float(t))) for t in range(100)))
    seen = []

    def fake_replay(rows_, tri, cell, events=None):
        seen.append((tri, cell.withdraw_fee_quote_usd))
        return {"trades": 0}

    monkeypatch.setattr(B.R, "replay", fake_replay)
    # a non-KuCoin triangular route: fee_for gives no quote figure
    spec = {"venue": "mexc", "chain": "ethereum", "token": "X", "symbol": "XUSDT"}
    spec["_fees"] = B.fee_for(spec, {})
    spec["_tax"] = {"tax_buy": 0.0, "tax_sell": 0.0, "tax_source": "goplus", "tax_blocked": ""}
    B.work((str(rows), spec, None, ["live_ioc_inv1000"], []))
    assert seen == [(True, 4000.0)]  # $4,000.00 to move ETH on chain (KuCoin: 0.0015 ETH = $6.00)
    # a KuCoin triangular route: the USDT fee in units (1 USDT) x the bridge price
    seen.clear()
    cur = {"USDT": {"chains": [{"chainId": "eth", "withdrawalMinFee": "1"}]},
           "X": {"chains": [{"chainId": "eth", "withdrawalMinFee": "1"}]}}
    spec2 = {"venue": "kucoin", "chain": "ethereum", "token": "X", "symbol": "X-USDT"}
    spec2["_fees"] = B.fee_for(spec2, cur)
    spec2["_tax"] = spec["_tax"]
    B.work((str(rows), spec2, None, ["live_ioc_inv1000"], []))
    assert seen == [(True, 4000.0)]


def test_f1_consequence_quote_bucket_never_refilled():
    # with a $4,000 fee the engine's "earned >= 2 x cost" rule never pays:
    # a drained dex_quote bucket stays drained
    inv = R.Inventory(1000.0, True)
    inv.spend("buy_dex", 900.0, 2.0)  # dex_quote 100 < 250
    fees = {"withdraw_token": 1.0, "withdraw_quote": 4000.0}
    delays = {"withdraw": 900.0, "deposit": 600.0}
    for now in range(0, 20_000, 6):
        inv.rebalance(float(now), fees, delays, 0.03, earned=500.0)
    assert inv.dex_quote < 250.0 and inv.available("buy_dex") < 250.0
    inv2 = R.Inventory(1000.0, True)
    inv2.spend("buy_dex", 900.0, 2.0)
    fees2 = {"withdraw_token": 1.0, "withdraw_quote": 6.0}
    for now in range(0, 20_000, 6):
        inv2.rebalance(float(now), fees2, delays, 0.03, earned=500.0)
    assert inv2.dex_quote > 900.0


# ---------------------------------------------------------------------------
# F2  live design: the swap executes at any price; the project's live code
#     sets amountOutMin = quote x (1 - 50 bps) and a swap below it reverts
# ---------------------------------------------------------------------------


def test_f2_live_swap_has_no_slippage_limit():
    pool = R.PoolState(1_000_000.0, 1_000_000.0, 0.0025)
    asks, bids = ((0.99, 1000.0),), ((0.98, 1000.0),)
    c = R.price_cycle("buy_cex", 100.0, bids, asks, pool, 1.0, False, 0.0008, 0.0008, 0.006)
    moved = R.PoolState(1_000_000.0, 950_000.0, 0.0025)  # pool 5% lower when the swap lands
    p, halted, consumed, left = R.hedge_ioc(c, moved, bids, asks, 1.0, False, 0.0008, 0.0008, 0.006)
    base = 100.0 / 0.99
    x = base * 0.9975
    out = 950_000.0 * x / (1_000_000.0 + x)
    assert approx(p, out - 100.0 * 1.0008 - 0.006)
    assert p < -4.0  # replay3 books a -$4.xx loss
    # live code: min_out = decided quote x (1 - 0.005); 5% below it the swap reverts
    decided_out = 1_000_000.0 * x / (1_000_000.0 + x)
    assert out < decided_out * (1 - 0.005)  # -> real outcome: -gas ($0.01), no position


def _row(t, spot, bid, ask, size=1_000.0, block=None):
    return R.Row(t=float(t), spot=spot, reference=spot, bridge=1.0, bids=((bid, size),), asks=((ask, size),),
                 sequence=int(t), cex_fee=0.001, bridge_fee=0.001, dex_fee=0.0025, reserve_base=5e6,
                 gas_usd=0.006, max_notional=1000.0, kcs=0.2, block=block)


def test_f2_replay_books_loss_where_live_code_reverts():
    # every 60 s a 150 bps gap opens for one row; 2 s later the pool has
    # fallen 3% (the gap was a spike): replay3 sells into the fallen pool
    rows = []
    for t in range(0, 1200):
        k = t % 60
        spot = 1.0 if k < 2 else (0.97 if k < 20 else 0.985)
        ask = 0.985 if k == 0 else 1.2
        rows.append(_row(t, spot * (1 + 0.001 * (t // 60)), 0.9, ask * (1 + 0.001 * (t // 60)), block=t))
    base = dict(cadence=6, memory="none", half_life=0.0, bucket=0.0, require_followup=False, swap_first=True)
    orig = R.replay(rows, False, R.Cell(**base))
    patched = P.replay(rows, False, P.Cell(**base, swap_revert_bps=50.0))
    assert orig["trades"] == patched["trades"] > 0
    assert orig["arrived"] < -0.5 * orig["trades"]  # a loss on every trade
    assert approx(patched["arrived"], -0.006 * patched["trades"], 1e-6)  # gas only


def test_patched_equals_original_with_flags_off():
    rows = [_row(t, 1.0 + 0.002 * math.sin(t / 30.0), 0.985, 0.99, size=30.0, block=t) for t in range(1200)]
    for kw in (dict(swap_first=True), dict(), dict(arrival=0.2), dict(strict=True, bucket=1000.0)):
        c = R.Cell(cadence=6, memory="exact", half_life=2000.0, bucket=kw.pop("bucket", 0.0), **kw)
        a = R.replay(rows, False, c)
        b = P.replay(rows, False, P.Cell(**asdict(c)))
        for k in ("trades", "decided", "delivered", "arrived", "net"):
            assert a[k] == b[k], (kw, k, a[k], b[k])


# ---------------------------------------------------------------------------
# F3  load(): a recorded fee of 0 becomes a default ("or 10.0"); run_batch
#     treats Solana routes named "|triangular|" as triangular although the
#     recorder wrote strategy two_point, bridge 1.0 and bridge fee 0
# ---------------------------------------------------------------------------


def test_f3_zero_bridge_fee_becomes_10_bps(tmp_path):
    rid = "CARDS|triangular|solana:meteora:JCWhn7o8Lr|CARDS-USDT+SOL-USDT"
    row = {"t": 1.0, "route": rid, "strategy": "two_point", "spot": 0.1, "reference": 0.1, "bridge": 1.0,
           "bids": [[0.099, 1e5]], "asks": [[0.1, 1e5]], "cex_taker_fee_bps": 20.0,
           "bridge_taker_fee_bps": 0.0, "dex_fee_bps": 25.0, "dex_slip_bps": 5.0, "gas_usd": 0.02,
           "kcs_discount": 0.2, "nominal": 300.0}
    f = tmp_path / "r.jsonl"
    f.write_text(json.dumps(row))
    rows = R.load(f)[rid]
    assert rows[0].bridge_fee == 0.001  # recorded 0.0, replayed as 10 bps
    tri = R.STRATEGY.get(rid) == "triangular" or "|triangular|" in rid  # run_batch.work
    assert tri is True and R.STRATEGY[rid] == "two_point"
    pool = R.pool_of(rows[0])
    fee = 0.002 * 0.8
    two = R.price_cycle("buy_cex", 100.0, rows[0].bids, rows[0].asks, pool, 1.0, False, fee, 0.0008, 0.02)
    R.BRIDGE_BOOK.clear()
    tri_c = R.price_cycle("buy_cex", 100.0, rows[0].bids, rows[0].asks, pool, 1.0, True, fee, 0.0008, 0.02,
                          0.0001)
    # about 9 bps of the proceeds: 8 bps bridge fee (10 x 0.8) + 1 bp half spread
    assert approx((two.profit - tri_c.profit) / 100.0, 0.0009, 0.05)


# ---------------------------------------------------------------------------
# F4  live design: an unfilled IOC remainder is sold/bought at once through
#     the book beyond the limit, although the project's live code holds it
#     (halts) and the route holds inventory buckets
# ---------------------------------------------------------------------------


def test_f4_remainder_unwind_through_thin_book():
    pool = R.PoolState(1_000_000.0, 1_000_000.0, 0.0025)
    d = R.price_cycle("buy_dex", 100.0, ((1.02, 1000.0),), ((1.03, 1000.0),), pool, 1.0, False,
                      0.0024, 0.0008, 0.006)
    # hedge time: the 1.02 bid is gone, next bid 5% lower, ask 1.021
    bids, asks = ((0.97, 1000.0),), ((1.021, 1000.0),)
    p_walk, h, _, left = R.hedge_ioc(d, pool, bids, asks, 1.0, False, 0.0024, 0.0008, 0.006)
    p_mid, h2, _, left2 = P.hedge_ioc(d, pool, bids, asks, 1.0, False, 0.0024, 0.0008, 0.006, halt_mark="mid")
    assert h and h2 and approx(left, left2)
    x = 100.0 * 0.9975
    base = 1_000_000.0 * x / (1_000_000.0 + x)
    assert approx(p_walk, base * 0.97 * (1 - 0.0024) - 100.0 - 0.006)
    assert approx(p_mid, base * 0.9955 - 100.0 - 0.006)
    assert p_mid - p_walk > 2.5  # $2.5x per $100 on this book


# ---------------------------------------------------------------------------
# F5  memory: a level we took from stays reduced for as long as its price
#     shows, with no time limit, even when the level is refilled
# ---------------------------------------------------------------------------


def test_f5_memory_never_expires_on_a_standing_level():
    m = R.Memory("exact")
    book = ((1.00, 10.0),)
    m.effective("asks", book, 0.0)
    m.record("asks", [(1.00, 10.0)], book, 0.0)  # we took the whole level
    # the maker re-quotes 10 at the same price for the next 24 hours
    for t in range(6, 86_400, 6):
        eff = m.effective("asks", book, float(t))
    assert eff == ()  # still invisible to us a day later


# ---------------------------------------------------------------------------
# F12 strict cell: the surviving notional is re-priced from the top of the
#     decision book, i.e. partly on the level that did NOT survive
# ---------------------------------------------------------------------------


def test_f12_strict_reprices_kept_notional_on_the_vanished_level():
    rows = []
    for t in range(0, 40):
        # at the decision (t=6): ask 0.98 x 20 and 0.984 x 1000; one second
        # later the 0.98 level is gone, the 0.984 level stands
        asks = ((0.98, 20.0), (0.984, 1000.0)) if t == 6 else (((0.984, 1000.0),) if t == 7 else ((1.05, 1000.0),))
        rows.append(R.Row(t=float(t), spot=1.02, reference=1.02, bridge=1.0, bids=((0.97, 1000.0),), asks=asks,
                          sequence=t, cex_fee=0.001, bridge_fee=0.001, dex_fee=0.0025, reserve_base=5e6,
                          gas_usd=0.006, max_notional=1000.0, kcs=0.2))
    cell = R.Cell(cadence=6, phase=0, memory="none", half_life=0.0, bucket=0.0, require_followup=False,
                  strict=True, max_trade=100.0)
    out = R.replay(rows, False, cell)
    tr = [t for t in out["trade_log"] if t["t"] == 6.0][0]
    kept = [(p, q) for p, q in tr["consumed"] if p == 0.984]
    n2 = sum(p * q for p, q in kept)
    # what the kept fills (all at 0.984) are worth on the same pool
    pool = R.PoolState(5e6, 5e6 * 1.02, 0.0025)
    base = sum(q for _, q in kept)
    fair = R.cpmm_out(pool.rb, pool.rq, base, pool.fee) - n2 - n2 * 0.0008 - 0.006
    assert tr["strict_delivered"] > fair + 0.01  # replay3 prices part of n2 at 0.98
