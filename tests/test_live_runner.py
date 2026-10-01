"""The live loop (arbsim/live/runner.py): its arithmetic, its gate and its stops.

Nothing here reaches a chain or an exchange.  The pricing runs the real
``executable``/``decide`` on a fake book; the loop runs on fake venues and a
fake cycle runner, so each stop -- cycles, time, halt, Ctrl+C, refusals, read
errors, a failed reconciliation -- and the one path that must never place an
order (a preview while armed) can be driven directly.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

import pytest

from arbsim.live import runner
from arbsim.live.cycle import CycleOutcome, Direction
from arbsim.live.evm_trade import SwapResult, UnsafePlan
from arbsim.live.once import Decision, Executable, TakerCondition
from arbsim.live.runner import (
    LiveLoop,
    Opportunity,
    RouteSetup,
    Settings,
    arming_gate,
    funding_problem,
    inventory_plan,
    price_opportunity,
)

from .live_fakes import OpenRails, loose_rules
from .test_evm_trade import FACTORY, TEST_ADDRESS, TOKEN_IN, TOKEN_OUT


# -- fakes ---------------------------------------------------------------------------


class _Level:
    def __init__(self, price, size):
        self.price, self.size = price, size


class _Book:
    def __init__(self, bid=0.00545, ask=0.00547, depth=1_000_000.0):
        self.bids = [_Level(bid, depth)]
        self.asks = [_Level(ask, depth)]
        self.best_bid, self.best_ask = bid, ask
        self.is_valid = True


class _Snapshot:
    price_usd = 0.0054

    def to_pool(self):
        return None


class _Pool:
    def repriced(self, **kwargs):
        return _Snapshot()


@dataclass
class _Route:
    pool: object
    gas_usd: float = 0.01


class _Reading:
    price_native = 0.0054
    reserve_base = 1_000_000.0
    reserve_quote = 5_400.0
    observed_at = 0.0
    block = 7


def _setup() -> RouteSetup:
    return RouteSetup(
        route=_Route(pool=_Pool()), symbol="WOD-USDT", chain="bsc", dex="pancakeswap", pool="0xpool",
        base=TOKEN_OUT, quote=TOKEN_IN, base_symbol="WOD", quote_symbol="USDT", native="BNB", kind="v3",
        fee_bps=1.0, stable=None, factory=FACTORY, pool_factory=FACTORY, base_decimals=18, quote_decimals=18,
        rules=loose_rules("WOD-USDT"),
    )


def _condition(direction=Direction.BUY_DEX_SELL_CEX, taker_fee=0.003):
    return TakerCondition(direction=direction, reference=0.0054, breakeven_bps=34.6, spread_bps=64.6,
                          our_bid=0.0, our_ask=0.0, best_bid=0.00545, best_ask=0.00547, edge_bps=90.0,
                          taker_fee=taker_fee)


# -- pricing ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_quiet_market_costs_no_quote(monkeypatch):
    monkeypatch.setattr(runner, "taker_condition", lambda *a, **k: _condition(direction=""))

    async def quote(direction, amount):
        pytest.fail("the quoter must not be asked when the condition is not met")

    condition, opp = await price_opportunity(_setup(), None, Settings(notional=20.0), _Book(), _Reading(), quote,
                                             now=1.0)
    assert opp is None and condition.direction == ""


@pytest.mark.asyncio
async def test_a_buy_on_chain_is_priced_from_the_quote_and_the_bids(monkeypatch):
    monkeypatch.setattr(runner, "taker_condition", lambda *a, **k: _condition())
    asked = []

    async def quote(direction, amount):
        asked.append((direction, amount))
        return 3_700 * 10**18

    _, opp = await price_opportunity(_setup(), None, Settings(notional=20.0), _Book(), _Reading(), quote, now=1.0)
    assert asked == [(Direction.BUY_DEX_SELL_CEX, 20 * 10**18)]
    rules = loose_rules("WOD-USDT")
    assert opp.limit == rules.round_price(Decimal("0.00545") * (1 - Decimal("0.0025")), "sell")  # 25 bps under
    # 3,700 WOD sold at 0.00545 = 20.165; fee 0.3%; 20 spent; 0.01 gas
    assert opp.priced.pnl_usd == pytest.approx(20.165 - 20.165 * 0.003 - 20 - 0.01)
    assert opp.decision.trade and opp.direction == Direction.BUY_DEX_SELL_CEX


@pytest.mark.asyncio
async def test_a_sale_on_chain_is_sized_on_the_exchange_step_and_priced_on_the_asks(monkeypatch):
    monkeypatch.setattr(runner, "taker_condition", lambda *a, **k: _condition(Direction.BUY_CEX_SELL_DEX))

    async def quote(direction, amount):
        return 21 * 10**18

    _, opp = await price_opportunity(_setup(), None, Settings(notional=20.0), _Book(), _Reading(), quote, now=1.0)
    size = Decimal(20) / Decimal("0.0054")
    assert opp.amount_in_raw == int(size.quantize(Decimal("0.0001"), rounding="ROUND_FLOOR") * 10**18)
    assert opp.limit == loose_rules("WOD-USDT").round_price(Decimal("0.00547") * (1 + Decimal("0.0025")), "buy")
    assert opp.cex_price == 0.00547


@pytest.mark.asyncio
async def test_a_rehearsal_forces_a_direction_and_says_so(monkeypatch):
    monkeypatch.setattr(runner, "taker_condition", lambda *a, **k: _condition(direction=""))

    async def quote(direction, amount):
        return 3_600 * 10**18

    _, opp = await price_opportunity(_setup(), None, Settings(notional=20.0), _Book(), _Reading(), quote, now=1.0,
                                     force_direction=Direction.BUY_DEX_SELL_CEX)
    assert opp.forced and opp.decision.trade and "REHEARSAL" in opp.decision.reason


# -- funding and the sale inventory ------------------------------------------------------


def _opportunity(direction=Direction.BUY_DEX_SELL_CEX, pnl=0.095) -> Opportunity:
    priced = Executable(direction=direction, dex_quote=Decimal(20), dex_base=Decimal(3700), size=Decimal(3700),
                        limit=Decimal("0.00543"), cex_filled=Decimal(3700), cex_quote=Decimal("20.165"),
                        cex_fee=Decimal("0.06"), gas_usd=0.01, pnl_usd=pnl)
    return Opportunity(direction=direction, condition=_condition(direction), decision=Decision(True, direction, "ok"),
                       priced=priced, amount_in_raw=20 * 10**18, quoted_out_raw=3_700 * 10**18,
                       limit=Decimal("0.00543"), cex_price=0.00545, book=_Book(), book_age=0.1,
                       book_source="websocket", reading=_Reading(), decided_at=1.0)


FUNDED = {"wallet USDT": Decimal(25), "wallet WOD": Decimal(0), "wallet BNB": Decimal("0.003"),
          "kucoin WOD": Decimal(4000), "kucoin USDT": Decimal(25), "kucoin KCS": Decimal(0)}


def test_a_funded_direction_has_no_problem():
    assert funding_problem(_setup(), _opportunity(), FUNDED, Decimal("0.0001")) == ""


@pytest.mark.parametrize("key, value, words", [
    ("wallet USDT", Decimal(5), "the wallet holds 5 USDT"),
    ("wallet BNB", Decimal(0), "for gas"),
    ("kucoin WOD", Decimal(100), "KuCoin: WOD"),
])
def test_each_missing_balance_is_named(key, value, words):
    balances = {**FUNDED, key: value}
    assert words in funding_problem(_setup(), _opportunity(), balances, Decimal("0.0001"))


def test_a_sale_on_chain_needs_the_wallets_token_and_kucoins_dollars():
    problem = funding_problem(_setup(), _opportunity(Direction.BUY_CEX_SELL_DEX), FUNDED, Decimal("0.0001"))
    assert "the wallet holds 0 WOD" in problem


def test_the_sale_inventory_is_bought_only_when_short_and_affordable():
    setup, settings = _setup(), Settings(notional=20.0, margin_bps=25.0)
    enough = inventory_plan(setup, settings, {**FUNDED, "kucoin WOD": Decimal(5000)}, 0.0054, 0.00547, 0.003)
    assert enough.buy_size == 0
    short = inventory_plan(setup, settings, {**FUNDED, "kucoin WOD": Decimal(0), "kucoin USDT": Decimal(40)},
                           0.0054, 0.00547, 0.003)
    # 20 / 0.0054 = 3,703.7037 WOD, x1.03 room, x1.01 delivery headroom, on the 0.0001 step
    assert short.needed >= Decimal("3852.5") and short.buy_size == short.needed
    assert short.limit == setup.rules.round_price(Decimal("0.00547") * Decimal("1.0025"), "buy")
    assert not short.problem
    assert short.cost == short.buy_size * short.limit * Decimal("1.003")
    poor = inventory_plan(setup, settings, {**FUNDED, "kucoin WOD": Decimal(0), "kucoin USDT": Decimal(5)},
                          0.0054, 0.00547, 0.003)
    assert "KuCoin holds 5 USDT" in poor.problem


# -- the gate ------------------------------------------------------------------------


ALL_GOOD = dict(wanted=True, wallet_can_sign=True, simulated_funds=False, kucoin_key=True, preflight_problems=[],
                force_direction="", private_send_route=True, blockers=[], halted="", open_positions=0,
                unreadable_audit_lines=0, loss_today_usd=0.0, max_daily_loss_usd=5.0, confirmed=True)


def test_everything_in_order_arms():
    assert arming_gate(**ALL_GOOD) == (True, [])


def test_not_asked_is_never_armed():
    assert arming_gate(**{**ALL_GOOD, "wanted": False}) == (False, [])


@pytest.mark.parametrize("change, words", [
    ({"wallet_can_sign": False}, "wallet key"),
    ({"simulated_funds": True}, "wallet key"),
    ({"kucoin_key": False}, "KuCoin key"),
    ({"preflight_problems": ["the key has the Transfer permission"]}, "Transfer"),
    ({"force_direction": Direction.BUY_DEX_SELL_CEX}, "dry run"),
    ({"private_send_route": False}, "private send route"),
    ({"blockers": ["exposed cycle 0xabc is not resolved"]}, "0xabc"),
    ({"halted": "daily loss limit"}, "halted"),
    ({"open_positions": 1}, "position(s) open"),
    ({"unreadable_audit_lines": 2}, "cannot be read"),
    ({"loss_today_usd": 5.0}, "already reaches"),
    ({"confirmed": False}, "confirmed"),
])
def test_each_missing_condition_refuses_on_its_own(change, words):
    armed, problems = arming_gate(**{**ALL_GOOD, **change})
    assert not armed and any(words in problem for problem in problems)


# -- the loop ------------------------------------------------------------------------


class _Clock:
    def __init__(self):
        self.now = 1_000.0

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += max(seconds, 0.001)


class _Tape:
    books = pools = 0

    def start(self):
        pass

    async def stop(self):
        pass


class _Venues:
    def __init__(self, balances=None, pool_error=None):
        self._balances = dict(balances or FUNDED)
        self.balance_reads = 0
        self.previews = 0
        self.pool_error = pool_error
        self.book_age = 0.1
        self.rest_reads = 0
        self.market_issue = ""

    def book(self):
        return _Book(), self.book_age, "websocket"

    async def rest_book(self):
        self.rest_reads += 1
        return _Book(), 0.0, "REST"

    async def market_problem(self):
        return self.market_issue

    async def pool(self):
        if self.pool_error:
            raise self.pool_error
        return _Reading()

    async def quote(self, direction, amount):
        return 3_700 * 10**18

    async def balances(self):
        self.balance_reads += 1
        return dict(self._balances)

    def prices(self):
        return {"USDT": 1.0, "BNB": 600.0}

    async def gas_price(self):
        return 50_000_000

    def tape(self):
        return _Tape()

    async def neighbours(self, block, tx_hash):
        pass

    async def hedge_preview(self, opp):
        self.previews += 1
        return {"body": "dry"}


def _sent(pnl=0.05):
    return CycleOutcome(direction=Direction.BUY_DEX_SELL_CEX, complete=True, pnl_usd=pnl,
                        dex=SwapResult(tx_hash="0xabc", sent=True, mined=True, succeeded=True, block_number=9))


class _Runner:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    async def run(self, plan, symbol, direction, *, cex_price, prices_usd, notional_usd=None):
        self.calls += 1
        outcome = self.outcomes.pop(0) if self.outcomes else _sent()
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _loop(tmp_path, monkeypatch, *, outcomes=(), opportunities=None, armed=True, rails=None, venues=None,
          differences=(), **settings):
    clock = _Clock()
    scripted = list(opportunities) if opportunities is not None else None

    async def fake_price(*args, **kwargs):
        if scripted is None:
            return _condition(), _opportunity()
        return (_condition(), scripted.pop(0)) if scripted else (_condition(direction=""), None)

    monkeypatch.setattr(runner, "price_opportunity", fake_price)
    monkeypatch.setattr(runner, "reconcile", lambda *a, **k: (list(differences), "as reported"))
    defaults = dict(notional=20.0, max_cycles=3, interval_s=1.0, cooldown_s=5.0, observe_s=0.0,
                    heartbeat_s=1e9, refresh_s=1e9)
    defaults.update(settings)
    loop = LiveLoop(setup=_setup(), settings=Settings(**defaults), config=None, venues=venues or _Venues(),
                    cycle_runner=_Runner(outcomes), rails=rails or OpenRails(), armed=armed,
                    wallet_address=TEST_ADDRESS, live_dir=tmp_path, clock=clock, sleep=clock.sleep,
                    out=lambda line: None)
    return loop


@pytest.mark.asyncio
async def test_it_stops_after_the_cycles_it_was_given_and_adds_up_the_pnl(tmp_path, monkeypatch):
    loop = _loop(tmp_path, monkeypatch, outcomes=[_sent(0.05), _sent(-0.02), _sent(0.01)])
    summary = await loop.run()
    assert summary.cycles == summary.sent == summary.complete == 3
    assert summary.pnl_usd == pytest.approx(0.04)
    assert "--max-cycles 3" in summary.stopped
    lines = (tmp_path / runner.LOG_NAME).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    assert loop.venues.balance_reads == 1 + 3 + 1  # the start, after each sent cycle, the closing valuation


@pytest.mark.asyncio
async def test_a_halt_stops_it_before_anything_runs(tmp_path, monkeypatch):
    rails = OpenRails()
    rails.halted = "KILL file present"
    loop = _loop(tmp_path, monkeypatch, rails=rails)
    summary = await loop.run()
    assert summary.cycles == 0 and "KILL" in summary.stopped and loop.cycle_runner.calls == 0


@pytest.mark.asyncio
async def test_ctrl_c_stops_it_before_the_next_step(tmp_path, monkeypatch):
    loop = _loop(tmp_path, monkeypatch, outcomes=[_sent()])
    loop.stop_requested = True
    summary = await loop.run()
    assert summary.cycles == 0 and "Ctrl+C" in summary.stopped


@pytest.mark.asyncio
async def test_the_time_limit_stops_it(tmp_path, monkeypatch):
    loop = _loop(tmp_path, monkeypatch, opportunities=[], until=1_010.0)
    summary = await loop.run()
    assert summary.cycles == 0 and "time is up" in summary.stopped


@pytest.mark.asyncio
async def test_an_unfunded_direction_is_skipped_not_traded(tmp_path, monkeypatch):
    venues = _Venues(balances={**FUNDED, "wallet USDT": Decimal(0)})
    loop = _loop(tmp_path, monkeypatch, venues=venues, until=1_005.0)
    summary = await loop.run()
    assert loop.cycle_runner.calls == 0 and summary.skipped_unfunded > 0


@pytest.mark.asyncio
async def test_a_failed_reconciliation_halts_the_loop(tmp_path, monkeypatch):
    rails = OpenRails()
    loop = _loop(tmp_path, monkeypatch, outcomes=[_sent()], rails=rails,
                 differences=["kucoin USDT: expected 25, venue reports 20"])
    summary = await loop.run()
    assert summary.sent == 1 and "reconciliation" in rails.halted and "halted" in summary.stopped


@pytest.mark.asyncio
async def test_refusals_before_sending_stop_it_after_too_many(tmp_path, monkeypatch):
    refused = CycleOutcome(direction=Direction.BUY_DEX_SELL_CEX, reason="swap refused: simulation below minimum")
    loop = _loop(tmp_path, monkeypatch, outcomes=[refused] * runner.MAX_REFUSALS_IN_A_ROW, max_cycles=100)
    summary = await loop.run()
    assert summary.cycles == 0 and summary.refused == runner.MAX_REFUSALS_IN_A_ROW
    assert "refused before sending" in summary.stopped


@pytest.mark.asyncio
async def test_an_armed_swap_that_was_not_sent_never_previews_a_hedge(tmp_path, monkeypatch):
    """Unsent while armed, a 'preview' would be a real order hedging nothing."""
    unsent = CycleOutcome(direction=Direction.BUY_DEX_SELL_CEX, reason="simulated output below the minimum",
                          dex=SwapResult(sent=False, reason="simulated output below the minimum"))
    venues = _Venues()
    loop = _loop(tmp_path, monkeypatch, outcomes=[unsent], venues=venues, max_cycles=1)
    await loop.run()
    assert venues.previews == 0


@pytest.mark.asyncio
async def test_a_dry_run_previews_the_hedge(tmp_path, monkeypatch):
    unsent = CycleOutcome(direction=Direction.BUY_DEX_SELL_CEX, reason="not armed",
                          dex=SwapResult(sent=False, reason="not armed"))
    venues = _Venues()
    loop = _loop(tmp_path, monkeypatch, outcomes=[unsent], venues=venues, max_cycles=1, armed=False)
    summary = await loop.run()
    assert venues.previews == 1 and summary.cycles == 1 and summary.sent == 0


@pytest.mark.asyncio
async def test_read_errors_are_retried_then_stop_it(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "MAX_READ_ERRORS_IN_A_ROW", 5)
    venues = _Venues(pool_error=ConnectionError("node down"))

    async def real_price(*args, **kwargs):
        pytest.fail("no pricing without a pool reading")

    loop = _loop(tmp_path, monkeypatch, venues=venues)
    monkeypatch.setattr(runner, "price_opportunity", real_price)
    summary = await loop.run()
    assert "5 market reads in a row failed" in summary.stopped


@pytest.mark.asyncio
async def test_an_error_inside_a_cycle_halts(tmp_path, monkeypatch):
    rails = OpenRails()
    loop = _loop(tmp_path, monkeypatch, outcomes=[RuntimeError("boom")], rails=rails)
    summary = await loop.run()
    assert "unexpected error during a cycle" in rails.halted and "halted" in summary.stopped


def test_a_forced_direction_never_runs_armed(tmp_path, monkeypatch):
    with pytest.raises(UnsafePlan):
        _loop(tmp_path, monkeypatch, armed=True, force_direction=Direction.BUY_DEX_SELL_CEX)


# -- the review of 2026-09-29 ---------------------------------------------------------------


def test_the_inventory_is_capped_at_one_cycle_on_each_venue():
    """The wallet's token counts: one-way flow cannot grow the position past two
    cycles' worth, and KuCoin can still be topped up while the wallet holds the
    other direction's share (live session, 2026-09-30)."""
    setup, settings = _setup(), Settings(notional=20.0, margin_bps=25.0)
    capped = inventory_plan(setup, settings, {**FUNDED, "kucoin WOD": Decimal(0), "wallet WOD": Decimal(7800)},
                            0.0054, 0.00547, 0.003)
    assert capped.buy_size == 0 and "cap" in capped.note and capped.position == Decimal(7800)
    both = inventory_plan(setup, settings, {**FUNDED, "kucoin WOD": Decimal(1000), "wallet WOD": Decimal(1500)},
                          0.0054, 0.00547, 0.003)
    assert both.buy_size == both.needed - Decimal(1000)  # KuCoin topped up to one cycle despite the wallet's share
    near = inventory_plan(setup, settings, {**FUNDED, "kucoin WOD": Decimal(0), "wallet WOD": Decimal(3900)},
                          0.0054, 0.00547, 0.003)
    assert near.buy_size == (2 * near.needed - Decimal(3900))  # the cap binds before KuCoin's full need


