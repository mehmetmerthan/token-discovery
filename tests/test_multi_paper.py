"""Paper trades: decided as the trader decides, priced at our latency."""

from __future__ import annotations

import math
from decimal import Decimal

import pytest

from arbsim.core.orderbook import OrderBook
from arbsim.live.cycle import Direction
from arbsim.live.once import quote_raw_for_usd, raw_from_units, sale_size
from arbsim.multi.paper import (
    BridgeLeg,
    Footprints,
    PaperSettings,
    PaperTrade,
    adjusted_out,
    amount_in_for,
    hedge,
    land,
    land_triangular,
    settle,
    slippage_bps,
    triangular_executable,
    walk,
)
from tests.live_fakes import loose_rules

E18 = 10**18


def book(bids, asks, symbol="POP-USDT") -> OrderBook:
    return OrderBook.from_raw(symbol, [[str(p), str(s)] for p, s in bids], [[str(p), str(s)] for p, s in asks])


def trade(direction=Direction.BUY_DEX_SELL_CEX, **over) -> PaperTrade:
    base = dict(route_id="r", t=0.0, direction=direction, notional=10.0, amount_in_raw=10 * E18,
                quoted_out_raw=1000 * E18, hedge_size=Decimal(1000), limit=Decimal("0.0102"), cex_price=0.0103,
                decided_usd=0.2, gas_usd=0.006, taker_fee=0.0024, base_decimals=18, quote_decimals=18,
                slippage_bps=19)
    base.update(over)
    return PaperTrade(**base)


def test_amounts_are_the_ones_price_opportunity_asks_for():
    rules = loose_rules()
    assert amount_in_for(Direction.BUY_DEX_SELL_CEX, 20.0, 0.01, rules, 18, 18) == quote_raw_for_usd(20.0, 1.0, 18)
    assert amount_in_for(Direction.BUY_CEX_SELL_DEX, 20.0, 0.01, rules, 18, 6) == raw_from_units(
        sale_size(20.0, 0.01, rules), 18)
    assert amount_in_for(Direction.BUY_CEX_SELL_DEX, 20.0, 0.0, rules, 18, 6) == 0


def test_the_swap_minimum_is_the_decided_profit_above_the_floor():
    assert slippage_bps(0.035, 0.01, 10.0, 50) == 25      # 2.5 cents of room on $10
    assert slippage_bps(5.0, 0.01, 10.0, 50) == 50        # capped
    assert slippage_bps(0.0105, 0.01, 10.0, 50) == 1      # at least 1 bp
    assert slippage_bps(None, 0.01, 10.0, 50) == 1


def test_the_ladder_stops_at_the_cap():
    assert PaperSettings(max_notional=40.0).notionals() == [10.0, 15.0, 20.0, 30.0]


def test_an_ioc_takes_only_inside_its_limit_and_the_rest_is_walked_out():
    b = book(bids=[(0.0105, 500), (0.0104, 300), (0.0101, 1000)], asks=[(0.0106, 100)])
    filled, funds, taken = walk(b, "sell", Decimal(1000), Decimal("0.0102"))
    assert filled == 800 and funds == Decimal("5.25") + Decimal("3.12") and len(taken) == 2
    result = hedge(b, "sell", Decimal(1000), Decimal("0.0102"))
    assert result.filled == 800 and result.residual == 200
    assert result.unwind_funds == Decimal(200) * Decimal("0.0101")
    assert [round(q) for _, q in result.taken] == [500, 300, 200]


def test_a_remainder_the_book_cannot_hold_is_valued_at_its_last_level():
    b = book(bids=[(0.0105, 100)], asks=[(0.0106, 100)])
    result = hedge(b, "sell", Decimal(300), Decimal("0.0102"))
    assert result.filled == 100 and result.unwind_funds == Decimal(200) * Decimal("0.0105")


