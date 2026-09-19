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

import pytest

from arbsim.live.cycle import CycleRunner, Direction
from arbsim.live.evm_trade import SwapResult, UnsafePlan

SYMBOL = "HANA-USDT"


class FakePlan:
    """Only the fields the runner reads: it does not price anything."""

    chain = "bsc"


class FakeTrader:
    def __init__(self, result: SwapResult | Exception):
        self.result = result
        self.calls = 0

    async def execute(self, plan, notional_usd):
        self.calls += 1
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class FakeOrder:
    def __init__(self, order_id="ord-1", dry=False):
        self.order_id = order_id
        self.dry = dry


class FakeCex:
    def __init__(self, fail_times=0, dry=False):
        self.fail_times = fail_times
        self.dry = dry
        self.calls: list[dict] = []

    async def place_market_order(self, symbol, side, size_base=None, funds_usd=None):
        self.calls.append(
            {"symbol": symbol, "side": side, "size": size_base, "funds": funds_usd}
        )
        if len(self.calls) <= self.fail_times:
            raise RuntimeError("exchange said no")
        return FakeOrder(dry=self.dry)


class FakeRails:
    def __init__(self, halted=False):
        self._halted = halted
        self.events: list[tuple] = []
        self.halt_reason = ""

    def is_halted(self):
        return (self._halted, "kill file present" if self._halted else "")

    def record(self, event, payload):
        self.events.append((event, payload))

    def halt(self, reason):
        self._halted = True
        self.halt_reason = reason


def _runner(dex_result, fail_times=0, dry=False, rails=None):
    return CycleRunner(
        trader=FakeTrader(dex_result),
        cex=FakeCex(fail_times=fail_times, dry=dry),
        rails=rails,
    )


def _settled():
    return SwapResult(tx_hash="0xabc", sent=True, mined=True, succeeded=True)


async def _run(runner, **kw):
    params = dict(
        plan=FakePlan(),
        cex_symbol=SYMBOL,
        direction=Direction.BUY_DEX_SELL_CEX,
        notional_usd=50.0,
        cex_size_base=100.0,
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


class TestTheHappyPath:
    @pytest.mark.asyncio
    async def test_both_legs_complete(self):
        runner = _runner(_settled())
        outcome = await _run(runner)
        assert outcome.complete is True
        assert outcome.exposed is False
        assert outcome.cex_filled is True

    @pytest.mark.asyncio
    async def test_a_sell_is_sized_in_base_and_a_buy_in_funds(self):
        """KuCoin's own convention: leaving a cycle we know the tokens."""
        sell = _runner(_settled())
        await _run(sell, direction=Direction.BUY_DEX_SELL_CEX, cex_size_base=100.0)
        assert sell.cex.calls[0]["side"] == "sell"
        assert sell.cex.calls[0]["size"] == 100.0

        buy = _runner(_settled())
        await _run(
            buy,
            direction=Direction.BUY_CEX_SELL_DEX,
            cex_size_base=None,
            cex_funds_usd=50.0,
        )
        assert buy.cex.calls[0]["side"] == "buy"
        assert buy.cex.calls[0]["funds"] == 50.0

    @pytest.mark.asyncio
    async def test_the_wrong_sizing_for_the_side_is_refused(self):
        """A buy sized in tokens would spend an amount nobody computed."""
        runner = _runner(_settled())
        with pytest.raises(UnsafePlan, match="funds"):
            await _run(
                runner,
                direction=Direction.BUY_CEX_SELL_DEX,
                cex_size_base=100.0,
                cex_funds_usd=None,
            )

    @pytest.mark.asyncio
    async def test_a_dry_order_is_not_recorded_as_filled(self):
        runner = _runner(_settled(), dry=True)
        outcome = await _run(runner)
        assert outcome.complete is True
        assert outcome.cex_filled is False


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
