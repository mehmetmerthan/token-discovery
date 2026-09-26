"""Independent unit reproductions of findings 5-16 (docs/independent-audit-2026-09-25.md s.3).

Written from the code, not from audit2's tests. Every test asserts what the CURRENT code does; the
docstring says why that is (or is not) a defect. Offline; nothing under arbsim/ is modified.

Run: venv/Scripts/python.exe -m pytest -q -o addopts="" -p no:cacheprovider audit3/review/findings16/test_findings_5_to_16.py
"""
from __future__ import annotations

import asyncio
import json
import math
import sys
from dataclasses import replace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from arbsim.config import Config  # noqa: E402
from arbsim.core.amm import Side, amount_out, apply_swap, spot_price  # noqa: E402
from arbsim.core.costs import SWAP_GAS_UNITS, CostLedger  # noqa: E402
from arbsim.core.models import Direction, Strategy  # noqa: E402
from arbsim.core.orderbook import Level, OrderBook  # noqa: E402
from arbsim.core.profit import RoundTrip  # noqa: E402
from arbsim.exchanges.kucoin import KuCoinClient  # noqa: E402
from arbsim.sim.bookmemory import BookMemory  # noqa: E402
from arbsim.sim.bot import RouteBot  # noqa: E402
from arbsim.sim.checkpoint import Checkpointer  # noqa: E402
from arbsim.sim.drift import ExecutionDrift  # noqa: E402
from arbsim.sim.execution import MarketView, execute_taker_cycle  # noqa: E402
from arbsim.sim.portfolio import Inventory, rotate  # noqa: E402
from tests.factories import make_book, make_chain_token, make_pool, make_route  # noqa: E402


def asks_book(levels, bids=((1.0, 1.0),), sequence=0, symbol="TKN-USDT"):
    return OrderBook(symbol=symbol, bids=tuple(Level(p, s) for p, s in bids),
                     asks=tuple(Level(p, s) for p, s in levels), timestamp_ms=1, sequence=sequence)


# ---------------------------------------------------------------- F5 inventory at cost
class TestF5InventoryAtCost:
    def test_token_quantity_is_constant_and_never_revalued(self):
        """A bid moves notional from dex_token to cex_token and an ask the reverse, at the trade's own
        price: the token *quantity* held is constant (balanced cycle) and its USD label never changes
        with the market. A 50% price fall leaves every bucket and every report figure unchanged."""
        bot = RouteBot(make_route(), Config())
        inv = bot.inventory
        token_usd_before = inv.cex_token_usd + inv.dex_token_usd
        bot._spend_inventory(bid=True, notional=100.0)   # traded at price 2.0
        bot._spend_inventory(bid=False, notional=40.0)   # traded at price 1.0 (price halved)
        assert inv.cex_token_usd + inv.dex_token_usd == pytest.approx(token_usd_before)
        assert not any("price" in name for name in vars(inv))  # nothing stores a mark price


# ---------------------------------------------------------------- F6 own impact reconciled
def _impact_bot():
    config = Config()
    config.execution.model_book_memory = False
    config.execution.model_drift = False
    route = make_route(pool=make_pool(price_native=2.0, price_usd=2.0, reserve_base=200_000.0))
    return RouteBot(route, config)