def test_a_hedge_closing_a_settled_swap_passes_the_kill_file_and_nothing_else_does(tmp_path):
    from arbsim.live.safety import HEDGE, KILL_FILE, SafetyRails, TradingHalted

    rails = SafetyRails(tmp_path, armed=True)
    (tmp_path / KILL_FILE).write_text("operator: stop", encoding="utf-8")
    rails.check(10.0, kind=HEDGE, closing=True)  # the swap has settled: it must be hedged
    with pytest.raises(TradingHalted):
        rails.check(10.0, kind=HEDGE)  # the inventory buy, or any other exchange order
    with pytest.raises(TradingHalted):
        rails.check(10.0)  # a new swap
    with pytest.raises(ValueError):
        rails.check(10.0, closing=True)  # only a hedge closes a swap


@pytest.mark.asyncio
async def test_the_cycle_marks_its_hedge_as_closing():
    from arbsim.live.cycle import CycleRunner
    from arbsim.live.kucoin_trade import Fill

    from .live_fakes import serve_loose_rules
    from .test_live_accounting import PRICES, _plan

    placed = []

    class _Swap:
        async def execute(self, plan, notional_usd=None):
            return SwapResult(tx_hash="0xabc", sent=True, mined=True, succeeded=True, gas_used=100_000,
                              effective_gas_price=10**9, simulated_out_raw=1000 * 10**18,
                              delivered_out_raw=1000 * 10**18)

        async def decimals(self, chain, token):
            return 18

    class _Hedge:
        symbol_rules = staticmethod(serve_loose_rules)

        async def place_limit_ioc(self, symbol, side, size_base, limit_price, client_id=None, closing=False):
            placed.append(closing)

            class _Order:
                order_id = "ord-1"
                dry = False

            return _Order()

        async def confirm_fill(self, order_id, symbol, checks=1, delay=0.0, matched_size=None):
            return Fill.from_status({"id": order_id, "isActive": False, "dealSize": "1000", "dealFunds": "51",
                                     "fee": "0.05", "feeCurrency": "USDT"})

    outcome = await CycleRunner(trader=_Swap(), cex=_Hedge(), rails=OpenRails()).run(
        _plan(), "POP-USDT", Direction.BUY_DEX_SELL_CEX, cex_price=0.051, prices_usd=PRICES)
    assert outcome.complete and placed == [True]