def test_a_book_empty_on_the_hedges_side_sends_the_rest_back_through_the_pool():
    # bought 1,000 tokens for 10 USDT, and the bids are gone: the tokens are
    # not worth nothing -- the pool takes them back at the swap's price less 2%
    bought = land(trade(), 1000 * E18, book(bids=[], asks=[(0.0106, 100)]), loose_rules())
    assert bought.filled_share == 0.0 and bought.residual_base == 1000
    assert bought.delivered_usd == pytest.approx(1000 * 0.01 * 0.98 * (1 - 0.0024) - 10 - 0.006)
    # sold 1,000 on chain for 10 USDT and the asks are gone: bought back from the pool at 2% more
    sold = land(trade(Direction.BUY_CEX_SELL_DEX, amount_in_raw=1000 * E18, quoted_out_raw=10 * E18,
                      limit=Decimal("0.0104")), 10 * E18, book(bids=[(0.0098, 100)], asks=[]), loose_rules())
    assert sold.delivered_usd == pytest.approx(10 - 1000 * 0.01 * 1.02 * (1 + 0.0024) - 0.006)


def test_a_buy_on_chain_hedged_in_full_delivers_what_was_decided():
    # spent 10 USDT, got 1000 tokens, sold them at 0.0105 less the fee, less gas
    t = trade()
    b = book(bids=[(0.0105, 5000)], asks=[(0.0106, 5000)])
    got = land(t, 1000 * E18, b, loose_rules())
    assert not got.reverted and got.residual_usd == 0 and got.filled_share == 1.0
    assert got.delivered_usd == pytest.approx(1000 * 0.0105 * (1 - 0.0024) - 10 - 0.006)


def test_a_pool_that_moved_past_the_minimum_reverts_for_the_gas():
    t = trade(slippage_bps=19)                                # minimum 998.1 of a 1,000 quote
    b = book(bids=[(0.0105, 5000)], asks=[(0.0106, 1)])
    assert not land(t, 9982 * 10**17, b, loose_rules()).reverted   # 18 bps under
    got = land(t, 998 * E18, b, loose_rules())                     # 20 bps under
    assert got.reverted and got.delivered_usd == -0.006


def test_a_thin_book_at_the_hedge_leaves_an_exposure_priced_by_walking_out():
    t = trade()
    b = book(bids=[(0.0105, 400), (0.0090, 5000)], asks=[(0.0106, 1)])
    got = land(t, 1000 * E18, b, loose_rules())
    assert got.residual_base == 600 and got.residual_usd == pytest.approx(600 * 0.0103)
    expected = (400 * 0.0105 + 600 * 0.0090) * (1 - 0.0024) - 10 - 0.006
    assert got.delivered_usd == pytest.approx(expected)
    settled = settle(t, got, None, dust_usd=0.50)
    assert settled.exposed and settled.hedge_filled_share == pytest.approx(0.4)


def test_a_sale_on_chain_buys_back_the_same_size():
    t = trade(Direction.BUY_CEX_SELL_DEX, amount_in_raw=1000 * E18, quoted_out_raw=10 * E18,
              hedge_size=Decimal(1000), limit=Decimal("0.0099"), cex_price=0.0098)
    b = book(bids=[(0.0097, 1)], asks=[(0.0098, 5000)])
    got = land(t, 10 * E18, b, loose_rules())
    assert got.delivered_usd == pytest.approx(10 - 1000 * 0.0098 * (1 + 0.0024) - 0.006)


def test_more_delivered_than_the_ceiling_stays_in_the_wallet():
    t = trade()
    b = book(bids=[(0.0105, 5000)], asks=[(0.0106, 1)])
    got = land(t, 1020 * E18, b, loose_rules())  # 2% above the quote; the hedge sells 1% above at most
    sold = 1010
    assert got.delivered_usd == pytest.approx(sold * 0.0105 * (1 - 0.0024) + 10 * 0.0103 - 10 - 0.006)


def test_the_slower_pricing_is_kept_beside_the_first():
    t = trade()
    first = land(t, 1000 * E18, book(bids=[(0.0105, 5000)], asks=[(0.0106, 1)]), loose_rules())
    slow = land(t, 999 * E18, book(bids=[(0.0100, 5000)], asks=[(0.0106, 1)]), loose_rules())
    settled = settle(t, first, slow, dust_usd=0.5)
    assert settled.delivered_usd == first.delivered_usd and settled.robust_usd == slow.delivered_usd
    assert settled.robust_usd < 0 < settled.delivered_usd
    row = settled.as_row()
    assert row["delivered"] == first.delivered_usd and row["detail"]["slippage_bps"] == 19


