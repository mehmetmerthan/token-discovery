"""live_run's wiring, run: who is built armed, in which session.

The tripwire (test_live_scripts.py) reads the source; this runs it.  Every
piece of I/O ``scripts/live_run.py`` touches is replaced by a fake, and the
fakes record the ``armed`` each trader and the rails are built with.  An edit
that fed the gate ``confirmed=True``, an empty problem list, or arming by any
other route would build an armed trader in one of these sessions and fail it
(review, 2026-09-29).  Nothing here reaches a chain or an exchange.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from decimal import Decimal
from types import SimpleNamespace

import pytest

from arbsim.core.models import Strategy
from arbsim.live import runner as runner_module
from arbsim.live.credentials import KuCoinCredentials
from arbsim.live.evm_trade import SwapResult
from arbsim.live.kucoin_trade import Fill
from arbsim.live.once import TakerCondition
from arbsim.live.override import StorageSlot
from arbsim.live.safety import SafetyRails
from arbsim.live.wallet import Wallet
from scripts import live_run

from .live_fakes import loose_rules
from .test_live_runner import _setup
from .test_evm_trade import FACTORY, TEST_ADDRESS, TEST_KEY, TOKEN_IN, TOKEN_OUT

POOL = "0x00000000000000000000000000000000000000aa"
ROUTER = "0x00000000000000000000000000000000000000bb"


class _Context:
    """An async context manager that is also the object it yields."""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Http(_Context):
    def __init__(self, *args, **kwargs):
        pass


class _Session(_Context):
    def __init__(self, *args, **kwargs):
        pass


class _Book:
    def __init__(self):
        level = SimpleNamespace(price=0.00545, size=1_000_000.0)
        ask = SimpleNamespace(price=0.00547, size=1_000_000.0)
        self.bids, self.asks = [level], [ask]
        self.best_bid, self.best_ask, self.is_valid = 0.00545, 0.00547, True


class _Stream(_Context):
    def __init__(self, session, symbols):
        pass

    async def wait_for(self, symbol, timeout):
        return _Book(), 0.1, "push"

    def book(self, symbol):
        return _Book(), 0.1, "push"


class _Snapshot:
    price_usd = 0.0054

    def to_pool(self):
        return None


@dataclass
class _Pool:
    pair_address: str = POOL
    chain_id: str = "bsc"
    dex_id: str = "pancakeswap"
    base_address: str = TOKEN_OUT
    quote_address: str = TOKEN_IN
    liquidity_usd: float = 100_000.0

    def repriced(self, **kwargs):
        return _Snapshot()


@dataclass
class _Route:
    pool: object = field(default_factory=_Pool)
    token_symbol: str = "WOD"
    strategy: object = Strategy.TWO_POINT
    cex_symbol: str = "WOD-USDT"
    gas_usd: float = 0.006

    def adopt_cex_fees(self, *args):
        pass


class _Pipeline:
    def __init__(self, *args):
        pass

    async def run(self):
        return SimpleNamespace(routes=[_Route()])


class _KuCoin:
    def __init__(self, http):
        pass

    async def fetch_tickers(self):
        return {"WOD-USDT": {"buy": "0.00545", "sell": "0.00547"}, "BNB-USDT": {"buy": "600", "sell": "600"}}

    async def fetch_orderbook(self, symbol, depth=100):
        return _Book()


class _Rpc(_Context):
    PUBLIC_SEND = "public"

    def __init__(self, *args, **kwargs):
        pass

    def send_route(self, chain):
        return ("https://bsc.blockrazor.xyz/fullprivacy",)

    async def identity(self, chain, address):
        return SimpleNamespace(kind="v3", fee_bps=1.0, stable=None, factory=FACTORY)

    async def read_price(self, chain, pool, base, quote):
        return SimpleNamespace(price_native=0.0054, reserve_base=1e6, reserve_quote=5400.0, observed_at=0.0)

    async def call(self, chain, to, data, block_tag="latest"):
        return "0x" + "0" * 24 + FACTORY[2:].lower()

    async def block_number(self, chain):
        return 125_000_000

    async def check_send_route(self, chain, chain_id):
        pass

    async def native_balance(self, chain, address, block_tag="latest"):
        return 10**16


class _Scenario:
    """What the fakes answer, and what was built with which ``armed``."""

    def __init__(self, *, preflight_problems=(), wallet_key=True, open_position=False):
        self.preflight_problems = list(preflight_problems)
        self.wallet_key = wallet_key
        self.open_position = open_position
        self.built: list[tuple[str, bool]] = []
        self.orders: list[dict] = []
        self.approvals = 0
        self.asked = 0
        self.loop_ran = False


def _install(monkeypatch, tmp_path, scenario: _Scenario):
    s = scenario

    class _Cex:
        def __init__(self, session, credentials, armed=False, rails=None):
            s.built.append(("KuCoinTrader", armed))
            self._armed = armed

        @property
        def armed(self):
            return self._armed

        async def symbol_rules(self, symbol, max_age=None):
            return loose_rules(symbol)

        async def preflight(self, symbols, needs=None):
            return SimpleNamespace(problems=list(s.preflight_problems), balance_account="trade",
                                   balances={}, rules={})

        async def balances(self, account=None):
            return {"USDT": Decimal(40), "WOD": Decimal(0), "KCS": Decimal(0)}

        async def place_limit_ioc(self, symbol, side, size, limit, client_id=None, closing=False):
            s.orders.append({"armed": self._armed, "side": side, "size": size})
            return SimpleNamespace(dry=not self._armed, order_id="ord-1", status="done", deal_size=Decimal(size),
                                   request=SimpleNamespace(method="POST", endpoint="/api/v1/hf/orders/sync",
                                                           body="{}"))

        async def confirm_fill(self, order_id, symbol, checks=5, delay=0.5, matched_size=None):
            return Fill.from_status({"id": order_id, "isActive": False, "dealSize": str(matched_size or 0),
                                     "dealFunds": "20", "fee": "0.06", "feeCurrency": "USDT"})

    class _Trader:
        def __init__(self, rpc=None, wallet=None, rails=None, armed=False):
            s.built.append(("EvmTrader", armed))
            self.rpc, self.armed = rpc, armed

        async def decimals(self, chain, token):
            return 18

        async def verified_router(self, plan):
            return ROUTER

        async def allowance(self, chain, token, router):
            return 0

        async def balance(self, chain, token, block_tag="latest"):
            return 25 * 10**18 if token == TOKEN_IN else 0

        async def ensure_approval(self, plan, router, headroom=1.0):
            s.approvals += 1
            return SwapResult(tx_hash="0xapprove", sent=True, mined=True, succeeded=True)

    def rails(directory, armed=False, **caps):
        s.built.append(("SafetyRails", armed))
        return SafetyRails(directory, armed=armed, **caps)

    class _Loop:
        def __init__(self, **kwargs):
            self.stop_requested = False
            self.in_flight = False

        async def run(self):
            s.loop_ran = True
            return runner_module.Summary(stopped="test")

    class _Runner:
        def __init__(self, **kwargs):
            pass

    def ask(phrase):
        s.asked += 1
        return s.answer(phrase)

    def load_wallet():
        return Wallet(address=TEST_ADDRESS, _private_key=TEST_KEY) if s.wallet_key else None

    for name, value in {
        "HttpClient": _Http, "DiskCache": lambda *a, **k: None, "KuCoinClient": _KuCoin,
        "DexScreenerClient": lambda *a, **k: None, "DiscoveryPipeline": _Pipeline, "PrivateSendRpc": _Rpc,
        "KuCoinBookStream": _Stream, "KuCoinTrader": _Cex, "EvmTrader": _Trader, "SafetyRails": rails,
        "CycleRunner": _Runner, "LiveLoop": _Loop, "ask_at_terminal": ask,
        "load_kucoin": lambda: KuCoinCredentials(key="k", secret="s", passphrase="p", key_version="3"),
        "quote_exact_in": lambda *a, **k: _async(SimpleNamespace(amount_out_raw=3_700 * 10**18)),
        "taker_condition": lambda *a, **k: TakerCondition(
            direction="", reference=0.0054, breakeven_bps=34.6, spread_bps=64.6, our_bid=0.0, our_ask=0.0,
            best_bid=0.00545, best_ask=0.00547, edge_bps=10.0, taker_fee=0.003),
        "aiohttp": SimpleNamespace(ClientSession=_Session, ClientTimeout=lambda **k: None),
        "WALLET_LOCKS": tmp_path / "wallet-locks",
        "find_balance_slot": lambda *a, **k: _async(StorageSlot(slot=0, layout="solidity")),
        "find_allowance_slot": lambda *a, **k: _async(StorageSlot(slot=1, layout="solidity")),
    }.items():
        monkeypatch.setattr(live_run, name, value)
    monkeypatch.setattr(live_run.wallet_module, "load", load_wallet)
    if s.open_position:
        books = SafetyRails(tmp_path / "live", armed=False)
        books.exposure.open_positions = 1
        books._save_exposure()


async def _async(value):
    return value


def _run(tmp_path, scenario, *extra):
    argv = ["--token", "WOD", "--pool", POOL, "--notional", "20", "--live-dir", str(tmp_path / "live"), *extra]
    return asyncio.run(live_run.main(argv))


def _armed(scenario) -> list[str]:
    return [cls for cls, armed in scenario.built if armed]


def test_confirmed_at_the_terminal_the_traders_and_the_rails_are_armed(tmp_path, monkeypatch):
    scenario = _Scenario()
    scenario.answer = lambda phrase: phrase
    _install(monkeypatch, tmp_path, scenario)
    assert _run(tmp_path, scenario, "--arm") == 0
    assert sorted(_armed(scenario)) == ["EvmTrader", "KuCoinTrader", "SafetyRails"]
    assert scenario.asked == 1 and scenario.loop_ran
    assert [order["armed"] for order in scenario.orders] == [True]  # the inventory buy
    assert scenario.approvals == 2


def test_the_wrong_phrase_arms_nothing(tmp_path, monkeypatch):
    scenario = _Scenario()
    scenario.answer = lambda phrase: phrase + "x"
    _install(monkeypatch, tmp_path, scenario)
    assert _run(tmp_path, scenario, "--arm") == 1
    assert _armed(scenario) == [] and not scenario.orders and scenario.approvals == 0 and not scenario.loop_ran


def test_a_preflight_problem_arms_nothing_and_asks_nothing(tmp_path, monkeypatch):
    scenario = _Scenario(preflight_problems=["the key has the Transfer permission"])
    scenario.answer = lambda phrase: phrase
    _install(monkeypatch, tmp_path, scenario)
    assert _run(tmp_path, scenario, "--arm") == 1
    assert _armed(scenario) == [] and scenario.asked == 0 and not scenario.orders


def test_no_wallet_key_arms_nothing(tmp_path, monkeypatch):
    scenario = _Scenario(wallet_key=False)
    scenario.answer = lambda phrase: phrase
    _install(monkeypatch, tmp_path, scenario)
    assert _run(tmp_path, scenario, "--arm") == 1
    assert _armed(scenario) == [] and scenario.asked == 0


def test_an_open_position_on_the_books_arms_nothing(tmp_path, monkeypatch):
    scenario = _Scenario(open_position=True)
    scenario.answer = lambda phrase: phrase
    _install(monkeypatch, tmp_path, scenario)
    assert _run(tmp_path, scenario, "--arm") == 1
    assert _armed(scenario) == [] and scenario.asked == 0


def test_without_arm_nothing_is_armed_or_asked(tmp_path, monkeypatch):
    scenario = _Scenario()
    scenario.answer = lambda phrase: pytest.fail("a dry run asks nothing")
    _install(monkeypatch, tmp_path, scenario)
    assert _run(tmp_path, scenario) == 0
    assert _armed(scenario) == [] and scenario.loop_ran
    assert all(not order["armed"] for order in scenario.orders) and scenario.approvals == 0


def test_a_caller_cannot_answer_for_an_armed_session(tmp_path, monkeypatch):
    scenario = _Scenario()
    scenario.answer = lambda phrase: phrase
    _install(monkeypatch, tmp_path, scenario)
    argv = ["--token", "WOD", "--pool", POOL, "--notional", "20", "--live-dir", str(tmp_path / "live"), "--arm"]
    assert asyncio.run(live_run.main(argv, ask=lambda phrase: phrase)) == 1
    assert scenario.built == []


def test_a_bad_margin_is_refused_before_anything_is_read(tmp_path, monkeypatch):
    scenario = _Scenario()
    scenario.answer = lambda phrase: phrase
    _install(monkeypatch, tmp_path, scenario)
    assert _run(tmp_path, scenario, "--arm", "--margin-bps", "250") == 1
    assert scenario.built == [] and not scenario.orders


@pytest.mark.asyncio
async def test_the_wallet_is_read_at_one_block_never_older_than_our_last_swap():
    """2026-10-01: three "latest" reads mixed two heights -- the token after the swap,
    the dollars and the gas coin before it -- and the session's end value was $9 off."""
    from arbsim.exchanges.evm_rpc import RpcUnavailable

    tags: list[str] = []

    class _Lagging:
        head = 100
        failures = 1

        async def block_number(self, chain):
            return self.head  # a node behind the load balancer, behind our swap

        async def native_balance(self, chain, address, block_tag="latest"):
            tags.append(block_tag)
            return 10**15

    rpc = _Lagging()

    class _Reader:
        def __init__(self):
            self.rpc = rpc

        async def balance(self, chain, token, block_tag="latest"):
            if rpc.failures:
                rpc.failures -= 1
                raise RpcUnavailable("header not found")  # that node has not got the block yet
            tags.append(block_tag)
            return 10**18

    venues = live_run.Venues(setup=_setup(), stream=None, rpc=rpc, reader=_Reader(), cex=None, kucoin=None,
                             wallet_address=TEST_ADDRESS, kucoin_reads=False, balance_account="", tickers={})
    venues.note_block(150)
    held = await venues.balances()
    assert tags == [hex(150)] * 3  # one block for all three, and not the lagging head
    assert held["wallet USDT"] == Decimal(1) and held["wallet BNB"] == Decimal("0.001")
