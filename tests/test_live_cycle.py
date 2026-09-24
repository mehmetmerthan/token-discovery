"""Tests for the half-failed cycle, which is the only new risk in going live.

The simulator settles both legs atomically. No venue does. A swap can
revert after seconds; a market order fills instantly and cannot be
recalled. The gap between them is leg risk, and these tests are almost
entirely about the states nobody wants:

* the swap reverts -- nothing happened, so nothing is owed;
* the swap settles and the hedge does not -- a position exists that nobody
  chose, and the bot must say so and stop rather than improvise.

The ordering is the design: the leg that can fail for free goes first. A
test that lets the CEX leg run before a reverting swap would be asserting
the opposite of what this module is for.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

import arbsim.live.cycle as cycle_module
from arbsim.live.cycle import CycleRunner, Direction
from arbsim.live.evm_trade import SwapPlan, SwapResult, UnsafePlan
from arbsim.live.kucoin_trade import ABSENT, Fill, OrderLookup

from .live_fakes import serve_loose_rules

SYMBOL = "HANA-USDT"
USDT = "0x55d398326f99059ff775485246999027b3197955"
HANA = "0x2222222222222222222222222222222222222222"
WALLET = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
PRICES = {"BNB": 600.0, "USDT": 1.0}


@pytest.fixture(autouse=True)
def _no_retry_delay(monkeypatch):
    monkeypatch.setattr(cycle_module, "CEX_RETRY_DELAY", 0.0)
    monkeypatch.setattr(cycle_module, "CEX_LOOKUP_DELAY", 0.0)


def _plan(direction=Direction.BUY_DEX_SELL_CEX) -> SwapPlan:
    """A real plan: the runner reads which side is the quote from it."""
    if direction == Direction.BUY_DEX_SELL_CEX:
        token_in, token_out = USDT, HANA
        amount_in, quoted = 50 * 10**18, 100 * 10**18
    else:
        token_in, token_out = HANA, USDT
        amount_in, quoted = 100 * 10**18, 50 * 10**18
    return SwapPlan(
        chain="bsc", dex="pancakeswap", kind="v3",
        token_in=token_in, token_out=token_out,
        amount_in_raw=amount_in, min_out_raw=quoted * 995 // 1000,
        quoted_out_raw=quoted, recipient=WALLET, fee_bps=1.0,
        pool_factory="0x0bfbcf9fa4f9c56b0f40a671ad40e0805a091865",
        quote_token=USDT, quote_usd=1.0,
    )


class FakeTrader:
    def __init__(self, result: SwapResult | Exception):
        self.result = result
        self.calls = 0

    async def execute(self, plan, notional_usd=None):
        self.calls += 1
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    async def decimals(self, chain, token):
        return 18


class FakeOrder:
    def __init__(self, order_id="ord-1", dry=False):
        self.order_id = order_id
        self.dry = dry


class FakeCex:
    def __init__(self, fail_times=0, dry=False):
        self.fail_times = fail_times
        self.dry = dry
        self.calls: list[dict] = []

    async def place_limit_ioc(self, symbol, side, size_base, limit_price, client_id=None):
        self.calls.append(
            {"symbol": symbol, "side": side, "size": size_base, "price": limit_price}
        )
        if len(self.calls) <= self.fail_times:
            raise RuntimeError("exchange said no")
        return FakeOrder(dry=self.dry)

    async def confirm_fill(self, order_id, checks=1, delay=0.0):
        size = self.calls[-1]["size"]
        return Fill(order_id=order_id, size=size, funds=size * Decimal("0.505"),
                    fee=Decimal("0.05"), fee_currency="USDT", active=False,
                    raw={"id": order_id, "dealSize": str(size)})

    async def find_order(self, client_oid):
        # The failures above never reach the exchange: it has no such order.
        return OrderLookup(ABSENT, detail="order not exist")

    symbol_rules = staticmethod(serve_loose_rules)


class FakeRails:
    def __init__(self, halted=False):
        self._halted = halted
        self.events: list[tuple] = []
        self.halt_reason = ""
        self.settled: list[float] = []

    def is_halted(self):
        return (self._halted, "kill file present" if self._halted else "")

    def check(self, notional_usd, now=None, **kwargs):
        if self._halted:
            from arbsim.live.safety import TradingHalted

            raise TradingHalted("kill file present")

    def record(self, event, payload):
        self.events.append((event, payload))

    def halt(self, reason):
        self._halted = True
        self.halt_reason = reason

    def note_settled(self, pnl):
        self.settled.append(pnl)

    def note_pnl(self, pnl):
        self.settled.append(pnl)


def _runner(dex_result, fail_times=0, dry=False, rails=None):
    return CycleRunner(
        trader=FakeTrader(dex_result),
        cex=FakeCex(fail_times=fail_times, dry=dry),
        rails=rails,
    )


def _settled():
    return SwapResult(
        tx_hash="0xabc", sent=True, mined=True, succeeded=True,
        simulated_out_raw=100 * 10**18, delivered_out_raw=100 * 10**18,
    )


async def _run(runner, direction=Direction.BUY_DEX_SELL_CEX, **kw):
    params = dict(
        plan=_plan(direction),
        cex_symbol=SYMBOL,
        direction=direction,
        cex_price=0.5,
        prices_usd=PRICES,
    )
    params.update(kw)
    return await runner.run(**params)


class TestNothingHappenedSoNothingIsOwed:
    @pytest.mark.asyncio
    async def test_an_unsent_swap_never_reaches_the_cex(self):
        """Unarmed: the rehearsal must not place a real order."""
        runner = _runner(SwapResult(sent=False, reason="not armed"))
        outcome = await _run(runner)
        assert outcome.complete is False
        assert outcome.exposed is False
        assert runner.cex.calls == []

    @pytest.mark.asyncio
    async def test_a_reverted_swap_never_reaches_the_cex(self):
        """The whole point of swapping first: a revert costs only gas."""
        runner = _runner(
            SwapResult(tx_hash="0xabc", sent=True, mined=True, succeeded=False,
                       reason="mined but reverted")
        )
        outcome = await _run(runner)
        assert outcome.complete is False
        assert outcome.exposed is False
        assert runner.cex.calls == []

    @pytest.mark.asyncio
    async def test_a_refused_plan_never_reaches_the_cex(self):
        runner = _runner(UnsafePlan("router mismatch"))
        outcome = await _run(runner)
        assert "swap refused" in outcome.reason
        assert outcome.exposed is False
        assert runner.cex.calls == []

    @pytest.mark.asyncio
    async def test_a_halted_bot_does_not_swap_either(self):
        rails = FakeRails(halted=True)
        runner = _runner(_settled(), rails=rails)
        outcome = await _run(runner)
        assert "halted" in outcome.reason
        assert runner.trader.calls == 0
        assert runner.cex.calls == []

    @pytest.mark.asyncio
    async def test_a_plan_that_trades_the_wrong_way_is_refused(self):
        """A buy-on-DEX cycle handed a swap that sells would hedge the
        wrong side and double the position instead of closing it."""
        runner = _runner(_settled())
        with pytest.raises(UnsafePlan, match="buys"):
            await _run(runner, plan=_plan(Direction.BUY_CEX_SELL_DEX))
        assert runner.trader.calls == 0


class TestTheHappyPath:
    @pytest.mark.asyncio
    async def test_both_legs_complete(self):
        runner = _runner(_settled())
        outcome = await _run(runner)
        assert outcome.complete is True
        assert outcome.exposed is False
        assert outcome.cex_filled is True

    @pytest.mark.asyncio
    async def test_a_dex_buy_is_hedged_by_a_cex_sell_and_vice_versa(self):
        """KuCoin's own convention: leaving a cycle we know the tokens."""
        sell = _runner(_settled())
        await _run(sell, direction=Direction.BUY_DEX_SELL_CEX)
        assert sell.cex.calls[0]["side"] == "sell"
        assert sell.cex.calls[0]["size"] == 100

        buy = _runner(_settled())
        await _run(buy, direction=Direction.BUY_CEX_SELL_DEX)
        assert buy.cex.calls[0]["side"] == "buy"

    @pytest.mark.asyncio
    async def test_a_rehearsed_hedge_after_a_real_swap_is_an_open_position(self):
        """A dry order hedges nothing: if the swap really settled, the
        position it opened is open, and saying "complete" would hide it."""
        runner = _runner(_settled(), dry=True)
        outcome = await _run(runner)
        assert outcome.complete is False
        assert outcome.cex_filled is False
        assert outcome.exposed is True

    @pytest.mark.asyncio
    async def test_a_swap_and_a_hedge_armed_differently_are_refused(self):
        class ArmedTrader(FakeTrader):
            armed = True

        class UnarmedCex(FakeCex):
            armed = False

        runner = CycleRunner(trader=ArmedTrader(_settled()), cex=UnarmedCex())
        with pytest.raises(UnsafePlan, match="armed together"):
            await _run(runner)
        assert runner.trader.calls == 0


