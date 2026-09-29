"""Skeptic's tests for the replay3 review findings.

    venv/Scripts/python.exe -m pytest audit4/review/replay3/verify/test_verify.py -q -o addopts="" -p no:cacheprovider
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
sys.path.insert(0, str(ROOT / "audit3" / "replay"))
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import replay3 as R  # noqa: E402
import replay3_patched as P  # noqa: E402
import replay3_verify as V  # noqa: E402
import run_batch as B  # noqa: E402


def approx(a, b, tol=1e-9):
    return abs(a - b) <= tol * max(1.0, abs(a), abs(b))


# --- F3: the reviewer's "touch" values the remainder at the PRE-IOC touch,
#     i.e. on the level our own IOC just emptied ------------------------------


def test_f3_reviewer_touch_prices_remainder_on_level_the_ioc_emptied():
    pool = R.PoolState(1_000_000.0, 1_000_000.0, 0.0025)
    # decided: sell into a 1.00 bid (deep at the decision)
    d = R.price_cycle("buy_dex", 100.0, ((1.00, 1000.0),), ((1.01, 1000.0),), pool, 1.0, False,
                      0.0016, 0.0008, 0.006)
    # hedge time: only 10 tokens left at 1.00, the next bid 10% lower
    bids, asks = ((1.00, 10.0), (0.90, 1000.0)), ((1.01, 1000.0),)
    fee = 0.0016
    p_touch, h1, cons, left = P.hedge_ioc(d, pool, bids, asks, 1.0, False, fee, 0.0008, 0.006, halt_mark="touch")
    p_next, h2, _, left2 = V.hedge_ioc(d, pool, bids, asks, 1.0, False, fee, 0.0008, 0.006, halt_mark="next")
    assert h1 and h2 and approx(left, left2) and cons == [(1.00, 10.0)]
    base_now = R.cpmm_out(pool.rq, pool.rb, 100.0, pool.fee)
    # reviewer's touch: the ~89.7 tokens the IOC could NOT sell are valued at 1.00,
    # the price of the level the IOC itself emptied (above its own limit 0.9975)
    assert approx(p_touch, base_now * 1.00 * (1 - fee) - 100.0 - 0.006)
    # the touch that is actually left after the IOC is 0.90
    assert approx(p_next, 10.0 * 1.00 * (1 - fee) + (base_now - 10.0) * 0.90 * (1 - fee) - 100.0 - 0.006)
    assert p_touch - p_next > 8.0  # $8.97 of $100: the "touch" makes the halt nearly free


def test_f3_touch_equals_no_halt_when_ioc_filled_top():
    # when the IOC emptied the top level, the reviewer's "touch" books the
    # remainder at (or above) the IOC's own limit: a halt costs nothing
    pool = R.PoolState(1_000_000.0, 1_000_000.0, 0.0025)
    d = R.price_cycle("buy_cex", 100.0, ((0.98, 1000.0),), ((1.00, 1000.0),), pool, 1.0, False,
                      0.0016, 0.0008, 0.006)
    asks, bids = ((1.00, 10.0), (1.10, 1000.0)), ((0.98, 1000.0),)
    p_touch, h, _, short = P.hedge_ioc(d, pool, bids, asks, 1.0, False, 0.0016, 0.0008, 0.006, halt_mark="touch")
    full, h0, _, _ = P.hedge_ioc(d, pool, bids, ((1.00, 1e9),), 1.0, False, 0.0016, 0.0008, 0.006)
    assert h and not h0 and short > 80
    assert approx(p_touch, full)  # identical to a fully hedged cycle


# --- F1: real magnitudes (from the KuCoin currencies cache) --------------------


def test_f1_real_quote_fee_magnitudes():
    cur = B.kucoin_fees()
    spec = {"venue": "kucoin", "chain": "ethereum", "token": "X", "symbol": "X-USDT"}
    f = B.fee_for(spec, cur)
    assert f["quote_units"] == 5.5  # USDT ERC-20 fee, units; x ETH ($2,714.69 in b1) = $14,930.80
    spec_b = {"venue": "kucoin", "chain": "bsc", "token": "X", "symbol": "X-USDT"}
    assert B.fee_for(spec_b, cur)["quote_units"] == 1.0  # x BNB ($781.20) = $781.20
    spec_m = {"venue": "mexc", "chain": "ethereum", "token": "X", "symbol": "XUSDT"}
    assert "quote_units" not in B.fee_for(spec_m, cur)  # 1.0 x ETH = $2,714.69


# --- F12: re-pricing from the top never gives less than the kept fills ---------


def test_f12_top_of_book_repricing_is_an_upper_bound():
    pool = R.PoolState(5e6, 5e6 * 1.02, 0.0025)
    asks = ((0.98, 20.0), (0.984, 1000.0))
    kept = [(0.984, 50.0)]
    n2 = sum(p * q for p, q in kept)
    c2 = R.price_cycle("buy_cex", n2, ((0.97, 1000.0),), asks, pool, 1.0, False, 0.0008, 0.0008, 0.006)
    fair = R.cpmm_out(pool.rb, pool.rq, 50.0, pool.fee) - n2 * 1.0008 - 0.006
    assert c2.profit > fair


# --- F9: the reviewer's own scenario is the engine's documented rule -----------


def test_f9_memory_releases_nothing_while_level_stands_even_if_partly_taken():
    m = R.Memory("exact")
    book = ((1.00, 10.0),)
    m.effective("asks", book, 0.0)
    m.record("asks", [(1.00, 4.0)], book, 0.0)  # we took 4 of 10
    eff = m.effective("asks", ((1.00, 25.0),), 600.0)  # the level grows to 25
    assert eff == ((1.00, 21.0),)  # the engine's rule: keep subtracting from a level that grows