@pytest.mark.asyncio
async def test_an_old_book_is_read_again_before_a_trade(tmp_path, monkeypatch):
    sources = []

    async def price(*args, **kwargs):
        sources.append(kwargs.get("book_source"))
        if kwargs.get("book_source") == "REST":
            return _condition(direction=""), None  # the snapshot shows no gap after all
        return _condition(), _opportunity()

    venues = _Venues()
    venues.book_age = 30.0  # the stream's book has not changed for 30 s
    loop = _loop(tmp_path, monkeypatch, venues=venues, until=1_003.0)
    monkeypatch.setattr(runner, "price_opportunity", price)
    summary = await loop.run()
    assert venues.rest_reads > 0 and "REST" in sources
    assert loop.cycle_runner.calls == 0 and summary.cycles == 0


@pytest.mark.asyncio
async def test_an_armed_swap_not_sent_is_a_refusal_not_a_cycle(tmp_path, monkeypatch):
    unsent = CycleOutcome(direction=Direction.BUY_DEX_SELL_CEX, reason="simulated output below the minimum",
                          dex=SwapResult(sent=False, reason="simulated output below the minimum"))
    loop = _loop(tmp_path, monkeypatch, outcomes=[unsent, unsent, unsent], max_cycles=1)
    summary = await loop.run()
    assert summary.refused == 3 and summary.cycles == 1 and summary.sent == 1  # the fourth was sent