class TestF6OwnImpactForgotten:
    def test_gap_closing_move_clears_our_swap_then_a_reversion_is_priced_without_it(self):
        """We sold 2,000 tokens into a 200k-token pool (about -2% on spot). The next chain read shows
        the pool 2.5% lower (the gap closed by other flow): our swap is dropped. When the pool then
        reverts to 2.0, the next sell is priced on the observed pool as if our swap never happened,
        although the 2,000 tokens we 'sold' would still weigh on it. With the swap kept (as the
        replays keep it, 2,000 s half-life) the same sell would get less."""
        bot = _impact_bot()
        start = make_pool(price_native=2.0, price_usd=2.0, reserve_base=200_000.0).to_pool()
        trip = RoundTrip(label="t")
        trip.dex_swap = (Side.SELL_BASE, 2_000.0)
        bot._remember_cycle(trip, asks_book([(2.1, 1.0)]), None, start, 1_000.0)
        before, after = bot._impact_anchor
        assert (after / before - 1) * 1e4 == pytest.approx(-198.0, abs=3.0)
        lower = make_pool(price_native=2.0 * 0.975, price_usd=2.0 * 0.975, reserve_base=200_000.0).to_pool()
        bot._reconcile_own_impact(lower, 1_006.0)
        assert bot._pending_swaps == [] and bot.stats.own_impact_reconciled == 1
        reverted = start
        priced = bot._pricing_pool(reverted, Side.SELL_BASE, 1_012.0)
        assert priced is reverted
        kept = apply_swap(reverted, 2_000.0 * 0.5 ** (12.0 / 2_000.0), Side.SELL_BASE)[0]
        out_engine = amount_out(priced, 1_000.0, Side.SELL_BASE)
        out_kept = amount_out(kept, 1_000.0, Side.SELL_BASE)
        assert out_engine > out_kept
        assert (out_engine / out_kept - 1) * 1e4 == pytest.approx(200.0, abs=5.0)


# ---------------------------------------------------------------- F7 / F8 book memory relocation
def bids_book(levels, sequence):
    return OrderBook(symbol="TKN-USDT", bids=tuple(Level(p, s) for p, s in levels),
                     asks=(Level(9.0, 1_000.0),), timestamp_ms=1, sequence=sequence)


def take_top_bid(memory, book, now, owner="A"):
    fill = book.sell_base(book.bids[0].size)
    memory.record("TKN-USDT", "bids", fill, now, book, owner=owner)
    return fill


class TestF7MovedOrderWithChangedSize:
    def test_moved_order_one_token_smaller_is_eaten_whole_again(self):
        """We took a 5,000-token bid at 0.0020. It reappears one tick lower at 4,999 tokens (the owner
        re-quoted, or someone else took one token). Exact-size identity fails, so the memory treats it
        as new liquidity and the whole 4,999 is available to be taken a second time."""
        memory = BookMemory()
        take_top_bid(memory, bids_book([(0.0020, 5_000.0), (0.0015, 1e6)], 1), 100.0)
        moved = bids_book([(0.00199, 4_999.0), (0.0015, 1e6)], 2)
        levels = {l.price: l.size for l in memory.effective(moved, 106.0).bids}
        assert levels[0.00199] == 4_999.0
        assert memory.relocated == 0
        moved_exact = bids_book([(0.00199, 5_000.0), (0.0015, 1e6)], 2)
        memory2 = BookMemory()
        take_top_bid(memory2, bids_book([(0.0020, 5_000.0), (0.0015, 1e6)], 1), 100.0)
        levels2 = {l.price: l.size for l in memory2.effective(moved_exact, 106.0).bids}
        assert 0.00199 not in levels2 and memory2.relocated == 1


class TestF8BindsToStranger:
    def test_cancelled_order_binds_to_a_different_makers_same_size_level(self):
        """Our taken 1,000-token bid at 0.0020 is cancelled; another maker posts 1,000 tokens at 0.0018
        (a common round size). The memory binds to it and refuses it, and keeps refusing it every time
        it re-quotes, beyond the 300 s relocation window."""
        memory = BookMemory()
        take_top_bid(memory, bids_book([(0.0020, 1_000.0), (0.0015, 1e6)], 1), 100.0)
        price = 0.0018
        for tick in range(1, 101):  # 600 s of a stranger re-quoting one tick lower every 6 s
            book = bids_book([(price, 1_000.0), (0.0015, 1e6)], 1 + tick)
            levels = {l.price: l.size for l in memory.effective(book, 100.0 + 6.0 * tick).bids}
            assert price not in levels
            price = round(price - 0.000001, 9)
        assert memory.relocated == 1 and memory.relocation_hops == 100


