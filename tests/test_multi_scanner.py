"""The scanner end to end, on fake venues and a fake clock."""

from __future__ import annotations

import asyncio

import pytest

from arbsim.core.orderbook import OrderBook
from arbsim.live.cycle import Direction
from arbsim.multi.chain import PoolState, QuoteAnswer
from arbsim.multi.paper import Latency, PaperSettings
from arbsim.multi.scanner import Scanner, make_config
from arbsim.multi.store import Store
from arbsim.multi.universe import USDT_BSC

WOD = "0x0000000000000000000000000000000000000001"  # below BSC-USD: token0
POOL = "0x00000000000000000000000000000000000000aa"
RULES = {"symbol": "WOD-USDT", "baseCurrency": "WOD", "quoteCurrency": "USDT", "baseIncrement": "0.1",
         "quoteIncrement": "0.000001", "priceIncrement": "0.000001", "baseMinSize": "1", "quoteMinSize": "0.1",
         "minFunds": "0.1", "enableTrading": True}


def spec(**over) -> dict:
    base = {"route_id": "kucoin:WOD-USDT:bsc:" + POOL, "venue": "kucoin", "symbol": "WOD-USDT", "base": "WOD",
            "chain": "bsc", "dex": "pancakeswap", "pool": POOL, "kind": "v3", "pool_factory": "0xf", "fee_bps": 1.0,
            "base_address": WOD, "quote_address": USDT_BSC, "quote_symbol": "USDT", "quote_kind": "usdt",
            "strategy": "two_point", "bridge_symbol": "", "base_decimals": 18, "quote_decimals": 18,
            "tvl_usd": 400_000.0, "cex_taker_fee": 0.003, "cex_maker_fee": 0.003, "tradable": True,
            "offlist": [], "rules": RULES}
    base.update(over)
    return base


class Clock:
    def __init__(self) -> None:
        self.t = 1_790_000_000.0

    def __call__(self) -> float:
        return self.t

    async def sleep(self, dt: float) -> None:
        self.t += max(0.0, dt)
        await asyncio.sleep(0)


class Books:
    def __init__(self, books: dict) -> None:
        self.books = books

    def book(self, symbol: str):
        got = self.books.get(symbol)
        return (got, 0.1, "push") if got is not None else None


class Reader:
    """The pool at a fixed price; the quoter answers at that price, no impact."""

    def __init__(self, clock: Clock, price01: float) -> None:
        self.clock, self.price01 = clock, price01
        self.latest: dict = {}
        self.asked = 0

    def quotable(self, key) -> bool:
        return True

    async def read(self, keys) -> int:
        for key in keys:
            self.latest[key.address] = PoolState(key, 1, self.clock(), self.price01)
        return 1

    async def quote(self, requests):
        self.asked += len(requests)
        out = []
        for r in requests:
            if r.token_in.lower() == r.key.token1:   # USDT in, WOD out
                amount = int(r.amount_in_raw / self.price01)
            else:
                amount = int(r.amount_in_raw * self.price01)
            out.append(QuoteAnswer(amount_out_raw=amount, price01_after=self.price01 * 1.0001, block=1))
        return out


class Rpc:
    async def gas_price(self, chain: str) -> int:
        return 50_000_000


def book(bid: float, ask: float, size: float = 1_000_000.0, symbol: str = "WOD-USDT") -> OrderBook:
    return OrderBook.from_raw(symbol, [[str(bid), str(size)]], [[str(ask), str(size)]])


def scanner_for(tmp_path, wod_book: OrderBook, price01: float = 0.0056):
    clock = Clock()
    store = Store(tmp_path / "s.db")
    books = Books({"WOD-USDT": wod_book, "BNB-USDT": book(600.0, 600.1, symbol="BNB-USDT")})
    reader = Reader(clock, price01)
    scanner = Scanner(store=store, books=books, reader=reader, rpc=Rpc(), settings=PaperSettings(),
                      latency=Latency(), config=make_config(), clock=clock, sleep=clock.sleep, out=lambda s: None)
    scanner.load([spec()])
    return scanner, store, clock, reader


def test_a_gap_is_decided_traded_on_paper_and_landed(tmp_path):
    # the book bids 125 bps above the pool: buy on chain, sell on KuCoin
    scanner, store, clock, reader = scanner_for(tmp_path, book(0.00567, 0.00568))
    stats = asyncio.run(scanner.run(until=clock() + 5.0, heartbeat_s=1e9))
    trades = store.paper_trades()
    assert stats.booked == 1 and len(trades) == 1, "the route waits out its cycle and cooldown"
    t = trades[0]
    assert t["direction"] == Direction.BUY_DEX_SELL_CEX and t["notional"] == 150.0  # the deepest size pays most
    assert not t["reverted"] and not t["exposed"]
    # nothing moved, so the landing is the decision -- plus the base the size
    # increment rounded off the hedge, which the decision leaves out and a
    # landed cycle books at the market (as CycleRunner books its residue)
    assert t["decided"] <= t["delivered"] <= t["decided"] + 0.001
    assert t["robust"] == pytest.approx(t["delivered"], rel=1e-9)
    assert t["detail"]["hedge_filled_share"] == 1.0
    assert scanner.footprints.shift, "our swap's move stays on the pool"
    store.close()


def test_no_trade_inside_the_condition(tmp_path):
    scanner, store, clock, reader = scanner_for(tmp_path, book(0.005605, 0.005615))   # 9 bps: under the fees
    stats = asyncio.run(scanner.run(until=clock() + 4.0, heartbeat_s=1e9))
    assert stats.booked == 0 and reader.asked == 0 and stats.observed > 0
    rows = store.observations()
    assert rows and rows[0]["seconds"] >= 3
    store.close()


def test_a_gap_above_the_cap_is_never_traded(tmp_path):
    scanner, store, clock, reader = scanner_for(tmp_path, book(0.0070, 0.0071))   # 25%: a different asset
    stats = asyncio.run(scanner.run(until=clock() + 4.0, heartbeat_s=1e9))
    assert stats.booked == 0 and reader.asked == 0
    assert store.observations()[0]["detail"]["capped"] >= 3
    store.close()


def test_an_offlist_route_is_watched_but_not_traded(tmp_path):
    scanner, store, clock, reader = scanner_for(tmp_path, book(0.00567, 0.00568))
    scanner.load([spec(offlist=["KuCoin deposits closed on BEP20"])])
    stats = asyncio.run(scanner.run(until=clock() + 4.0, heartbeat_s=1e9))
    assert stats.booked == 0 and stats.observed > 0
    store.close()


def test_the_heartbeat_says_what_its_dollars_sum(tmp_path):
    said = []
    scanner, store, clock, reader = scanner_for(tmp_path, book(0.00567, 0.00568))
    scanner.out = said.append
    stats = asyncio.run(scanner.run(until=clock() + 5.0, heartbeat_s=1e9))
    scanner.heartbeat(clock())
    assert stats.delivered_by.get("tradable") == pytest.approx(stats.delivered_usd)
    assert "delivered tradable $" in said[-1] and "watched $0.00" in said[-1] and "off the list $0.00" in said[-1]
    store.close()
