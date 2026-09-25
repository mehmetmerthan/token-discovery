"""Hand-computed cash flows for every cycle topology vs execute_*_cycle.

The hand side uses only inline constant-product algebra and a manual walk
of the book; nothing from arbsim.core.amm / orderbook is called on that
side, so agreement is a genuine cross-check.

Fees: token market class 3 (30 bps x 0.8 = 24 bps), bridge class 1
(10 bps x 0.8 = 8 bps), pool 30 bps, gas $0.10.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from arbsim.config import Config  # noqa: E402
from arbsim.core.amm import Pool  # noqa: E402
from arbsim.core.models import Direction, Strategy  # noqa: E402
from arbsim.core.orderbook import Level, OrderBook  # noqa: E402
from arbsim.sim.execution import (  # noqa: E402
    MarketView,
    execute_maker_cycle,
    execute_taker_cycle,
)
from arbsim.sim.quoting import breakeven_spread_bps, venue_fees  # noqa: E402
from tests.factories import make_book, make_pool, make_route  # noqa: E402

GAS = 0.10
POOL_FEE = 0.003
TOKEN_CLASS_RATE = 0.003  # class 3 before discount
BRIDGE_CLASS_RATE = 0.001  # class 1 before discount
KCS = 0.8
T_TOKEN = TOKEN_CLASS_RATE * KCS  # 24 bps
T_BRIDGE = BRIDGE_CLASS_RATE * KCS  # 8 bps
CONV = 0.0001
BRIDGE_PX = 3000.0
CENT = 5e-3  # "to the cent"


# ---------------------------------------------------------------- hand side
def cp_out(r_in, r_out, x, f):
    xe = x * (1 - f)
    return r_out * xe / (r_in + xe)


def cp_in_for_out(r_in, r_out, y, f):
    return r_in * y / (r_out - y) / (1 - f)


def walk_buy_quote(asks, budget):
    """Spend `budget` quote on asks -> (base, quote_spent)."""
    base = quote = 0.0
    for p, s in asks:
        cap = p * s
        rem = budget - quote
        if rem <= cap:
            base += rem / p
            quote += rem
            return base, quote
        base += s
        quote += cap
    raise AssertionError("book exhausted")


def walk_sell_base(bids, qty):
    """Sell `qty` base into bids -> quote received."""
    got = filled = 0.0
    for p, s in bids:
        rem = qty - filled
        if rem <= s:
            got += rem * p
            return got
        got += s * p
        filled += s
    raise AssertionError("book exhausted")


def walk_buy_base(asks, qty):
    """Buy exactly `qty` base from asks -> quote spent."""
    spent = filled = 0.0
    for p, s in asks:
        rem = qty - filled
        if rem <= s:
            spent += rem * p
            return spent
        spent += s * p
        filled += s
    raise AssertionError("book exhausted")


def levels(book_side):
    return [(l.price, l.size) for l in book_side]


# ---------------------------------------------------------------- fixtures
def config():
    c = Config()
    assert c.fees.cex_taker_fee == 0.001 and c.fees.kcs_discount == 0.2
    c.fees.stable_conversion_fee = CONV
    return c


def two_point_setup(needs_conversion=False):
    route = make_route(
        strategy=Strategy.TWO_POINT,
        gas_usd=GAS,
        needs_stable_conversion=needs_conversion,
        pool=make_pool(chain_id="bsc"),
    )
    route.cex_taker_fee = TOKEN_CLASS_RATE
    route.cex_maker_fee = TOKEN_CLASS_RATE
    pool = Pool(reserve_base=1e6, reserve_quote=2e6, fee=POOL_FEE)  # spot 2.0
    # CEX book 1% above the pool so buy-DEX-sell-CEX is the profitable way
    book = make_book(mid=2.02, size_per_level=100.0)
    view = MarketView(route, pool, book, None, 1.0)
    return route, pool, book, view


def triangular_setup():
    route = make_route(
        strategy=Strategy.TRIANGULAR,
        bridge_symbol="ETH-USDT",
        gas_usd=GAS,
        pool=make_pool(chain_id="ethereum", quote_symbol="WETH"),
    )
    route.cex_taker_fee = TOKEN_CLASS_RATE
    route.cex_maker_fee = TOKEN_CLASS_RATE
    route.bridge_taker_fee = BRIDGE_CLASS_RATE
    route.bridge_maker_fee = BRIDGE_CLASS_RATE
    pool = Pool(reserve_base=1e6, reserve_quote=1e6 * 2.0 / BRIDGE_PX, fee=POOL_FEE)
    book = make_book(mid=2.02, size_per_level=100.0)
    bridge = make_book(mid=BRIDGE_PX, symbol="ETH-USDT", size_per_level=0.1)
    view = MarketView(route, pool, book, bridge, BRIDGE_PX)
    return route, pool, book, bridge, view


def legs_by_name(trip):
    return {l["leg"]: l for l in trip.legs}


# ---------------------------------------------------------------- taker
class TestTwoPointTaker:
    def test_buy_dex_sell_cex(self):
        route, pool, book, view = two_point_setup()
        N = 1000.0
        trip = execute_taker_cycle(view, Direction.BUY_DEX_SELL_CEX, N, config())
        assert not trip.aborted
        # hand
        tok = cp_out(pool.reserve_quote, pool.reserve_base, N, POOL_FEE)
        usd_out = N + GAS
        q = walk_sell_base(levels(book.bids), tok)
        fee = q * T_TOKEN
        usd_in = q - fee
        L = legs_by_name(trip)
        assert set(L) == {"dex_buy_token", "cex_market_sell_token"}
        assert L["dex_buy_token"]["token_out"] == pytest.approx(tok, rel=1e-12)
        assert L["cex_market_sell_token"]["token_in"] == pytest.approx(tok, rel=1e-12)  # flat
        assert L["cex_market_sell_token"]["fee_usd"] == pytest.approx(fee, abs=1e-9)
        assert trip.usd_out == pytest.approx(usd_out, abs=1e-9)
        assert trip.usd_in == pytest.approx(usd_in, abs=1e-9)
        assert trip.profit_usd == pytest.approx(usd_in - usd_out, abs=CENT)
        assert trip.ledger.gas_usd == GAS and trip.ledger.cex_fees_usd == pytest.approx(fee)
        assert trip.ledger.cex_fees_usd / q == pytest.approx(0.0024)  # class 3 x 0.8

    def test_buy_cex_sell_dex(self):
        route, pool, book, view = two_point_setup()
        N = 1000.0
        trip = execute_taker_cycle(view, Direction.BUY_CEX_SELL_DEX, N, config())
        assert not trip.aborted
        tok, q = walk_buy_quote(levels(book.asks), N)
        fee = q * T_TOKEN
        usd_out = q + fee + GAS
        usd_in = cp_out(pool.reserve_base, pool.reserve_quote, tok, POOL_FEE)
        L = legs_by_name(trip)
        assert set(L) == {"cex_market_buy_token", "gas", "dex_sell_token"}
        assert L["cex_market_buy_token"]["token_out"] == pytest.approx(tok, rel=1e-12)
        assert L["dex_sell_token"]["token_in"] == pytest.approx(tok, rel=1e-12)
        assert trip.usd_out == pytest.approx(usd_out, abs=1e-9)
        assert trip.usd_in == pytest.approx(usd_in, abs=1e-9)
        assert trip.profit_usd == pytest.approx(usd_in - usd_out, abs=CENT)

    def test_stable_conversion_charged_once(self):
        route, pool, book, view = two_point_setup(needs_conversion=True)
        N = 1000.0
        a = execute_taker_cycle(view, Direction.BUY_DEX_SELL_CEX, N, config())
        b = execute_taker_cycle(view, Direction.BUY_CEX_SELL_DEX, N, config())
        tok_b, q_b = walk_buy_quote(levels(book.asks), N)
        got_b = cp_out(pool.reserve_base, pool.reserve_quote, tok_b, POOL_FEE)
        assert a.usd_out == pytest.approx(N + GAS + N * CONV, abs=1e-9)
        assert b.usd_in == pytest.approx(got_b * (1 - CONV), abs=1e-9)


class TestTriangularTaker:
    def test_buy_dex_sell_cex(self):
        route, pool, book, bridge, view = triangular_setup()
        N = 1000.0
        trip = execute_taker_cycle(view, Direction.BUY_DEX_SELL_CEX, N, config())
        assert not trip.aborted, trip.aborted_reason
        b_in = N / BRIDGE_PX
        tok = cp_out(pool.reserve_quote, pool.reserve_base, b_in, POOL_FEE)
        q = walk_sell_base(levels(book.bids), tok)
        fee_t = q * T_TOKEN
        qb = walk_buy_base(levels(bridge.asks), b_in)
        fee_b = qb * T_BRIDGE
        usd_in = q - fee_t
        usd_out = GAS + qb + fee_b
        L = legs_by_name(trip)
        assert set(L) == {"gas", "dex_buy_token", "cex_market_sell_token", "cex_market_buy_bridge"}
        # inventory returns flat: bridge spent on chain == bridge bought back, tokens in == out
        assert L["dex_buy_token"]["bridge_in"] == pytest.approx(L["cex_market_buy_bridge"]["bridge_out"], rel=1e-12)
        assert L["dex_buy_token"]["token_out"] == pytest.approx(L["cex_market_sell_token"]["token_in"], rel=1e-12)
        assert L["cex_market_sell_token"]["fee_usd"] == pytest.approx(fee_t, abs=1e-9)
        assert L["cex_market_buy_bridge"]["fee_usd"] == pytest.approx(fee_b, abs=1e-7)
        assert L["cex_market_buy_bridge"]["usd_out"] == pytest.approx(qb + fee_b, abs=1e-6)
        assert trip.usd_in == pytest.approx(usd_in, abs=1e-9)
        assert trip.usd_out == pytest.approx(usd_out, abs=1e-6)
        assert trip.profit_usd == pytest.approx(usd_in - usd_out, abs=CENT)
        # fee classes applied on both legs
        assert fee_t / q == pytest.approx(0.0024)
        assert L["cex_market_buy_bridge"]["fee_usd"] / qb == pytest.approx(0.0008, rel=1e-6)

    def test_buy_cex_sell_dex(self):
        route, pool, book, bridge, view = triangular_setup()
        N = 1000.0
        trip = execute_taker_cycle(view, Direction.BUY_CEX_SELL_DEX, N, config())
        assert not trip.aborted, trip.aborted_reason
        tok, q = walk_buy_quote(levels(book.asks), N)
        fee_t = q * T_TOKEN
        b_out = cp_out(pool.reserve_base, pool.reserve_quote, tok, POOL_FEE)
        qb = walk_sell_base(levels(bridge.bids), b_out)
        fee_b = qb * T_BRIDGE
        usd_out = q + fee_t + GAS
        usd_in = qb - fee_b
        L = legs_by_name(trip)
        assert set(L) == {"cex_market_buy_token", "gas", "dex_sell_token", "cex_market_sell_bridge"}
        assert L["cex_market_buy_token"]["token_out"] == pytest.approx(L["dex_sell_token"]["token_in"], rel=1e-12)
        assert L["dex_sell_token"]["bridge_out"] == pytest.approx(L["cex_market_sell_bridge"]["bridge_in"], rel=1e-12)
        assert trip.usd_out == pytest.approx(usd_out, abs=1e-9)
        assert trip.usd_in == pytest.approx(usd_in, abs=1e-9)
        assert trip.profit_usd == pytest.approx(usd_in - usd_out, abs=CENT)


# ---------------------------------------------------------------- maker
class TestMaker:
    def test_two_point_bid_and_ask(self):
        route, pool, book, view = two_point_setup()
        cfg = config()
        N, px = 1000.0, 1.98
        bid = execute_maker_cycle(view, "bid", N, px, cfg)
        tok = N / px
        fee = N * T_TOKEN
        got = cp_out(pool.reserve_base, pool.reserve_quote, tok, POOL_FEE)
        assert bid.usd_out == pytest.approx(N + fee + GAS, abs=1e-9)
        assert bid.usd_in == pytest.approx(got, abs=1e-9)
        assert bid.profit_usd == pytest.approx(got - N - fee - GAS, abs=CENT)
        ask = execute_maker_cycle(view, "ask", N, 2.04, cfg)
        tok = N / 2.04
        need = cp_in_for_out(pool.reserve_quote, pool.reserve_base, tok, POOL_FEE)
        assert ask.usd_in == pytest.approx(N - N * T_TOKEN, abs=1e-9)
        assert ask.usd_out == pytest.approx(need + GAS, abs=1e-9)
        assert ask.profit_usd == pytest.approx(N - N * T_TOKEN - need - GAS, abs=CENT)

    def test_triangular_bid_and_ask(self):
        route, pool, book, bridge, view = triangular_setup()
        cfg = config()
        N = 1000.0
        bid = execute_maker_cycle(view, "bid", N, 1.98, cfg)
        tok = N / 1.98
        b_out = cp_out(pool.reserve_base, pool.reserve_quote, tok, POOL_FEE)
        qb = walk_sell_base(levels(bridge.bids), b_out)
        assert bid.usd_out == pytest.approx(N + N * T_TOKEN + GAS, abs=1e-9)
        assert bid.usd_in == pytest.approx(qb - qb * T_BRIDGE, abs=1e-9)
        ask = execute_maker_cycle(view, "ask", N, 2.04, cfg)
        tok = N / 2.04
        need = cp_in_for_out(pool.reserve_quote, pool.reserve_base, tok, POOL_FEE)
        qb = walk_buy_base(levels(bridge.asks), need)
        assert ask.usd_in == pytest.approx(N - N * T_TOKEN, abs=1e-9)
        assert ask.usd_out == pytest.approx(GAS + qb + qb * T_BRIDGE, abs=1e-6)
        L = legs_by_name(ask)
        assert L["dex_buy_token"]["bridge_in"] == pytest.approx(L["cex_market_buy_bridge"]["bridge_out"], rel=1e-12)


# ---------------------------------------------------------------- break-even
class TestBreakeven:
    """breakeven_spread_bps vs the cost a taker cycle then actually pays.

    'Paid' = ledger fees + slippage + gas on the notional; the break-even
    is the same sum in bps with gas amortised. They should agree to
    second order (fee on proceeds vs on notional)."""

    @pytest.mark.parametrize("direction", list(Direction))
    def test_two_point(self, direction):
        route, pool, book, view = two_point_setup()
        cfg = config()
        N = 1000.0
        trip = execute_taker_cycle(view, direction, N, cfg)
        led = trip.ledger
        dex_slip = led.dex_slippage_usd / N
        cex_slip = led.cex_slippage_usd / N
        be = breakeven_spread_bps(route, cfg, N, dex_slip, cex_slip, style="taker")
        paid_bps = led.total_usd / N * 1e4
        assert be == pytest.approx(paid_bps, abs=0.5), (be, paid_bps, led.as_dict())
        fees = venue_fees(route, cfg)
        assert fees.cex_market_fee == pytest.approx(0.0024)
        # composition: one CEX taker fee (24) + pool fee (30) + slippages + gas 1 bps
        assert be == pytest.approx(24 + 30 + (dex_slip + cex_slip) * 1e4 + GAS / N * 1e4, abs=1e-9)

    @pytest.mark.parametrize("direction", list(Direction))
    def test_triangular(self, direction):
        route, pool, book, bridge, view = triangular_setup()
        cfg = config()
        N = 1000.0
        trip = execute_taker_cycle(view, direction, N, cfg)
        led = trip.ledger
        dex_slip = led.dex_slippage_usd / N
        cex_slip = led.cex_slippage_usd / N
        be = breakeven_spread_bps(route, cfg, N, dex_slip, cex_slip, style="taker")
        paid_bps = led.total_usd / N * 1e4
        assert be == pytest.approx(paid_bps, abs=0.5), (be, paid_bps, led.as_dict())
        assert be == pytest.approx(24 + 8 + 30 + (dex_slip + cex_slip) * 1e4 + GAS / N * 1e4, abs=1e-9)