# ---------------------------------------------------------------- F9 screen repeat guard
class TestF9ScreenRepeatGuard:
    def _traded_bot(self):
        pool = make_pool(price_native=2.0, price_usd=2.0, reserve_base=5_000_000.0, chain_id="bsc")
        route = make_route(pool=pool, gas_usd=0.006)
        route.cex_volume_24h_usd = 50_000_000.0
        bot = RouteBot(route, Config())
        chain_pool = pool.to_pool()
        t = 1_000_000.0
        bot.started_at = t - 3_600.0
        book1 = make_book(mid=2.08, size_per_level=20_000.0, sequence=1)
        assert bot.evaluate(chain_pool, book1, None, 1.0, t, price_source="chain") == []
        bot.observe_chain(t + 6.0, chain_pool)
        book2 = make_book(mid=2.08, size_per_level=20_000.0, sequence=2)
        records = bot.evaluate(chain_pool, book2, None, 1.0, t + 12.0, price_source="chain")
        assert len(records) == 1 and bot.last_trade_reference == pytest.approx(2.0)
        return bot, pool, t

    def test_feed_equal_to_the_trade_time_chain_price_blocks_a_moved_chain(self):
        """After the trade the feed catches up to 2.0 (the chain price the trade used) while the chain
        itself has moved to 1.95 and the CEX bid still sits 400 bps above it. The screen compares the
        feed with the chain's trade-time price, calls it a stale repeat and never evaluates."""
        bot, pool, t = self._traded_bot()
        feed = pool.to_pool()  # 2.0
        signal = bot.screen(feed, top_bid=2.028, top_ask=2.029, bridge_price_usd=1.0, now=t + 18.0)
        assert signal.reason == "stale repeat" and not signal.needs_execution
        assert bot._reference_has_moved(1.95)  # the chain-side guard evaluate() applies would pass

    def test_lagging_feed_passes_the_screen_even_when_the_chain_did_not_move(self):
        """Conversely a feed still showing an older price (1.97) passes the screen although the chain
        is exactly where it was at the trade: the screen guard neither protects nor is needed; only
        the evaluate-side (chain vs chain) guard is meaningful."""
        bot, pool, t = self._traded_bot()
        feed = replace(pool, price_native=1.97, price_usd=1.97,
                       reserve_quote=pool.reserve_base * 1.97).to_pool()
        signal = bot.screen(feed, top_bid=2.05, top_ask=2.051, bridge_price_usd=1.0, now=t + 18.0)
        assert signal.needs_execution and signal.reason == "taker edge"
        assert not bot._reference_has_moved(2.0)


# ---------------------------------------------------------------- F10 believability ceiling / thin favourable draw
class TestF10:
    def test_one_implausible_screen_edge_lifts_the_outcome_ceiling(self):
        """screen() adds the edge to spread_samples before rejecting it as implausible, and the
        believability check uses spread_samples.maximum (every value ever added)."""
        route = make_route(pool=make_pool(price_native=2.0, reserve_base=5_000_000.0))
        bot = RouteBot(route, Config())
        pool = route.pool.to_pool()
        for _ in range(80):
            bot.screen(pool, 2.0 * 1.004, 2.0 * 1.0045, 1.0, 1e9)  # 40 bps edges
        trip = RoundTrip(label="x")
        trip.notional_usd = 100.0
        trip.spend(100.0, "cex_market_buy_token")
        trip.receive(100.0 * 1.03, "dex_sell_token")  # realised 300 bps, far above any gap seen
        trip.ledger.cex_fees_usd = 0.4
        assert not bot._outcome_is_believable(trip, Direction.BUY_DEX_SELL_CEX)
        bot.screen(pool, 2.0 * 1.30, 2.0 * 1.301, 1.0, 1e9)  # one 3,000 bps bad tick
        assert bot.stats.rejected_implausible_edge == 1
        assert bot.spread_samples.maximum == pytest.approx(3_000.0)
        assert bot._outcome_is_believable(trip, Direction.BUY_DEX_SELL_CEX)

    def test_a_single_favourable_followup_credits_a_gain(self):
        drift = ExecutionDrift(latency_seconds=2.0, seed=0)
        drift.observe(0.0, 1.0)
        drift.open_gap(0.0, 1.0, +1)      # gap closes if the pool rises
        drift.observe(6.0, 0.996)         # it fell 40 bps: widened
        draw = drift.draw_bps()
        assert draw == pytest.approx(40.0 * math.sqrt(2.0 / 6.0), rel=1e-6) and draw > 0