class TestTheHalfDoneCycle:
    @pytest.mark.asyncio
    async def test_a_transient_cex_failure_is_retried(self):
        """A market order on a liquid pair usually fails transiently."""
        runner = _runner(_settled(), fail_times=1)
        outcome = await _run(runner)
        assert outcome.complete is True
        assert outcome.exposed is False
        assert len(runner.cex.calls) == 2

    @pytest.mark.asyncio
    async def test_a_persistent_cex_failure_leaves_us_exposed(self):
        runner = _runner(_settled(), fail_times=99)
        outcome = await _run(runner)
        assert outcome.complete is False
        assert outcome.exposed is True
        assert "unhedged" in outcome.exposure_note

    @pytest.mark.asyncio
    async def test_retries_are_bounded(self):
        """Retrying forever turns one stuck leg into an unbounded loop."""
        runner = _runner(_settled(), fail_times=99)
        await _run(runner)
        assert len(runner.cex.calls) == 3  # one attempt plus two retries

    @pytest.mark.asyncio
    async def test_being_exposed_halts_the_bot(self):
        """Not an auto-unwind: that is how a bad minute becomes a bad day."""
        rails = FakeRails()
        runner = _runner(_settled(), fail_times=99, rails=rails)
        outcome = await _run(runner)
        assert outcome.exposed is True
        assert rails.is_halted()[0] is True
        assert "unhedged" in rails.halt_reason
        assert any(event == "exposed" for event, _ in rails.events)

    @pytest.mark.asyncio
    async def test_the_exposure_names_the_transaction_and_the_side(self):
        """A human resolving this needs to know exactly what is held."""
        runner = _runner(_settled(), fail_times=99)
        outcome = await _run(runner)
        assert "0xabc" in outcome.exposure_note
        assert SYMBOL in outcome.exposure_note

    @pytest.mark.asyncio
    async def test_a_fee_that_cannot_be_priced_halts_with_the_position_open(self):
        """Both legs done, books not: stop rather than book the fee as free."""

        class OddFeeCex(FakeCex):
            async def confirm_fill(self, order_id, checks=1, delay=0.0):
                size = self.calls[-1]["size"]
                return Fill(order_id=order_id, size=size, funds=Decimal("50.5"),
                            fee=Decimal("0.01"), fee_currency="XYZ", active=False)

        rails = FakeRails()
        runner = CycleRunner(trader=FakeTrader(_settled()), cex=OddFeeCex(), rails=rails)
        outcome = await _run(runner)
        assert outcome.pnl_usd is None
        assert rails.settled == []
        assert rails.is_halted()[0] is True