@pytest.mark.asyncio
async def test_a_market_closed_to_trading_stops_it(tmp_path, monkeypatch):
    venues = _Venues()
    venues.market_issue = "WOD-USDT is not open for trading"
    loop = _loop(tmp_path, monkeypatch, venues=venues, refresh_s=0.0)
    summary = await loop.run()
    assert "not open for trading" in summary.stopped and loop.cycle_runner.calls == 0


@pytest.mark.asyncio
async def test_a_refusal_inside_a_cycle_does_not_make_the_next_read_error_a_halt(tmp_path, monkeypatch):
    rails = OpenRails()
    venues = _Venues()
    loop = _loop(tmp_path, monkeypatch, outcomes=[UnsafePlan("router not verified")], rails=rails, venues=venues,
                 max_cycles=1)
    original = venues.pool
    calls = {"n": 0}

    async def pool_then_fail():
        calls["n"] += 1
        if calls["n"] == 2:
            raise ConnectionError("node hiccup")
        return await original()

    venues.pool = pool_then_fail
    summary = await loop.run()
    assert not rails.halted and summary.refused == 1 and summary.cycles == 1


@pytest.mark.asyncio
async def test_ctrl_c_cuts_a_pause_short(tmp_path, monkeypatch):
    loop = _loop(tmp_path, monkeypatch)
    start = loop.clock()

    async def stop_soon(seconds):
        loop.clock.now += seconds
        loop.stop_requested = True

    loop.sleep = stop_soon
    await loop.pause(3600.0)
    assert loop.clock() - start < 1.0