# ---------------------------------------------------------------- F11 / F12 deposits and settlement bucket
class TestF11F12Deposits:
    def test_deposit_is_charged_the_route_swap_gas(self):
        """rotate() charges route.gas_usd for a deposit; route.gas_usd is eth_gasPrice x
        SWAP_GAS_UNITS (150,000). An ERC-20 transfer is ~50-65k gas, a native transfer 21k."""
        route = make_route(gas_usd=0.15)
        route.quote_chain_token = make_chain_token(symbol="USDT")
        inv = Inventory(dex_quote_usd=500.0)
        out = rotate(route, inv, "dex_quote_usd", "cex_settlement_usd", 250.0, Config(), CostLedger(), 1.0, now=None)
        assert out.ok and out.cost_usd == 0.15 and SWAP_GAS_UNITS == 150_000
        # F12: the gas leaves no bucket: the full 250 arrives, total inventory unchanged
        assert inv.cex_settlement_usd == 250.0 and inv.total_usd == 500.0

    def test_profit_of_a_bid_is_credited_to_the_exchange_bucket(self):
        """_settle adds profit to cex_settlement_usd for every side; a bid's proceeds (and profit)
        physically land on chain (dex_quote). Totals are right; only sizing sees the wrong bucket."""
        bot = RouteBot(make_route(), Config())
        inv = bot.inventory
        dex_quote_before, cex_before = inv.dex_quote_usd, inv.cex_settlement_usd
        bot._spend_inventory(bid=True, notional=100.0)
        inv.cex_settlement_usd = max(0.0, inv.cex_settlement_usd + 0.5)  # the _settle line
        assert inv.dex_quote_usd == dex_quote_before + 100.0
        assert inv.cex_settlement_usd == cex_before - 100.0 + 0.5


# ---------------------------------------------------------------- F13 withdrawFeeRate
class TestF13WithdrawFeeRate:
    def test_rate_is_not_parsed_and_not_charged(self):
        class StubHttp:
            async def get_json(self, url, use_cache=True, **kw):
                return {"data": [{"currency": "USDT", "fullName": "Tether", "chains": [{
                    "chainId": "eth", "contractAddress": "0xdac17f958d2ee523a2206206994597c13d831ec7",
                    "withdrawalMinFee": "5.5", "withdrawFeeRate": "0.002", "withdrawalMinSize": "10",
                    "isWithdrawEnabled": True, "isDepositEnabled": True}]}]}

        token = asyncio.run(KuCoinClient(StubHttp()).fetch_currencies())["USDT"].tokens["eth"]
        assert token.withdrawal_fee == 5.5
        assert not any("rate" in f for f in token.__dataclass_fields__)
        route = make_route()
        route.quote_chain_token = token
        for amount in (250.0, 5_000.0):
            out = rotate(route, Inventory(cex_settlement_usd=10_000.0), "cex_settlement_usd", "dex_quote_usd",
                         amount, Config(), CostLedger(), 1.0, now=None, preview=True)
            assert out.cost_usd == 5.5  # max(5.5, 0.2% x 5,000 = 10) would be $10 at $5,000