def test_footprints_close_only_when_the_market_moves_our_way():
    f = Footprints()
    f.observe("p", 1.0)
    f.add("p", 0.002)                       # we pushed the price up 20 bps
    f.observe("p", 1.0 * math.exp(-0.001))  # the market fell: our footprint stands
    assert f.shift["p"] == pytest.approx(0.002)
    f.observe("p", 1.0 * math.exp(-0.001) * math.exp(0.0015))  # rose 15 bps: that much is absorbed
    assert f.shift["p"] == pytest.approx(0.0005)
    f.observe("p", 1.0 * math.exp(0.01))   # past it: gone
    assert "p" not in f.shift
    f.add("q", 0.003)
    assert f.base_shift("q", base_is_token0=True) == 0.003 and f.base_shift("q", base_is_token0=False) == -0.003


def test_a_quote_carries_our_footprint():
    assert adjusted_out(1000, Direction.BUY_DEX_SELL_CEX, 0.001) == int(1000 * math.exp(-0.001))
    assert adjusted_out(1000, Direction.BUY_CEX_SELL_DEX, 0.001) == int(1000 * math.exp(0.001))
    assert adjusted_out(1000, Direction.BUY_DEX_SELL_CEX, 0.0) == 1000


def test_a_triangular_cycle_needs_both_hedges_inside_their_limits():
    token = book(bids=[(0.0285, 10_000)], asks=[(0.0286, 10_000)], symbol="LONGXIA-USDT")
    bnb = book(bids=[(774.0, 10)], asks=[(774.5, 10)], symbol="BNB-USDT")
    pnl, size, limit, leg, problem = triangular_executable(
        Direction.BUY_CEX_SELL_DEX, dex_in=Decimal(350), dex_out=Decimal("0.013"), token_rules=loose_rules(),
        bridge_rules=loose_rules("BNB-USDT"), book=token, bridge_book=bnb, margin_bps=25.0, taker_fee=0.0024,
        bridge_fee=0.0008, gas_usd=0.006)
    assert problem == "" and size == 350 and leg.side == "sell" and leg.size == Decimal("0.013")
    assert pnl == pytest.approx(0.013 * 774.0 * (1 - 0.0008) - 350 * 0.0286 * (1 + 0.0024) - 0.006)
    thin = book(bids=[(774.0, 0.001)], asks=[(774.5, 10)], symbol="BNB-USDT")
    pnl, *_, problem = triangular_executable(
        Direction.BUY_CEX_SELL_DEX, dex_in=Decimal(350), dex_out=Decimal("0.013"), token_rules=loose_rules(),
        bridge_rules=loose_rules("BNB-USDT"), book=token, bridge_book=thin, margin_bps=25.0, taker_fee=0.0024,
        bridge_fee=0.0008, gas_usd=0.006)
    assert pnl is None and "BNB-USDT" in problem


def test_a_triangular_landing_prices_both_legs():
    t = trade(Direction.BUY_CEX_SELL_DEX, amount_in_raw=350 * E18, quoted_out_raw=13 * 10**15,
              hedge_size=Decimal(350), limit=Decimal("0.0287"), cex_price=0.0286, slippage_bps=10)
    token = book(bids=[(0.0285, 10_000)], asks=[(0.0286, 10_000)], symbol="LONGXIA-USDT")
    bnb = book(bids=[(774.0, 10)], asks=[(774.5, 10)], symbol="BNB-USDT")
    leg = BridgeLeg("sell", Decimal("0.013"), Decimal("772"), 774.0, 0.0008)
    got = land_triangular(t, 13 * 10**15, token, bnb, loose_rules(), leg)
    assert got.delivered_usd == pytest.approx(0.013 * 774.0 * (1 - 0.0008) - 350 * 0.0286 * (1 + 0.0024) - 0.006)
    assert land_triangular(t, 12 * 10**15, token, bnb, loose_rules(), leg).reverted
