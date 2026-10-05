"""Step 6, the multi-route trader: its own parts, on fakes."""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal

import pytest

from arbsim.config import Config
from arbsim.core.orderbook import OrderBook
from arbsim.live import journal
from arbsim.live.kucoin_trade import OrderResult
from arbsim.live.safety import SafetyRails
from arbsim.multi.allocator import RoutePlan
from arbsim.multi.store import Store
from arbsim.multi.trader import MultiTrader, TraderSettings, WalletReader
from arbsim.multi.transfers import CONFIRMED, CREDITED, DEPOSIT, SENT, CurrencyFacts
from tests.live_fakes import loose_rules
from tests.test_multi_multicall import encode_results

WALLET = "0x" + "ab" * 20
WOD = "0x" + "01" * 20
RID = "kucoin:WOD-USDT:bsc:0xpool"


def book(bid: float, ask: float, symbol: str) -> OrderBook:
    return OrderBook.from_raw(symbol, [[str(bid), "1000000"]], [[str(ask), "1000000"]])


class Books:
    def __init__(self) -> None:
        self.books = {"WOD-USDT": book(0.00560, 0.00562, "WOD-USDT"), "BNB-USDT": book(770.0, 770.5, "BNB-USDT"),
                      "KCS-USDT": book(7.40, 7.41, "KCS-USDT")}
        self.symbols = []

    def book(self, symbol):
        got = self.books.get(symbol)
        return (got, 0.1, "push") if got is not None else None

    async def set_symbols(self, symbols):
        self.symbols = symbols


class Decider:
    def __init__(self) -> None:
        self.states, self.loaded, self.decisions = {}, [], []

    def load(self, specs):
        self.loaded = specs

    def symbols(self):
        return sorted({s["symbol"] for s in self.loaded})

    def config_for(self, spec):
        return Config()

    async def decide_routes(self, route_ids, now, caps):
        self.asked = (list(route_ids), dict(caps))
        return list(self.decisions)


class Cex:
    armed = False

    def __init__(self, trading=None) -> None:
        self.trading = trading or {"USDT": Decimal(300)}
        self.orders = []

    async def balances(self, account=None):
        return dict(self.trading) if account != "main" else {"KCS": Decimal("0.4")}

    async def symbol_rules(self, symbol, max_age=None):
        return loose_rules(symbol)

    async def place_limit_ioc(self, symbol, side, size, limit, client_id=None, closing=False):
        self.orders.append((symbol, side, size, limit))
        return OrderResult(order_id="", symbol=symbol, side=side, size=size, price=limit, dry=True)


class Executor:
    def __init__(self, transfers=None) -> None:
        self.transfers = transfers or []
        self.funds = None

    def open_transfers(self):
        return list(self.transfers)

    async def advance_all(self):
        return []

    def returns_due(self):
        return [t for t in getattr(self, "due", []) if not t.get("moved_back")]

    def mark_moved_back(self, transfer, amount, note):
        transfer["moved_back"] = str(amount)
        return transfer


class WalletRpc:
    """Multicall3 for the wallet: BNB first, then each token, at ``block``."""

    def __init__(self, block=100, bnb=10**16, tokens=(5 * 10**21, 20 * 10**18)) -> None:
        self.block, self.bnb, self.tokens = block, bnb, tokens
        self.calls = 0

    async def call(self, chain, to, data, block_tag="latest"):
        self.calls += 1
        answers = [(True, self.block.to_bytes(32, "big")), (True, self.bnb.to_bytes(32, "big"))]
        answers += [(True, amount.to_bytes(32, "big")) for amount in self.tokens]
        return encode_results(answers)


FACTS = {"WOD": CurrencyFacts(withdraw_enabled=True, deposit_enabled=True, withdraw_fee=Decimal(90),
                              withdraw_min=Decimal(180), deposit_min=Decimal(1), contract=WOD)}


class Funds:
    """KuCoin's quotas and currency record for WOD and USDT, as read."""

    def __init__(self, deposit_enabled=True, contract=WOD, deposit_min="1") -> None:
        self.deposit_enabled, self.contract, self.deposit_min = deposit_enabled, contract, deposit_min

    async def quotas(self, currency, chain="bsc"):
        return {"isWithdrawEnabled": True, "withdrawMinFee": "90", "withdrawMinSize": "180", "precision": 8}

    async def currency_chain(self, currency, chain="bsc"):
        contract = self.contract if currency == "WOD" else "0x55d398326f99059ff775485246999027b3197955"
        return {"chainId": "bsc", "isDepositEnabled": self.deposit_enabled, "depositMinSize": self.deposit_min,
                "contractAddress": contract}


def spec(**over) -> dict:
    base = {"route_id": RID, "venue": "kucoin", "symbol": "WOD-USDT", "base": "WOD", "chain": "bsc",
            "pool": "0xpool", "dex": "pancakeswap", "kind": "v3", "base_address": WOD, "base_decimals": 18,
            "quote_address": "0x55d398326f99059ff775485246999027b3197955", "quote_decimals": 18, "fee_bps": 1.0,
            "pool_factory": "0x0bfbcf9fa4f9c56b0f40a671ad40e0805a091865", "offlist": [], "tradable": True}
    base.update(over)
    return base


def trader_for(tmp_path, *, decider=None, cex=None, executor=None, rpc=None, settings=None, armed=False):
    store = Store(tmp_path / "s.db")
    store.upsert_routes([spec()])
    rails = SafetyRails(tmp_path / "live", armed=False)
    trader = MultiTrader(store=store, decider=decider or Decider(), cycle_runner=None, cex=cex or Cex(), evm=None,
                         rpc=rpc or WalletRpc(), books=Books(), executor=executor or Executor(), rails=rails,
                         config=Config(), settings=settings or TraderSettings(capital_usd=300.0), armed=armed,
                         wallet_address=WALLET, live_dir=tmp_path / "live", out=lambda s: None)
    return trader, store, rails


def row(**over) -> dict:
    base = {"route_id": RID, "symbol": "WOD-USDT", "base": "WOD", "group": "book:kucoin:WOD-USDT", "tradable": True,
            "offlist": [], "score": 0.02, "inventory": 200.0, "net_per_day": 4.0, "size": 34.0, "surviving": 66,
            "windows": 7, "tax_verified": True, "opportunities_per_day": 80.0, "taker_bps": 24.0,
            "cex_spread_bps": 18.0, "withdraw_fee_usd": 0.5, "rank": 1, "P": 6.0, "risk_rate": 0.01,
            "net_flow_per_day": 0.0}
    base.update(over)
    return base


def test_the_wallet_is_read_at_one_block_never_older_than_our_last_swap():
    rpc = WalletRpc(block=100)
    reader = WalletReader(rpc, WALLET)
    got = asyncio.run(reader.read({"USDT": ("0x55d398326f99059ff775485246999027b3197955", 18), "WOD": (WOD, 18)}))
    assert got == {"BNB": Decimal("0.01"), "USDT": Decimal(5000), "WOD": Decimal(20)}
    reader.min_block = 101
    with pytest.raises(RuntimeError, match="our last swap was in 101"):
        asyncio.run(reader.read({"USDT": ("0x55d398326f99059ff775485246999027b3197955", 18), "WOD": (WOD, 18)},
                                attempts=2))
    assert rpc.calls == 3


