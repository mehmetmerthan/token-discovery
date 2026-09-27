"""Offline checks of jupiter_triggered's decision and leg arithmetic (no network)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import jupiter_triggered as J  # noqa: E402

SPEC = {"fee_bps": 30.0, "cex_taker_fee_bps": 10.0, "discount": 0.2, "tvl_usd": 1_000_000.0}


def test_decide_buys_on_the_exchange_when_the_ask_is_far_under_the_price():
    book = (0, ((0.97, 10_000.0),), ((0.98, 10_000.0),), 0.0)
    d = J.decide(SPEC, book, (1.0, 0.0, 6))
    assert d is not None and d[0] == "buy_cex" and abs(d[1] - 300.0) < 1e-9 and d[2].profit > 0


def test_decide_buys_on_jupiter_when_the_bid_is_far_over_the_price():
    book = (0, ((1.02, 10_000.0),), ((1.03, 10_000.0),), 0.0)
    d = J.decide(SPEC, book, (1.0, 0.0, 6))
    assert d is not None and d[0] == "buy_dex"


def test_no_trigger_inside_the_spread():
    book = (0, ((0.998, 10_000.0),), ((1.002, 10_000.0),), 0.0)
    assert J.decide(SPEC, book, (1.0, 0.0, 6)) is None


def test_buy_qty():
    assert abs(J.cex_buy_qty(((1.0, 5.0), (2.0, 5.0)), 7.0, 0.0) - (5.0 + 4.0)) < 1e-9
    assert J.cex_buy_qty(((1.0, 5.0),), 7.0, 0.0) is None