# ---------------------------------------------------------------- F14 checkpoint append
class TestF14Checkpoint:
    def test_second_run_appends_to_the_first_runs_trades(self, tmp_path):
        class Rec:
            def __init__(self, i):
                self.i = i

            def as_dict(self):
                return {"trade": self.i}

        with Checkpointer(tmp_path) as cp:
            cp.record_trades([Rec(1), Rec(2)])
        assert not (tmp_path / "run.lock").exists()  # the lock is released at close
        with Checkpointer(tmp_path) as cp:
            cp.record_trades([Rec(3)])
        lines = (tmp_path / "trades.jsonl").read_text().splitlines()
        assert [json.loads(l)["trade"] for l in lines] == [1, 2, 3]


# ---------------------------------------------------------------- F15 scanner zero reserves
class TestF15ScannerZeroReserves:
    def test_zero_liquidity_pool_raises_out_of_evaluate_size(self):
        from scripts.scan_venues import DexLeg, evaluate_size
        book = make_book(mid=1.0, size_per_level=1_000.0)
        leg = DexLeg.from_liquidity(0.0, 1.0, 0.0025, 0.0)
        with pytest.raises(ValueError, match="reserves must be positive"):
            evaluate_size("buy_cex_sell_dex", book, 100.0, 0.001, leg, 0.01)


# ---------------------------------------------------------------- F16 hand-computed cycles
class TestF16HandComputed:
    def test_two_point_buy_cex_sell_dex_to_the_cent(self):
        pool_d = make_pool(price_native=2.0, price_usd=2.0, reserve_base=100_000.0, fee=0.0025, chain_id="bsc")
        route = make_route(pool=pool_d, gas_usd=0.006)
        route.cex_taker_fee = 0.003   # class-3 market
        route.cex_maker_fee = 0.003
        book = asks_book([(1.96, 20.0), (1.97, 1_000.0)], bids=((1.95, 1_000.0),))
        view = MarketView(route, pool_d.to_pool(), book, None, 1.0)
        trip = execute_taker_cycle(view, Direction.BUY_CEX_SELL_DEX, 100.0, Config())
        # by hand: 20 tokens at 1.96 = 39.20; 60.80/1.97 = 30.86294 tokens; fee 0.3% x 0.8 = 0.24%
        tokens = 20.0 + 60.80 / 1.97
        cex_cost = 100.0 * (1 + 0.0024)
        x = tokens * (1 - 0.0025)
        dex_out = 200_000.0 * x / (100_000.0 + x)
        expected = dex_out - cex_cost - 0.006
        assert trip.profit_usd == pytest.approx(expected, abs=0.005)

    def test_triangular_buy_dex_sell_cex_buys_the_bridge_back(self):
        pool_d = make_pool(quote_symbol="WBNB", price_native=0.004, price_usd=2.0, reserve_base=100_000.0,
                           fee=0.0025, chain_id="bsc")
        route = make_route(strategy=Strategy.TRIANGULAR, pool=pool_d, bridge_symbol="BNB-USDT", gas_usd=0.006)
        route.cex_taker_fee = route.cex_maker_fee = 0.002
        route.bridge_taker_fee = route.bridge_maker_fee = 0.001
        token_book = asks_book([(2.10, 1_000.0)], bids=((2.05, 1_000.0),))
        bridge_book = asks_book([(500.5, 100.0)], bids=((500.0, 100.0),), symbol="BNB-USDT")
        view = MarketView(route, pool_d.to_pool(), token_book, bridge_book, 500.25)
        trip = execute_taker_cycle(view, Direction.BUY_DEX_SELL_CEX, 100.0, Config())
        bnb_in = 100.0 / 500.25
        x = bnb_in * (1 - 0.0025)
        tokens = 100_000.0 * x / (400.0 + x)
        usdt_in = tokens * 2.05 * (1 - 0.0016)
        usdt_out_bridge = bnb_in * 500.5 * (1 + 0.0008)
        expected = usdt_in - usdt_out_bridge - 0.006
        assert trip.profit_usd == pytest.approx(expected, abs=0.005)
        assert [l["leg"] for l in trip.legs] == ["gas", "dex_buy_token", "cex_market_sell_token", "cex_market_buy_bridge"]