def test_a_fresh_list_is_allocated_and_a_stale_one_is_not(tmp_path):
    decider = Decider()
    trader, store, rails = trader_for(tmp_path, decider=decider)
    trader.allocate(time.time())
    assert trader.funded == {} and decider.loaded == [], "no list yet: nothing funded"
    store.write_scores(time.time(), [row()])
    trader.allocate(time.time())
    assert list(trader.funded) == [RID] and [s["route_id"] for s in decider.loaded] == [RID]
    assert store.meta("funded") is None, "a dry run holds nothing and writes no holdings"
    armed, _, _ = trader_for(tmp_path / "armed", decider=Decider(), armed=True)
    armed.store.write_scores(time.time(), [row()])
    armed.allocate(time.time())
    assert armed.store.meta("capital") == 300.0 and RID in armed.store.meta("funded")
    old = store.latest_scores()[0]
    funded_before = dict(trader.funded)
    trader.allocate(old + trader.settings.list_max_age_s + 60)
    assert trader.funded == funded_before, "a stale list changes nothing"
    store.close()


def test_a_route_with_money_in_transit_is_not_traded(tmp_path):
    decider = Decider()
    executor = Executor([{"currency": "USDT", "status": CONFIRMED, "kind": DEPOSIT}])
    trader, store, rails = trader_for(tmp_path, decider=decider, executor=executor)
    trader.specs = {RID: spec()}
    trader.funded = {RID: RoutePlan(route_id=RID, symbol="WOD-USDT", funded=True, token_usd=60.0,
                                    max_trade_usd=30.0)}
    assert asyncio.run(trader.trade_once(time.time())) is False
    assert not hasattr(decider, "asked"), "the decision is not even taken"
    executor.transfers = [{"currency": "USDT", "status": CREDITED, "kind": DEPOSIT}]
    asyncio.run(trader.trade_once(time.time()))
    assert decider.asked == ([RID], {RID: 30.0})
    executor.transfers = [{"currency": "BNB", "status": CONFIRMED, "kind": "withdraw"}]
    del decider.asked
    asyncio.run(trader.trade_once(time.time()))
    assert not hasattr(decider, "asked"), "gas on its way to the wallet: the reconciliation would meet it"
    executor.transfers = []
    trader.specs = {RID: spec(offlist=["KuCoin deposits closed on BEP20"])}
    asyncio.run(trader.trade_once(time.time()))
    assert not hasattr(decider, "asked"), "a route gone off the list is not traded"
    store.close()


def test_inventory_is_bought_one_trade_at_a_time_and_dry_when_unarmed(tmp_path):
    cex = Cex(trading={"USDT": Decimal(300)})
    trader, store, rails = trader_for(tmp_path, cex=cex, rpc=WalletRpc(tokens=(0, 0)))
    trader.specs = {RID: spec()}
    trader.funded = {RID: RoutePlan(route_id=RID, symbol="WOD-USDT", funded=True, token_usd=120.0,
                                    max_trade_usd=30.0)}
    balances = asyncio.run(trader.read_balances())
    assert asyncio.run(trader.inventory_orders(balances)) is True
    (symbol, side, size, limit), = cex.orders
    assert (symbol, side) == ("WOD-USDT", "buy")
    assert float(size) * 0.00561 == pytest.approx(50.0, rel=0.01)       # at most --max-trade ($50) an order
    assert limit == pytest.approx(Decimal("0.00562") * Decimal("1.0025"), rel=1e-4)  # the ask plus 25 bps
    # A dry order moves nothing, so the dry run keeps its own ledger: the
    # next rounds buy the rest of the shortfall once, not the same $50 again.
    while asyncio.run(trader.inventory_orders(asyncio.run(trader.read_balances()))):
        pass
    bought = sum(float(o[2]) for o in cex.orders) * 0.00561
    assert len(cex.orders) == 3 and bought == pytest.approx(120.0, abs=10.0)   # $50, $50, then the rest
    after = asyncio.run(trader.read_balances())
    assert after["kucoin USDT"] == Decimal(300) - sum(o[2] * o[3] for o in cex.orders)
    store.close()


def test_a_rehearsed_transfer_is_carried_in_the_dry_ledger(tmp_path):
    class Rehearsing(Executor):
        async def deposit(self, currency, token, decimals, amount, usd, purpose):
            return {"status": "rehearsed", "reason": "not armed: built and signed, not sent"}

    executor = Rehearsing()
    executor.funds = Funds()
    trader, store, rails = trader_for(tmp_path, executor=executor)
    trader.specs = {RID: spec()}
    trader.funded = {}
    asyncio.run(trader.rotate({"wallet WOD": Decimal(20000)}, time.time()))
    moved = trader.dry_moves["kucoin WOD"]
    assert moved > 0 and trader.dry_moves["wallet WOD"] == -moved
    balances = asyncio.run(trader.read_balances())
    assert balances["wallet WOD"] == Decimal(20) - moved and balances["kucoin WOD"] == moved
    store.close()


def test_the_daily_loss_limit_counts_price_moves(tmp_path):
    trader, store, rails = trader_for(tmp_path, settings=TraderSettings(capital_usd=300.0, max_daily_loss_usd=5.0))
    trader.specs = {RID: spec()}
    balances = {"wallet WOD": Decimal(10000), "kucoin USDT": Decimal(100)}
    trader.watch_the_day(trader.snapshot(balances))    # the day starts at $156.10
    assert not rails.is_halted()[0]
    trader.books.books["WOD-USDT"] = book(0.0050, 0.00502, "WOD-USDT")   # WOD falls 10.7%
    trader.watch_the_day(trader.snapshot(balances))
    halted, why = rails.is_halted()
    assert halted and "price moves included" in why
    store.close()


def test_latency_is_measured_from_the_cycles_own_events(tmp_path, monkeypatch):
    trader, store, rails = trader_for(tmp_path)
    events = []
    for offset in (0.0, 30.0, 60.0):
        events += [{"event": "decision", "t": 1000.0 + offset}, {"event": "tx_sent", "t": 1001.0 + offset,
                                                                  "label": "swap"},
                   {"event": "tx_outcome", "t": 1002.2 + offset, "label": "swap"},
                   {"event": "cycle_hedge_placed", "t": 1002.9 + offset}]
    for start in (1000.0, 1030.0, 1060.0):
        monkeypatch.setattr(journal, "recent", lambda since, s=start: [e for e in events if e["t"] >= since])
        trader.measure_latency(start)
    latency = store.meta("latency")
    assert latency["swap_s"] == pytest.approx(2.2) and latency["hedge_s"] == pytest.approx(2.9)
    assert latency["cycles"] == 3
    store.close()


def test_a_route_no_longer_funded_sends_its_wallet_tokens_back(tmp_path):
    trader, store, rails = trader_for(tmp_path)
    trader.specs = {RID: spec()}
    trader.funded = {}
    intent = trader.returning({"wallet WOD": Decimal(20000)}, busy=set(), facts=FACTS)
    assert intent is not None and intent.kind == DEPOSIT and intent.currency == "WOD"
    assert float(intent.amount) * 0.00561 == pytest.approx(100.0, rel=0.01)   # at most one --max-transfer
    assert intent.usd <= 100.0, "never a hair over the cap the rails hold it to"
    assert trader.returning({"wallet WOD": Decimal(20000)}, busy={"WOD"}, facts=FACTS) is None
    store.close()


