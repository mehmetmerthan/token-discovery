"""The block replay's book memory against an order that walks down the book.

The re-scan of 2026-09-23 (docs/rescan-2026-09-23.md) found that KuCoin's
POP book held one bot's $2-9 sell order that its owner moved down one tick
every ten seconds. The replay's memory forgot the level once its price was
gone, so the same order was eaten 86 times in half an hour. The
``relocation_window_s`` option recognises a moved order by its unchanged
size and counts it once; the default keeps the old behaviour so the two
bracket the truth.
"""
from __future__ import annotations

from scripts.analyse_blocks import replay, replay_bounded


def _rows(prices: list[float], size: float = 20000.0, reference: float = 0.0020) -> list[dict]:
    """One route, one block per second, a single ask walking through ``prices``.

    The pool sits at ``reference`` throughout; every ask is far enough
    below it that the taker condition holds at every block.
    """
    rows = []
    for index, price in enumerate(prices):
        rows.append({
            "block": 100 + index, "t": 1_000_000.0 + index, "read_ms": 80, "book_age_ms": 50,
            "route": "X|two_point|bsc:pancakeswap:0xabc|X-USDT", "token": "X", "chain": "bsc",
            "strategy": "two_point", "spot": reference, "reference": reference, "bridge": 1.0,
            "bid": price * 0.99, "ask": price, "edge_bps": 10_000 * (reference / price - 1),
            "breakeven_bps": 40.0, "side": "bid", "spread_bps": 70.0,
            "cex_taker_fee_bps": 30.0, "bridge_taker_fee_bps": 0.0, "dex_fee_bps": 1.0,
            "dex_slip_bps": 10.0, "gas_usd": 0.15, "max_notional_usd": 1000.0,
            "kcs_discount": 0.2, "latency_s": 2.0,
            "bids": [[price * 0.99, size]], "asks": [[price, size]],
        })
    return rows


def test_walking_order_is_eaten_at_every_new_price_by_default() -> None:
    prices = [0.00180 - 0.00001 * step for step in range(12)]
    rows = _rows(prices)
    trades = replay(rows, 1)
    # The level leaves its old price every block, so the old rule sees new liquidity each time.
    assert len(trades) == len(prices) - 1  # the last block has no +1 block to land in
    assert all(t["notional"] > 30.0 for t in trades)


def test_walking_order_is_counted_once_when_recognised_by_size() -> None:
    prices = [0.00180 - 0.00001 * step for step in range(12)]
    rows = _rows(prices)
    trades = replay(rows, 1, relocation_window_s=300.0)
    assert len(trades) == 1
    assert trades[0]["block"] == 100


def test_relocation_window_expires() -> None:
    # Two blocks a long time apart: after the window the same size counts as new.
    rows = _rows([0.00180, 0.00179, 0.00178, 0.00177])
    rows[2]["t"] += 1_000.0
    rows[3]["t"] += 1_000.0
    trades = replay(rows, 1, relocation_window_s=300.0)
    assert [t["block"] for t in trades] == [100, 102]


def test_genuinely_new_order_of_another_size_is_still_taken() -> None:
    rows = _rows([0.00180, 0.00179, 0.00178])
    rows[1]["asks"] = [[0.00179, 25000.0]]  # a different order, not the moved one
    trades = replay(rows, 1, relocation_window_s=300.0)
    assert [t["block"] for t in trades] == [100, 101]


def test_bounded_replay_accepts_the_option() -> None:
    rows = _rows([0.00180 - 0.00001 * step for step in range(12)])
    loose = replay_bounded(rows, 1, inventory_usd=1_000.0)
    strict = replay_bounded(rows, 1, inventory_usd=1_000.0, relocation_window_s=300.0)
    assert strict["trades"] == 1
    assert loose["trades"] > strict["trades"]
    assert strict["delivered"] < loose["delivered"]


def test_partial_take_is_remembered_while_the_level_is_unchanged() -> None:
    # A $600 level, a $300 cap: the level is larger than what we took but
    # unchanged, so the remainder is all that is left to take next block.
    reference = 0.0020
    rows = _rows([0.00180, 0.00180, 0.00180, 0.00180], size=600.0 / 0.00180, reference=reference)
    trades = replay(rows, 1)
    assert [round(t["notional"]) for t in trades] == [300, 300]
    assert trades[0]["block"] == 100 and trades[1]["block"] == 101