# -- the first live session (2026-09-30) ------------------------------------------------------


def test_the_gap_a_cycle_needs_includes_the_minimum_profit(tmp_path, monkeypatch):
    """$0.10 on a $10 cycle is 100 bps over break-even: the heartbeat said 67.4 while ~137 were needed."""
    loop = _loop(tmp_path, monkeypatch, notional=10.0, min_profit_usd=0.10)
    assert loop.needs_bps(_condition()) == pytest.approx(34.6 + 100.0)
    cheap = _loop(tmp_path, monkeypatch, notional=10.0, min_profit_usd=0.01)
    assert cheap.needs_bps(_condition()) == pytest.approx(64.6)  # the condition's own margin binds


@pytest.mark.asyncio
async def test_a_refused_signal_is_journalled_with_its_reason(tmp_path, monkeypatch):
    from arbsim.live import journal as journal_module

    refused = _opportunity()
    refused.decision = Decision(False, refused.direction, "the cycle makes $0.05, under the $0.10 minimum")
    path = journal_module.open_journal(tmp_path / "j", "WOD")
    try:
        loop = _loop(tmp_path, monkeypatch, opportunities=[refused, refused], until=1_004.0)
        summary = await loop.run()
    finally:
        journal_module.close_journal()
    lines = [__import__("json").loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    misses = [line for line in lines if line.get("event") == "near_miss"]
    assert summary.near_misses == 2 and loop.cycle_runner.calls == 0
    assert len(misses) == 1  # the second fell inside the 5 s rate limit
    assert "under the $0.10 minimum" in misses[0]["reason"] and misses[0]["bids"] and misses[0]["asks"]


def test_the_swap_may_lose_only_the_decided_profit_above_the_minimum(tmp_path, monkeypatch):
    """Decided $0.035 on $10 with a $0.01 minimum: the swap may fill 25 bps under its quote, not 50."""
    loop = _loop(tmp_path, monkeypatch, notional=10.0, min_profit_usd=0.01, slippage_bps=50)
    opp = _opportunity(pnl=0.035)
    assert loop.slippage_bps(opp) == 25
    plan = loop.plan(opp)
    assert plan.min_out_raw == opp.quoted_out_raw * (10_000 - 25) // 10_000
    assert loop.slippage_bps(_opportunity(pnl=0.50)) == 50  # capped at --slippage-bps
    assert loop.slippage_bps(_opportunity(pnl=0.0101)) == 1  # never zero: a swap needs some room


# -- price or trading (2026-10-01) ------------------------------------------------------------

from arbsim.live.runner import decompose, portfolio  # noqa: E402

HOLDINGS = {"wallet WOD": Decimal(1700), "kucoin WOD": Decimal(1800), "wallet USDT": Decimal(10),
            "kucoin USDT": Decimal(20), "wallet BNB": Decimal("0.002"), "kucoin KCS": Decimal("0.3")}
TICKERS = {"USDT": 1.0, "BNB": 600.0, "KCS": 10.0}


def _snap(balances, mid, t=0.0):
    return portfolio(_setup(), balances, _Book(bid=mid - 0.00001, ask=mid + 0.00001), None, TICKERS, t)


def test_a_price_move_with_nothing_traded_is_all_price():
    split = decompose(_snap(HOLDINGS, 0.0055), _snap(HOLDINGS, 0.0050, 3600.0), booked_pnl_usd=0.0)
    assert split["price_effect"] == pytest.approx(3500 * -0.0005)
    assert split["trading_effect"] == pytest.approx(0.0) and split["outside_cycles"] == pytest.approx(0.0)
    assert split["change"] == pytest.approx(split["price_effect"]) and split["hours"] == pytest.approx(1.0)


def test_an_arbitrage_with_the_price_still_is_all_trading_and_matches_the_books():
    after = {**HOLDINGS, "kucoin USDT": Decimal("20.05"), "wallet BNB": Decimal("0.00199")}  # +$0.05, gas 0.00001 BNB
    split = decompose(_snap(HOLDINGS, 0.0055), _snap(after, 0.0055), booked_pnl_usd=0.05 - 0.006)
    assert split["price_effect"] == pytest.approx(0.0)
    assert split["trading_effect"] == pytest.approx(0.05 - 0.00001 * 600)
    assert split["outside_cycles"] == pytest.approx(0.0)


def test_both_at_once_add_up_exactly():
    after = {**HOLDINGS, "wallet WOD": Decimal(1690), "kucoin USDT": Decimal("20.10")}
    start, end = _snap(HOLDINGS, 0.0055), _snap(after, 0.0052)
    split = decompose(start, end, booked_pnl_usd=0.04)
    assert split["price_effect"] + split["trading_effect"] == pytest.approx(end.value - start.value)
    assert split["assets"]["WOD"]["trading_effect"] == pytest.approx(-10 * 0.0055)
    assert split["outside_cycles"] == pytest.approx(split["trading_effect"] - 0.04)


@pytest.mark.asyncio
async def test_the_loop_values_both_ends_and_the_report_prints_the_split(tmp_path, monkeypatch):
    from arbsim.live import journal as journal_module
    from scripts import live_report

    class _Moving(_Venues):
        """The price falls 10% during the session, and one cycle adds $0.05."""

        def __init__(self):
            super().__init__()
            self.reads = 0

        def book(self):
            mid = 0.0055 if self.reads <= 1 else 0.00495
            return _Book(bid=mid - 0.00001, ask=mid + 0.00001), 0.1, "websocket"

        async def balances(self):
            self.reads += 1
            held = dict(FUNDED)
            if self.reads > 1:
                held["kucoin USDT"] = held["kucoin USDT"] + Decimal("0.05")
            return held

    path = journal_module.open_journal(tmp_path / "j", "WOD")
    try:
        loop = _loop(tmp_path, monkeypatch, outcomes=[_sent(0.05)], venues=_Moving(), max_cycles=1)
        summary = await loop.run()
    finally:
        journal_module.close_journal()
    split = summary.portfolio
    held_wod = float(FUNDED["kucoin WOD"] + FUNDED["wallet WOD"])
    assert split["price_effect"] == pytest.approx(held_wod * (0.00495 - 0.0055))
    assert split["trading_effect"] == pytest.approx(0.05) and split["booked_by_cycles"] == pytest.approx(0.05)
    assert split["outside_cycles"] == pytest.approx(0.0, abs=1e-9)
    text = "\n".join(live_report.price_or_trading(live_report.load(path)))
    assert "from prices" in text and "booked by the cycles (the arbitrage): +$0.0500" in text


def test_the_gap_at_the_pools_quote_is_what_a_cycle_could_use():
    """2026-10-01 13:41:56: the shown price said 89.4 bps; $9 bought 1,600.3 WOD, 0.0056238 each."""
    opp = _opportunity()
    opp.priced = Executable(direction=Direction.BUY_DEX_SELL_CEX, dex_quote=Decimal(9), dex_base=Decimal("1600.3"),
                            size=Decimal("1600.3"), limit=Decimal("0.005626"), cex_filled=Decimal("1600.3"),
                            cex_quote=Decimal("9.025692"), cex_fee=Decimal("0.0217"), gas_usd=0.006, pnl_usd=-0.002)
    opp.cex_price = 0.00564
    assert LiveLoop.gap_at_quote(opp) == pytest.approx((0.00564 / (9 / 1600.3) - 1) * 1e4)
    assert 28 < LiveLoop.gap_at_quote(opp) < 30