def test_the_portfolio_counts_money_in_transit(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(journal, "event", lambda name, **fields: seen.append((name, fields)))
    executor = Executor([{"currency": "USDT", "status": "sent", "amount": "30", "kind": "withdraw"},
                         {"currency": "WOD", "status": "planned", "amount": "999", "kind": "deposit"}])
    trader, store, rails = trader_for(tmp_path, executor=executor)
    trader.value_the_portfolio({"wallet USDT": Decimal(10), "kucoin USDT": Decimal(60)})
    (name, fields), = [e for e in seen if e[0] == "portfolio"]
    # KuCoin took the withdrawal off its balance and the wallet has not got it
    # yet: it is still ours; a planned transfer has moved nothing
    assert fields["holdings"] == {"USDT": "100"} and fields["value_usd"] == pytest.approx(100.0)
    assert fields["transit"] == {"USDT": "30"}
    assert trader.first_snapshot is trader.last_snapshot
    store.close()


def test_holdings_short_of_the_capital_are_reported_once(tmp_path):
    said = []
    trader, store, rails = trader_for(tmp_path)
    trader.out = said.append
    trader.value_the_portfolio({"kucoin USDT": Decimal(57)})
    trader.value_the_portfolio({"kucoin USDT": Decimal(57)})
    assert len([s for s in said if "less than the $300.00 of --capital" in s]) == 1
    store.close()


def test_usdt_deposited_to_funding_is_moved_to_trading(tmp_path):
    class Funds:
        def __init__(self):
            self.calls = []

        async def flex_transfer(self, currency, amount, source, target, client_oid):
            self.calls.append((currency, amount, source, target))
            return {"dry": True, "fields": {}}

    executor = Executor()
    executor.funds = Funds()
    trader, store, rails = trader_for(tmp_path, executor=executor)
    trader.specs = {RID: spec()}
    assert asyncio.run(trader.sweep_funding({"funding USDT": Decimal("0.5")})) is False, "dust stays"
    assert asyncio.run(trader.sweep_funding({"funding USDT": Decimal(250)})) is True
    assert executor.funds.calls == [("USDT", Decimal(250), "MAIN", "TRADE")]
    balances = asyncio.run(trader.read_balances())
    assert balances["kucoin USDT"] == Decimal(550) and balances["funding USDT"] == Decimal(-250)  # the dry ledger
    store.close()



def test_money_in_transit_is_no_loss_and_a_price_missing_is_never_a_silent_pass(tmp_path):
    executor = Executor([{"currency": "USDT", "status": SENT, "amount": "100", "kind": "withdraw"}])
    trader, store, rails = trader_for(tmp_path, executor=executor,
                                      settings=TraderSettings(capital_usd=300.0, max_daily_loss_usd=10.0))
    trader.specs = {RID: spec()}
    trader.watch_the_day(trader.snapshot({"kucoin USDT": Decimal(200)}, {"USDT": Decimal(0)}))   # $200 at the start
    # $100 left KuCoin for the wallet and has not arrived: still ours, no fall
    trader.watch_the_day(trader.snapshot({"kucoin USDT": Decimal(100)}, trader.transit()))
    assert not rails.is_halted()[0]
    assert trader.portfolio_value({"kucoin USDT": Decimal(100)}) == pytest.approx(200.0)
    # a token in play with no book, no ticker and no last price: skipped, then a halt
    trader.books.books.pop("WOD-USDT")
    for _ in range(9):
        trader.watch_the_day(trader.snapshot({"kucoin USDT": Decimal(100), "kucoin WOD": Decimal(1000)},
                                             trader.transit()))
    assert not rails.is_halted()[0]
    trader.watch_the_day(trader.snapshot({"kucoin USDT": Decimal(100), "kucoin WOD": Decimal(1000)},
                                         trader.transit()))
    halted, why = rails.is_halted()
    assert halted and "cannot be valued" in why
    # a coin the system does not manage is not its money, priced or not
    assert "PROMO" not in trader.snapshot({"funding PROMO": Decimal(5)}).holdings
    store.close()


def test_a_book_gone_quiet_is_marked_at_the_ticker_or_the_last_price(tmp_path):
    async def tickers():
        return {"WOD-USDT": {"buy": "0.0055", "sell": "0.0057"}, "BNB-USDT": {"buy": "770", "sell": "771"}}

    trader, store, rails = trader_for(tmp_path)
    trader.read_tickers = tickers
    trader.specs = {RID: spec()}
    assert trader.mark("WOD") == pytest.approx(0.00561)            # the book
    trader.books.books.pop("WOD-USDT")
    asyncio.run(trader.refresh(time.time()))
    assert trader.mark("WOD") == pytest.approx(0.0056)             # the ticker
    trader.ticker_mids = {}
    assert trader.mark("WOD") == pytest.approx(0.0056)             # the last mark seen
    store.close()


def test_the_days_start_is_kept_across_a_restart(tmp_path):
    settings = TraderSettings(capital_usd=300.0, max_daily_loss_usd=10.0)
    trader, store, rails = trader_for(tmp_path, settings=settings, armed=True)
    trader.watch_the_day(trader.snapshot({"kucoin USDT": Decimal(300)}))
    store.close()
    again, store, rails = trader_for(tmp_path, settings=settings, armed=True)   # same state file
    again.watch_the_day(again.snapshot({"kucoin USDT": Decimal(285)}))
    halted, why = rails.is_halted()
    assert halted and "fell $15.00" in why, "a restart is not a new budget"
    store.close()


def test_nothing_is_bought_again_while_its_transfer_is_open(tmp_path):
    cex = Cex(trading={"USDT": Decimal(300)})
    executor = Executor([{"currency": "WOD", "status": SENT, "amount": "10000", "kind": "withdraw"}])
    trader, store, rails = trader_for(tmp_path, cex=cex, executor=executor, rpc=WalletRpc(tokens=(0, 0)))
    trader.specs = {RID: spec()}
    trader.funded = {RID: RoutePlan(route_id=RID, symbol="WOD-USDT", funded=True, token_usd=120.0,
                                    max_trade_usd=30.0)}
    balances = asyncio.run(trader.read_balances())
    assert asyncio.run(trader.inventory_orders(balances)) is False and cex.orders == []
    store.close()


def test_tokens_go_back_only_where_kucoin_credits_them(tmp_path):
    trader, store, rails = trader_for(tmp_path)
    trader.specs = {RID: spec()}
    trader.funded = {}
    wallet = {"wallet WOD": Decimal(20000)}
    closed = {"WOD": CurrencyFacts(True, False, Decimal(90), Decimal(180), Decimal(1), WOD)}
    moved = {"WOD": CurrencyFacts(True, True, Decimal(90), Decimal(180), Decimal(1), "0x" + "02" * 20)}
    high = {"WOD": CurrencyFacts(True, True, Decimal(90), Decimal(180), Decimal(10**9), WOD)}
    assert trader.returning(wallet, set(), closed) is None
    assert trader.returning(wallet, set(), moved) is None, "a migrated contract is never credited"
    assert trader.returning(wallet, set(), high) is None
    assert trader.returning(wallet, set(), {}) is None, "unread: nothing is sent"
    assert trader.returning(wallet, set(), FACTS) is not None
    store.close()


def test_a_switch_between_two_pools_of_one_token_does_not_churn(tmp_path):
    other = "kucoin:WOD-USDT:bsc:0xpool2"
    cex = Cex(trading={"USDT": Decimal(300), "WOD": Decimal(10000)})
    trader, store, rails = trader_for(tmp_path, cex=cex)
    trader.specs = {RID: spec(), other: spec(route_id=other, pool="0xpool2")}
    trader.funded = {other: RoutePlan(route_id=other, symbol="WOD-USDT", funded=True, token_usd=60.0,
                                      max_trade_usd=30.0)}
    balances = asyncio.run(trader.read_balances())
    asyncio.run(trader.inventory_orders(balances))
    asyncio.run(trader.wind_down(balances))
    assert not [o for o in cex.orders if o[1] == "sell"], "the funded pool's tokens are not sold"
    assert trader.returning({"wallet WOD": Decimal(20000)}, set(), FACTS) is None
    store.close()


def test_a_route_no_longer_funded_is_kept_until_its_tokens_are_dust(tmp_path):
    trader, store, rails = trader_for(tmp_path, armed=True)
    store.write_scores(time.time(), [row()])
    trader.allocate(time.time())
    assert RID in trader.held_routes and store.meta("held_routes") == [RID]
    store.write_scores(time.time(), [row(offlist=["KuCoin deposits closed on BEP20"])])
    trader.allocate(time.time())
    assert trader.funded == {} and RID in trader.specs, "unfunded, still read and wound down"
    trader.prune_held({"kucoin WOD": Decimal(5000)})                   # $28.05: kept
    assert RID in trader.held_routes
    trader.prune_held({"kucoin WOD": Decimal(100)})                    # $0.56: dust
    assert RID not in trader.held_routes and RID not in trader.specs and store.meta("held_routes") == []
    store.close()



def test_a_route_without_a_price_is_never_taken_for_dust(tmp_path):
    trader, store, rails = trader_for(tmp_path, armed=True)
    trader.specs = {RID: spec()}
    trader.held_routes = {RID}
    trader.books.books.pop("WOD-USDT")                               # no book, no ticker, no last price
    trader.prune_held({"kucoin WOD": Decimal(5_000_000)})
    assert RID in trader.held_routes and RID in trader.specs
    store.close()


def test_a_fall_while_money_lands_is_counted_from_the_first_round(tmp_path):
    # $50 on its way from KuCoin to the wallet at the day's first round, and
    # WOD halves: the start is taken at once and the fall halts
    executor = Executor([{"currency": "USDT", "status": SENT, "amount": "50", "kind": "withdraw"}])
    trader, store, rails = trader_for(tmp_path, executor=executor, armed=True,
                                      settings=TraderSettings(capital_usd=300.0, max_daily_loss_usd=10.0))
    trader.specs = {RID: spec()}
    balances = {"kucoin USDT": Decimal(150), "kucoin WOD": Decimal(20000)}       # + $50 in transit
    trader.watch_the_day(trader.snapshot(balances, trader.transit()))
    assert trader.day_start_value == pytest.approx(200.0 + 20000 * 0.00561)
    trader.books.books["WOD-USDT"] = book(0.0028, 0.00282, "WOD-USDT")
    trader.watch_the_day(trader.snapshot(balances, trader.transit()))
    halted, why = rails.is_halted()
    assert halted and "price moves included" in why
    store.close()


def test_a_token_left_in_funding_is_held_and_moved_back(tmp_path):
    cex = Cex(trading={"USDT": Decimal(300)})
    executor = Executor()
    calls = []

    class Moves(Funds):
        async def flex_transfer(self, currency, amount, source, target, client_oid):
            calls.append((currency, amount, source, target))
            return {"dry": True}

    executor.funds = Moves()
    trader, store, rails = trader_for(tmp_path, cex=cex, executor=executor, rpc=WalletRpc(tokens=(0, 0)))
    trader.specs = {RID: spec()}
    trader.funded = {RID: RoutePlan(route_id=RID, symbol="WOD-USDT", funded=True, token_usd=120.0,
                                    max_trade_usd=30.0)}
    balances = {"kucoin USDT": Decimal(300), "funding WOD": Decimal(21400)}     # $120 of WOD in Funding
    # the owner's own coins in Funding are not the trader's inventory: it buys
    assert asyncio.run(trader.inventory_orders(balances)) is True and len(cex.orders) == 1
    cex.orders.clear()
    # a withdrawal's 20,000 waiting there to move back are the trader's: held, not short
    executor.due = [{"id": "s" * 32, "currency": "WOD", "moved_from_trading": "20000", "funding_before": "1400",
                     "updated_at": time.time()}]
    assert trader.due_back("WOD", balances) == Decimal(20000)
    assert asyncio.run(trader.inventory_orders(balances)) is False and cex.orders == [], "held, not short"
    assert asyncio.run(trader.sweep_funding(balances)) is False, "a coin in Funding may be the owner's own"
    # what a withdrawal moved to Funding and did not send goes back, once,
    # and no more than the record says is due (the owner's own stays)
    now = time.time()
    executor.due = []
    # Funding held 1,400 WOD before (the owner's) and 21,400 now: 20,000 go back
    executor.due = [{"id": "t" * 32, "currency": "WOD", "moved_from_trading": "20000", "funding_before": "1400",
                     "updated_at": now}]
    assert asyncio.run(trader.move_backs(balances, now)) is True
    assert calls == [("WOD", Decimal(20000), "MAIN", "TRADE")]
    assert asyncio.run(trader.move_backs(balances, now)) is False and len(calls) == 1
    # the move never happened: Funding holds only the owner's, nothing moves
    executor.due = [{"id": "v" * 32, "currency": "WOD", "moved_from_trading": "50", "funding_before": "21400",
                     "updated_at": now}]
    assert asyncio.run(trader.move_backs(balances, now)) is False and len(calls) == 1
    # a refund holds what was moved for it: 100 due, not 150
    executor.due = [{"id": "w" * 32, "currency": "USDT", "moved_from_trading": "50", "refund_expected": "100",
                     "funding_before": "0", "updated_at": now}]
    asyncio.run(trader.move_backs({"funding USDT": Decimal(500)}, now))
    assert calls[-1] == ("USDT", Decimal(100), "MAIN", "TRADE")
    # a refund that never arrives is waited for two hours, then closed
    executor.due = [{"id": "u" * 32, "currency": "USDT", "refund_expected": "50", "funding_before": "0",
                     "updated_at": now}]
    assert asyncio.run(trader.move_backs({}, now + 60)) is False and not executor.due[0].get("moved_back")
    asyncio.run(trader.move_backs({}, now + 3 * 3600))
    assert executor.due[0]["moved_back"] == "0"
    # a record without the balance before it is never moved
    executor.due = [{"id": "x" * 32, "currency": "WOD", "moved_from_trading": "50", "updated_at": now}]
    asyncio.run(trader.move_backs(balances, now))
    assert executor.due[0]["moved_back"] == "0" and calls[-1][0] == "USDT"
    store.close()


def test_a_transfer_that_failed_waits_before_the_next_try(tmp_path):
    class Failing(Executor):
        async def deposit(self, currency, token, decimals, amount, usd, purpose):
            return {"status": "failed", "reason": "not sent: a test"}

    executor = Failing()
    executor.funds = Funds()
    trader, store, rails = trader_for(tmp_path, executor=executor)
    trader.specs = {RID: spec()}
    trader.funded = {}
    now = time.time()
    asyncio.run(trader.rotate({"wallet WOD": Decimal(20000)}, now))
    assert trader.backoff["WOD"] > now + 1000
    store.close()


def test_a_stop_asked_for_during_a_funds_round_starts_no_cycle(tmp_path):
    now = [1_790_000_000.0]
    trader, store, rails = trader_for(tmp_path)
    trader.clock = lambda: now[0]

    async def sleep(seconds):
        now[0] += seconds

    trader.sleep = sleep
    traded, stopped_at = [], []

    rounds = []

    async def funds_round(t):
        rounds.append(t)
        trader.funds_ran = True
        if len(rounds) == 2:
            trader.stop_requested = True                               # Ctrl+C during the second round
            stopped_at.append(now[0])

    async def trade(t):
        traded.append(now[0])
        return False

    trader.manage_funds = funds_round
    trader.trade_once = trade
    summary = asyncio.run(trader.run())
    assert summary.stopped.startswith("stopped by the operator")
    assert traded and stopped_at and all(t < stopped_at[0] for t in traded), "no cycle after the stop"
    assert all(t >= rounds[0] for t in traded), "no cycle before the first funds round"
    store.close()



def test_no_cycle_until_the_day_has_really_been_compared(tmp_path):
    trader, store, rails = trader_for(tmp_path)
    trader.specs = {RID: spec()}
    trader.funded = {RID: RoutePlan(route_id=RID, symbol="WOD-USDT", funded=True, token_usd=20.0,
                                    max_trade_usd=10.0)}
    trader.books.books.pop("WOD-USDT")                               # WOD unpriced: the day cannot be compared
    asyncio.run(trader.manage_funds(time.time()))
    assert trader.funds_ran is False
    trader.books.books["WOD-USDT"] = book(0.00560, 0.00562, "WOD-USDT")
    asyncio.run(trader.manage_funds(time.time()))
    assert trader.funds_ran is True
    store.close()


def test_test_top_rechooses_its_routes_as_the_list_changes(tmp_path):
    decider = Decider()
    trader, store, rails = trader_for(tmp_path, decider=decider,
                                      settings=TraderSettings(capital_usd=200.0, test_top=1))
    other = "kucoin:POP-USDT:bsc:0xpop"
    store.upsert_routes([spec(route_id=other, symbol="POP-USDT", base="POP", pool="0xpop")])
    losing = dict(P=1.0, net_per_day=-0.5, score=-0.0005)
    store.write_scores(time.time(), [row(**losing), row(route_id=other, symbol="POP-USDT", base="POP",
                                                        group="book:kucoin:POP-USDT", **dict(losing, score=-0.001))])
    trader.allocate(time.time())
    assert list(trader.funded) == [RID] and trader.funded[RID].forced, "the best-ranked, though under its hurdle"
    # POP climbs far above WOD, and WOD drops out of the band: the test follows the list
    store.write_scores(time.time() + 1, [row(**dict(losing, P=-0.1, score=-0.01)),
                                         row(route_id=other, symbol="POP-USDT", base="POP",
                                             group="book:kucoin:POP-USDT", **dict(losing, score=0.002))])
    trader.allocate(time.time() + 1)
    assert list(trader.funded) == [other]
    assert RID in trader.specs, "WOD is wound down, not forgotten"
    store.close()


def test_a_trade_must_earn_more_than_the_refill_it_uses_up(tmp_path):
    from types import SimpleNamespace

    from arbsim.live.cycle import Direction
    from arbsim.multi.allocator import Plan

    decider = Decider()
    trader, store, rails = trader_for(tmp_path, decider=decider, settings=TraderSettings(capital_usd=200.0))
    trader.specs = {RID: spec(withdraw_fee=90.0)}
    trader.funded = {RID: RoutePlan(route_id=RID, symbol="WOD-USDT", funded=True, token_usd=20.0,
                                    max_trade_usd=10.0, forced=True)}
    trader.plan = Plan(capital_usd=200.0, usdt_wallet_usd=44.0, usdt_kucoin_usd=30.0)
    # buying on chain spends the wallet's USDT: a $10 trade owes 10/44 of a 1 USDT withdrawal
    share = trader.refill_share(RID, Direction.BUY_DEX_SELL_CEX, 10.0)
    assert 10 / 44 <= share < 10 / 44 + 0.01
    # selling on chain spends the wallet's WOD: 90 WOD a withdrawal, on a $10 side
    sell = trader.refill_share(RID, Direction.BUY_CEX_SELL_DEX, 10.0)
    assert sell == pytest.approx(90 * 0.00561 + 10 * 0.01 / 30, rel=0.05)
    # only what takes a side below its target owes: a wallet holding twice its
    # USDT target spends from the surplus, and a full WOD side is the free refill
    full = {"wallet USDT": Decimal(88), "kucoin WOD": Decimal(3600), "wallet WOD": Decimal(3600),
            "kucoin USDT": Decimal(60)}
    assert trader.refill_share(RID, Direction.BUY_DEX_SELL_CEX, 10.0, full) == pytest.approx(0.0, abs=1e-9)
    assert trader.refill_share(RID, Direction.BUY_CEX_SELL_DEX, 10.0, full) == pytest.approx(0.0, abs=1e-9)
    # at its target exactly, the whole sale owes its share of a 90 WOD withdrawal
    level = {"wallet WOD": Decimal(1783), "kucoin USDT": Decimal(30)}
    assert trader.refill_share(RID, Direction.BUY_CEX_SELL_DEX, 10.0, level) == pytest.approx(
        90 * 0.00561, rel=0.05)
    # a fee KuCoin does not publish is the $1.00 stand-in, not zero
    trader.specs = {RID: spec(withdraw_fee=None)}
    assert trader.refill_share(RID, Direction.BUY_CEX_SELL_DEX, 10.0) >= 1.0
    trader.specs = {RID: spec(withdraw_fee=90.0)}
    # a $0.10 signal on an empty wallet is not worth it: skipped, counted, journalled once a minute
    empty = {"wallet USDT": Decimal(0), "kucoin WOD": Decimal(0)}

    class Venues:
        def keys(self):
            return ["wallet USDT", "kucoin WOD"]

    async def read_balances():
        return empty

    trader.read_balances = read_balances
    trader.loop_for = lambda state, cand: SimpleNamespace(venues=Venues())
    opp = SimpleNamespace(direction=Direction.BUY_DEX_SELL_CEX, priced=SimpleNamespace(pnl_usd=0.10))
    decider.decisions = [(SimpleNamespace(route_id=RID), None, opp, 10.0)]
    assert asyncio.run(trader.trade_once(time.time())) is False
    assert trader.summary.refill_skipped == 1 and "not worth" in trader.summary.line()
    store.close()



def test_a_test_route_is_held_its_minimum_time_and_remembered(tmp_path):
    trader, store, rails = trader_for(tmp_path, decider=Decider(), armed=True,
                                      settings=TraderSettings(capital_usd=200.0, test_top=1))
    names = ["POP", "AAA", "BBB", "CCC"]
    store.upsert_routes([spec(route_id=f"kucoin:{n}-USDT:bsc:0x{n.lower()}", symbol=f"{n}-USDT", base=n,
                              pool=f"0x{n.lower()}") for n in names])
    losing = dict(P=1.0, net_per_day=-0.5)

    def others(score):
        return [row(route_id=f"kucoin:{n}-USDT:bsc:0x{n.lower()}", symbol=f"{n}-USDT", base=n,
                    group=f"book:kucoin:{n}-USDT", score=score - 0.0001 * i, **losing) for i, n in enumerate(names)]

    now = time.time()
    store.write_scores(now, [row(score=-0.0005, **losing)] + others(-0.001))
    trader.allocate(now)
    assert list(trader.funded) == [RID] and RID in store.meta("test_since")
    # an hour later four routes rank above it, beyond the keep band: held all the same
    store.write_scores(now + 3600, [row(score=-0.01, **losing)] + others(0.002))
    trader.allocate(now + 3600)
    assert list(trader.funded) == [RID], "held its three hours"
    # a restart remembers when it was first funded
    again, store2, _ = trader_for(tmp_path, decider=Decider(), armed=True,
                                  settings=TraderSettings(capital_usd=200.0, test_top=1))
    assert RID in again.test_since
    store2.close()
    trader.allocate(now + 4 * 3600)
    assert list(trader.funded) == ["kucoin:POP-USDT:bsc:0xpop"], "after its three hours, the list decides"
    store.close()


def test_patience_is_skipped_only_when_the_plan_changes(tmp_path):
    trader, store, rails = trader_for(tmp_path)
    now = time.time()
    store.write_scores(now, [row()])
    trader.allocate(now)
    assert {RID, "float", "gas"} <= trader._fresh and trader._placing == {RID}
    trader._fresh = set()
    store.write_scores(now + 600, [row()])
    trader.allocate(now + 600)
    assert trader._fresh == set(), "the same targets: a low side waits its patience"
    store.close()


def test_a_test_route_trades_the_size_it_is_given(tmp_path):
    # the owner, 2026-10-05: at $200, take the gaps that pay their share of
    # the transfers at a size that uses the capital ($35), not the $10 minimum
    trader, store, rails = trader_for(tmp_path, settings=TraderSettings(capital_usd=205.0, test_routes=(RID,),
                                                                        min_trade_usd=35.0))
    store.write_scores(time.time(), [row(withdraw_fee_usd=0.34)])
    trader.allocate(time.time())
    entry = trader.funded[RID]
    assert entry.max_trade_usd == 35.0 and entry.forced
    assert entry.token_usd == pytest.approx(2 * 35.0 * 1.05 + 0.34), "one trade each way, 5% room, the fee"
    assert trader.plan.usdt_wallet_usd >= 2 * 35.0 - 1e-6, "the wallet holds two trades of USDT"
    store.close()


def test_gas_and_kcs_are_topped_up_by_their_floats_not_by_a_trade(tmp_path):
    # the review of 9d26bb3: at --min-trade 40 the floors bought $40 of BNB
    # for a $3 gas float and $40 of KCS for a $10 cap
    cex = Cex(trading={"USDT": Decimal(300)})
    trader, store, rails = trader_for(tmp_path, cex=cex, rpc=WalletRpc(tokens=(0, 0)),
                                      settings=TraderSettings(capital_usd=205.0, test_routes=(RID,),
                                                              min_trade_usd=40.0))
    store.write_scores(time.time(), [row()])
    trader.allocate(time.time())
    low = {"kucoin USDT": Decimal(300), "wallet BNB": Decimal("0.001"), "kucoin KCS": Decimal("0.1")}
    assert asyncio.run(trader.floors(low)) is True
    (symbol, side, size, limit), = cex.orders
    assert (symbol, side) == ("BNB-USDT", "buy") and float(size) * 770.25 == pytest.approx(5.0, rel=0.05)  # rounded to the size step
    gassed = dict(low, **{"wallet BNB": Decimal("0.004")})
    assert asyncio.run(trader.floors(gassed)) is True
    symbol, side, size, limit = cex.orders[-1]
    assert (symbol, side) == ("KCS-USDT", "buy")
    assert float(size) * 7.405 == pytest.approx(max(5.0, trader.plan.kcs_usd - 0.1 * 7.405), rel=0.05)
    assert float(size) * 7.405 < 10.0, "the KCS float, not a $40 trade"
    store.close()


def test_a_target_that_moves_by_cents_is_the_same_plan(tmp_path):
    # a test route's target follows its withdrawal fee's dollar value
    trader, store, rails = trader_for(tmp_path, settings=TraderSettings(capital_usd=200.0, test_routes=(RID,)))
    now = time.time()
    store.write_scores(now, [row(withdraw_fee_usd=0.50)])
    trader.allocate(now)
    first = trader.funded[RID].token_usd
    assert RID in trader._fresh
    trader._fresh = set()
    for i, fee in enumerate((0.51, 0.53, 0.70), 1):
        store.write_scores(now + 600 * i, [row(withdraw_fee_usd=fee)])
        trader.allocate(now + 600 * i)
        assert RID not in trader._fresh, (fee, "cents are not a new plan")
    assert trader.funded[RID].token_usd == pytest.approx(first + 0.20)
    store.write_scores(now + 2400, [row(withdraw_fee_usd=1.50)])
    trader.allocate(now + 2400)
    assert RID in trader._fresh, "a dollar more than the last new target is"
    store.close()


def test_a_route_set_anew_leaves_the_others_their_ten_dollar_top_up(tmp_path):
    # the review of 7d821ac: the next list dropped POP, and WOD -- its target
    # unchanged -- bought a $1.24 price wiggle at the spread
    pop_id = "kucoin:POP-USDT:bsc:0xpop"
    cex = Cex(trading={"USDT": Decimal(300)})
    trader, store, rails = trader_for(tmp_path, cex=cex, rpc=WalletRpc(tokens=(0, 0)),
                                      settings=TraderSettings(capital_usd=200.0, test_routes=(RID, pop_id)))
    store.upsert_routes([spec(route_id=pop_id, symbol="POP-USDT", base="POP", base_address="0x" + "02" * 20,
                              pool="0xpop")])
    trader.books.books["POP-USDT"] = book(0.0100, 0.0101, "POP-USDT")
    now = time.time()
    pop = row(route_id=pop_id, symbol="POP-USDT", base="POP", group="book:kucoin:POP-USDT")
    store.write_scores(now, [row(), pop])
    trader.allocate(now)
    target = trader.funded[RID].token_usd
    trader._fresh, trader._placing = set(), set()            # the first funds rounds placed both
    balances = {"kucoin USDT": Decimal(300), "kucoin WOD": Decimal(str((target - 1.24) / 0.00561)),
                "kucoin POP": Decimal(str(trader.funded[pop_id].token_usd / 0.01005))}
    store.write_scores(now + 600, [row()])                  # POP drops out; WOD's row is unchanged
    trader.allocate(now + 600)
    assert trader.funded[RID].token_usd == target and RID not in trader._fresh | trader._placing
    asyncio.run(trader.inventory_orders(balances))                 # (POP, no longer held, is wind_down's)
    assert [order for order in cex.orders if order[0] == "WOD-USDT"] == [], "WOD keeps its $10 threshold"
    trader._placing = {RID}
    assert asyncio.run(trader.inventory_orders(balances)) is True
    assert [order[0] for order in cex.orders][-1:] == ["WOD-USDT"], "set anew, it is topped up from $1"
    store.close()


def test_a_restart_does_not_make_a_held_route_new(tmp_path):
    # the third review: after a restart every held route counted as added
    # and bought a $1.24 price wiggle at the spread
    def armed_trader(cex):
        return trader_for(tmp_path, cex=cex, rpc=WalletRpc(tokens=(0, 0)), armed=True,
                          settings=TraderSettings(capital_usd=200.0, test_routes=(RID,)))

    now = time.time()
    trader, store, rails = armed_trader(Cex(trading={"USDT": Decimal(300)}))
    store.write_scores(now, [row()])
    trader.allocate(now)
    target = trader.funded[RID].token_usd
    placed = {"kucoin USDT": Decimal(300), "kucoin WOD": Decimal(str((target - 0.2) / 0.00561))}
    assert asyncio.run(trader.inventory_orders(placed)) is False and trader._placing == set()
    cex = Cex(trading={"USDT": Decimal(300)})
    again, store2, _ = armed_trader(cex)
    again.allocate(now + 600)
    assert again.funded[RID].token_usd == target and again._placing == set() and RID not in again._fresh
    wiggle = {"kucoin USDT": Decimal(300), "kucoin WOD": Decimal(str((target - 1.24) / 0.00561))}
    assert asyncio.run(again.inventory_orders(wiggle)) is False and cex.orders == []
    store.close()
    store2.close()


def test_a_route_without_a_price_yet_keeps_its_placing_and_its_turn(tmp_path):
    # the second review: a funds round that never acted on a new route (its
    # book had not come) cleared its turn, and a partial fill's $5 stayed unbought
    pop_id = "kucoin:POP-USDT:bsc:0xpop"

    class Refusing(Executor):
        async def withdraw(self, currency, amount, usd, purpose, funding_before=None):
            return {"status": "failed", "reason": "test"}

        async def deposit(self, currency, token, decimals, amount, usd, purpose):
            return {"status": "failed", "reason": "test"}

    executor = Refusing()
    executor.funds = Funds()
    cex = Cex(trading={"USDT": Decimal(300)})
    trader, store, rails = trader_for(tmp_path, cex=cex, executor=executor, rpc=WalletRpc(tokens=(0, 0)),
                                      settings=TraderSettings(capital_usd=200.0, test_routes=(RID, pop_id)))
    store.upsert_routes([spec(route_id=pop_id, symbol="POP-USDT", base="POP", base_address="0x" + "02" * 20,
                              pool="0xpop")])
    now = time.time()
    store.write_scores(now, [row(), row(route_id=pop_id, symbol="POP-USDT", base="POP",
                                        group="book:kucoin:POP-USDT")])
    trader.allocate(now)                                        # POP's book has not come yet
    assert trader._placing == {RID, pop_id}
    side = Decimal(str(trader.funded[RID].token_usd / 2 / 0.00561))
    balances = {"kucoin USDT": Decimal(300), "wallet USDT": Decimal(150), "wallet BNB": Decimal("0.01"),
                "kucoin KCS": Decimal(1), "kucoin WOD": side, "wallet WOD": side}
    assert asyncio.run(trader.inventory_orders(balances)) is False and cex.orders == []
    assert trader._placing == {pop_id}, "WOD is in place; POP has no price yet"
    asyncio.run(trader.rotate(balances, now))
    assert pop_id in trader._fresh and RID not in trader._fresh, "the round never saw POP's sides"
    trader.books.books["POP-USDT"] = book(0.0100, 0.0101, "POP-USDT")
    balances["kucoin POP"] = Decimal(str((trader.funded[pop_id].token_usd - 5.0) / 0.01005))
    assert asyncio.run(trader.inventory_orders(balances)) is True
    assert [(order[0], order[1]) for order in cex.orders] == [("POP-USDT", "buy")], "the partial fill's $5"
    store.close()


def test_a_test_routes_wallet_side_holds_a_trade_after_the_withdrawal_fee(tmp_path):
    from arbsim.multi.allocator import AllocParams, allocate
    from arbsim.multi.transfers import rotation

    trader, store, rails = trader_for(tmp_path, settings=TraderSettings(capital_usd=200.0))
    wod = row(withdraw_fee_usd=90 * 0.00561)
    plan = allocate([wod], 200.0, AllocParams(max_trade_usd=50.0, max_transfer_usd=100.0), forced=frozenset({RID}))
    trader.plan, trader.funded, trader.specs = plan, {e.route_id: e for e in plan.funded}, {RID: spec()}
    (target,) = [t for t in trader.side_targets() if t.currency == "WOD"]
    held = Decimal(str(plan.funded[0].token_usd / 0.00561))            # all on KuCoin, as bought
    facts = {"WOD": CurrencyFacts(True, True, Decimal(90), Decimal(180), Decimal(1), WOD)}
    (intent,) = rotation([target], {"WOD": Decimal(0)}, {"WOD": held}, facts, set(), {}, 1e9, 0.0, 100.0)
    arrives_usd = float(intent.amount - Decimal(90)) * 0.00561
    left_usd = float(held - intent.amount) * 0.00561
    assert arrives_usd >= 10.0 and left_usd >= 10.0, (arrives_usd, left_usd)
    store.close()


def test_what_no_route_funds_is_sold_down_to_a_dollar(tmp_path):
    # the owner's request of 2026-10-04: everything back in one place; a
    # trade's worth ($10) as the threshold left $1-10 remainders for good
    cex = Cex(trading={"USDT": Decimal(300)})
    trader, store, rails = trader_for(tmp_path, cex=cex, rpc=WalletRpc(tokens=(0, 0)))
    trader.specs, trader.funded = {RID: spec()}, {}
    left = {"kucoin USDT": Decimal(300), "kucoin WOD": Decimal(str(3.0 / 0.00561))}
    assert asyncio.run(trader.inventory_orders(left)) is False, "buying is for funded routes; selling waits"
    assert asyncio.run(trader.wind_down(left)) is True
    assert [(order[0], order[1]) for order in cex.orders] == [("WOD-USDT", "sell")]
    dust = {"kucoin USDT": Decimal(300), "kucoin WOD": Decimal(str(0.5 / 0.00561))}
    assert asyncio.run(trader.wind_down(dust)) is False and len(cex.orders) == 1
    store.close()


def test_a_thin_wind_down_does_not_hold_up_the_transfers(tmp_path):
    # the review of 671fb50: a $9 remainder sold $0.82 a round ended ten
    # rounds before the funded route's withdrawal could go
    from types import SimpleNamespace

    pop_id = "kucoin:POP-USDT:bsc:0xpop"

    class ThinCex(Cex):
        async def place_limit_ioc(self, symbol, side, size, limit, client_id=None, closing=False):
            self.orders.append((symbol, side, size, limit))
            return OrderResult(order_id=f"o{len(self.orders)}", symbol=symbol, side=side, size=size, price=limit,
                               dry=False)

        async def confirm_fill(self, order_id, symbol, checks=5, delay=0.5, matched_size=None):
            _, side, size, limit = self.orders[-1]
            base = symbol.split("-")[0]
            filled = min(size, Decimal("0.82") / limit) if side == "sell" else size
            sign = -1 if side == "sell" else 1
            self.trading[base] = self.trading.get(base, Decimal(0)) + sign * filled
            self.trading["USDT"] = self.trading.get("USDT", Decimal(0)) - sign * filled * limit
            return SimpleNamespace(size=filled, funds=filled * limit, fee=Decimal(0), fee_currency="USDT")

    class Recording(Executor):
        def __init__(self):
            super().__init__()
            self.sent = []

        async def withdraw(self, currency, amount, usd, purpose, funding_before=None):
            self.sent.append(("withdraw", currency))
            return {"status": "failed", "reason": "test"}

        async def deposit(self, currency, token, decimals, amount, usd, purpose):
            self.sent.append(("deposit", currency))
            return {"status": "failed", "reason": "test"}

    executor = Recording()
    executor.funds = Funds()
    trader, store, rails = trader_for(tmp_path, executor=executor, rpc=WalletRpc(tokens=(0, 0, 0)),
                                      settings=TraderSettings(capital_usd=200.0, test_routes=(RID,)),
                                      cex=ThinCex(trading={"USDT": Decimal(150)}))
    store.upsert_routes([spec(route_id=pop_id, symbol="POP-USDT", base="POP", base_address="0x" + "02" * 20,
                              pool="0xpop")])
    trader.books.books["POP-USDT"] = book(0.0100, 0.0101, "POP-USDT")
    trader.held_routes = {pop_id}                       # funded before; the list dropped it
    now = time.time()
    store.write_scores(now, [row()])
    trader.allocate(now)
    target = trader.funded[RID].token_usd
    trader.cex.trading.update({"WOD": Decimal(str(target / 0.00561)),             # all on KuCoin
                               "POP": Decimal(str(9.0 / 0.01005)), "KCS": Decimal(2)})
    asyncio.run(trader.manage_funds(now + 60))
    assert executor.sent[:1] == [("withdraw", "WOD")], "the funded route's side is refilled in the first round"
    assert [order[0] for order in trader.cex.orders] == ["POP-USDT"], "and the remainder is still sold"
    store.close()


def test_a_refused_order_lets_the_next_route_go_but_a_halt_stops_all(tmp_path):
    trader, store, rails = trader_for(tmp_path, rpc=WalletRpc(tokens=(0, 0)))
    pop_id = "kucoin:POP-USDT:bsc:0xpop"
    trader.books.books["POP-USDT"] = book(0.0100, 0.0101, "POP-USDT")
    trader.specs = {pop_id: spec(route_id=pop_id, symbol="POP-USDT", base="POP", base_address="0x" + "02" * 20,
                                 pool="0xpop"), RID: spec()}
    trader.funded = {}
    balances = {"kucoin USDT": Decimal(300), "kucoin POP": Decimal(300), "kucoin WOD": Decimal(str(3.0 / 0.00561))}
    tried = []

    async def refuse_pop(symbol, side, size, why):
        tried.append(symbol)
        return symbol == "WOD-USDT"                    # KuCoin refuses POP's order (under its minimum)

    trader.ioc = refuse_pop
    assert asyncio.run(trader.wind_down(balances)) is True and tried == ["POP-USDT", "WOD-USDT"]
    tried.clear()

    async def halting(symbol, side, size, why):
        tried.append(symbol)
        trader.rails.halt("test: an order with no clear answer")
        return False

    trader.ioc = halting
    assert asyncio.run(trader.wind_down(balances)) is False and tried == ["POP-USDT"]
    store.close()


def test_a_wallet_remainder_of_a_few_dollars_goes_back(tmp_path):
    trader, store, rails = trader_for(tmp_path)
    trader.specs, trader.funded = {RID: spec()}, {}
    facts = {"WOD": CurrencyFacts(True, True, Decimal(90), Decimal(180), Decimal(1), WOD)}
    intent = trader.returning({"wallet WOD": Decimal(str(3.0 / 0.00561))}, set(), facts)
    assert intent.kind == DEPOSIT and intent.currency == "WOD"
    assert trader.returning({"wallet WOD": Decimal(str(0.5 / 0.00561))}, set(), facts) is None, "dust stays"
    store.close()


def test_with_nothing_funded_the_wallets_usdt_goes_back_to_kucoin(tmp_path):
    from arbsim.multi.universe import USDT_BSC

    trader, store, rails = trader_for(tmp_path)
    facts = {"USDT": CurrencyFacts(True, True, Decimal(1), Decimal(10), Decimal(1), USDT_BSC.lower())}
    wallet = {"wallet USDT": Decimal("18.9985"), "wallet BNB": Decimal("0.0021")}
    assert trader.returning(wallet, set(), facts) is None, "no allocation yet: nothing is known to be idle"
    now = time.time()
    store.write_scores(now, [row(P=0.0, score=-0.01, net_per_day=-1.0)])
    trader.allocate(now)
    assert trader.plan is not None and trader.plan.funded == []
    intent = trader.returning(wallet, set(), facts)
    assert intent.kind == DEPOSIT and intent.currency == "USDT" and intent.amount == Decimal("18.9985")
    assert trader.returning(wallet, {"USDT"}, facts) is None, "one transfer of a currency at a time"
    closed = {"USDT": CurrencyFacts(True, False, Decimal(1), Decimal(10), Decimal(1), USDT_BSC.lower())}
    assert trader.returning(wallet, set(), closed) is None, "deposits closed: it stays"
    store.write_scores(now + 600, [row()])
    trader.allocate(now + 600)
    assert trader.plan.funded and trader.returning(wallet, set(), facts) is None, "a funded route keeps its float"
    store.close()


def test_a_small_shortfall_is_bought_only_when_placing_a_route(tmp_path):
    cex = Cex(trading={"USDT": Decimal(300)})
    trader, store, rails = trader_for(tmp_path, cex=cex, rpc=WalletRpc(tokens=(0, 0)))
    trader.specs = {RID: spec()}
    trader.funded = {RID: RoutePlan(route_id=RID, symbol="WOD-USDT", funded=True, token_usd=21.53,
                                    max_trade_usd=10.0, forced=True)}
    balances = {"kucoin USDT": Decimal(300), "kucoin WOD": Decimal(3640)}     # $20.42: $1.11 short
    trader._placing = set()
    assert asyncio.run(trader.inventory_orders(balances)) is False and cex.orders == []
    trader._placing = {RID}
    assert asyncio.run(trader.inventory_orders(balances)) is True
    assert float(cex.orders[0][2]) * 0.00561 == pytest.approx(1.11, abs=0.02)
    store.close()
