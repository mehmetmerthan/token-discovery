"""The rails' own books: what is open, what it cost, and what survives a restart.

The review found the accounting inert in three ways.  An approval called
``note_order`` and took the only open-position slot, so the swap it enabled
was refused with ``LimitBreached`` -- and so was every later swap, because
nothing outside the tests ever called ``note_settled``.  The daily loss limit
could therefore never fire: nothing computed a realised P&L.  And every
counter lived in memory, so a restart forgot the day's notional, its orders
and its losses; only the KILL file survived.
"""

from __future__ import annotations

import json
import time

import pytest

from arbsim.live.cycle import CycleRunner, Direction
from arbsim.live.evm_trade import EvmTrader, SwapPlan, SwapResult
from arbsim.live.kucoin_trade import Fill
from arbsim.live.safety import EXPOSURE_FILE, KILL_FILE, Exposure, SafetyRails, TradingHalted
from arbsim.live.wallet import Wallet

from .live_fakes import OpenRails as _OpenBooks
from .live_fakes import serve_loose_rules
from .test_evm_trade import FACTORY, TEST_ADDRESS, TEST_KEY, TOKEN_IN, TOKEN_OUT, FakeRpc

OK_RECEIPT = {"status": "0x1", "gasUsed": hex(100_000), "effectiveGasPrice": hex(10**9)}


def _rails(tmp_path, **kwargs) -> SafetyRails:
    defaults = dict(directory=tmp_path, armed=True, max_trade_usd=100.0)
    defaults.update(kwargs)
    return SafetyRails(**defaults)


def _plan(**overrides) -> SwapPlan:
    base = dict(
        chain="bsc",
        dex="pancakeswap",
        kind="v3",
        token_in=TOKEN_IN,
        token_out=TOKEN_OUT,
        amount_in_raw=50 * 10**18,
        min_out_raw=995 * 10**18,
        quoted_out_raw=1000 * 10**18,
        recipient=TEST_ADDRESS,
        fee_bps=1.0,
        pool_factory=FACTORY,
        quote_token=TOKEN_IN,
        quote_usd=1.0,
    )
    base.update(overrides)
    return SwapPlan(**base)


class TestAnApprovalIsNotAPosition:
    @pytest.mark.asyncio
    async def test_the_swap_after_an_approval_is_sent(self, tmp_path):
        """The review's repro B: approval broadcast, swap refused forever."""
        rails = _rails(tmp_path, max_open_positions=1)
        trader = EvmTrader(
            rpc=FakeRpc(allowance=0, simulated=1000 * 10**18, receipt=OK_RECEIPT),
            wallet=Wallet(address=TEST_ADDRESS, _private_key=TEST_KEY),
            armed=True,
            rails=rails,
        )
        result = await trader.execute(_plan(), notional_usd=50.0)
        assert result.sent and result.succeeded
        assert len(trader.rpc.sent) == 2  # the approval, then the swap
        assert rails.exposure.open_positions == 1  # the swap's, not the approval's

    def test_an_approval_counts_as_a_transaction_not_as_notional(self, tmp_path):
        rails = _rails(tmp_path)
        rails.check(0.0, approval=True)
        rails.note_order(0.0, kind="approval")
        assert rails.exposure.open_positions == 0
        assert rails.exposure.notional_today_usd == 0.0
        assert rails.exposure.orders_placed == 1

    def test_the_daily_transaction_cap_binds_approvals_too(self, tmp_path):
        """Otherwise a loop of approvals is unbounded gas."""
        rails = _rails(tmp_path, max_orders_per_day=1)
        rails.note_order(0.0, kind="approval")
        with pytest.raises(Exception, match="orders today"):
            rails.check(0.0, approval=True)


class FakeFillCex:
    """A CEX whose order fills in full and reports what it filled."""

    symbol_rules = staticmethod(serve_loose_rules)

    def __init__(self, deal_funds: str, fee: str = "0.05", fee_currency: str = "USDT"):
        self.deal_funds = deal_funds
        self.fee = fee
        self.fee_currency = fee_currency
        self.placed: list[dict] = []

    async def place_limit_ioc(self, symbol, side, size_base, limit_price, client_id=None, closing=False):
        self.placed.append({"symbol": symbol, "side": side, "size": size_base, "price": limit_price})

        class _Order:
            order_id = "ord-1"
            dry = False

        return _Order()

    async def confirm_fill(self, order_id, symbol, checks=1, delay=0.0, matched_size=None):
        return Fill.from_status({
            "id": order_id,
            "isActive": False,
            "dealSize": "1000",
            "dealFunds": self.deal_funds,
            "fee": self.fee,
            "feeCurrency": self.fee_currency,
        })


class SettledTrader:
    """A swap that settled: spent 50 USDT for 1,000 tokens, 0.0001 BNB gas."""

    def __init__(self, rails):
        self.rails = rails

    async def execute(self, plan, notional_usd=None):
        self.rails.note_order(50.0, kind="swap")
        return SwapResult(
            tx_hash="0xabc", sent=True, mined=True, succeeded=True,
            gas_used=100_000, effective_gas_price=10**9,
            simulated_out_raw=1000 * 10**18, delivered_out_raw=1000 * 10**18,
        )

    async def decimals(self, chain, token):
        return 18


class RevertedTrader(SettledTrader):
    async def execute(self, plan, notional_usd=None):
        self.rails.note_order(50.0, kind="swap")
        return SwapResult(
            tx_hash="0xabc", sent=True, mined=True, succeeded=False,
            gas_used=100_000, effective_gas_price=10**9,
            reason="mined but reverted",
        )


PRICES = {"BNB": 600.0, "USDT": 1.0}


class TestACycleFreesItsSlotWithItsRealisedPnl:
    @pytest.mark.asyncio
    async def test_a_completed_cycle_is_settled_at_its_realised_pnl(self, tmp_path):
        rails = _rails(tmp_path)
        cex = FakeFillCex(deal_funds="51.00", fee="0.05")
        runner = CycleRunner(trader=SettledTrader(rails), cex=cex, rails=rails)
        outcome = await runner.run(
            _plan(), "POP-USDT", Direction.BUY_DEX_SELL_CEX,
            cex_price=0.051, prices_usd=PRICES,
        )
        assert outcome.complete is True
        assert rails.exposure.open_positions == 0
        # +51.00 sold on KuCoin, -50.00 spent on chain, -0.05 fee,
        # -0.0001 BNB of gas at $600 = -$0.06.
        assert outcome.pnl_usd == pytest.approx(51.00 - 50.00 - 0.05 - 0.06)
        assert rails.exposure.realised_pnl_usd == pytest.approx(outcome.pnl_usd)

    @pytest.mark.asyncio
    async def test_a_reverted_swap_frees_its_slot_and_books_the_gas(self, tmp_path):
        rails = _rails(tmp_path)
        runner = CycleRunner(trader=RevertedTrader(rails), cex=FakeFillCex("0"), rails=rails)
        outcome = await runner.run(
            _plan(), "POP-USDT", Direction.BUY_DEX_SELL_CEX,
            cex_price=0.051, prices_usd=PRICES,
        )
        assert outcome.complete is False
        assert rails.exposure.open_positions == 0
        assert rails.exposure.realised_pnl_usd == pytest.approx(-0.06)

    @pytest.mark.asyncio
    async def test_losses_reach_the_daily_limit_and_halt(self, tmp_path):
        """The limit the review called inert, now fed by real cycles."""
        rails = _rails(tmp_path, max_daily_loss_usd=1.0, max_open_positions=5)
        cex = FakeFillCex(deal_funds="48.00", fee="0.05")  # a $2.11 losing cycle
        runner = CycleRunner(trader=SettledTrader(rails), cex=cex, rails=rails)
        await runner.run(
            _plan(), "POP-USDT", Direction.BUY_DEX_SELL_CEX,
            cex_price=0.051, prices_usd=PRICES,
        )
        with pytest.raises(TradingHalted):
            rails.check(10.0)

    @pytest.mark.asyncio
    async def test_a_cycle_that_cannot_price_its_gas_is_refused_before_it_starts(self, tmp_path):
        """A P&L that cannot be computed would leave the loss limit blind."""
        rails = _rails(tmp_path)
        trader = SettledTrader(rails)
        runner = CycleRunner(trader=trader, cex=FakeFillCex("51"), rails=rails)
        outcome = await runner.run(
            _plan(), "POP-USDT", Direction.BUY_DEX_SELL_CEX,
            cex_price=0.051, prices_usd={"USDT": 1.0},
        )
        assert outcome.dex is None
        assert "BNB" in outcome.reason


class TestTheBooksSurviveARestart:
    def test_exposure_is_written_and_reloaded(self, tmp_path):
        first = _rails(tmp_path)
        first.check(40.0)
        first.note_order(40.0)
        first.note_settled(-3.5)
        first.note_order(20.0)

        revived = _rails(tmp_path)
        assert revived.exposure.notional_today_usd == pytest.approx(60.0)
        assert revived.exposure.orders_placed == 2
        assert revived.exposure.open_positions == 1
        assert revived.exposure.realised_pnl_usd == pytest.approx(-3.5)
        assert (tmp_path / EXPOSURE_FILE).exists()

    def test_a_restart_does_not_reopen_the_daily_notional(self, tmp_path):
        """A crash-and-restart used to hand the bot a fresh daily budget."""
        first = _rails(tmp_path, max_daily_notional_usd=100.0, max_open_positions=9)
        for _ in range(4):
            first.check(25.0)
            first.note_order(25.0)
        revived = _rails(tmp_path, max_daily_notional_usd=100.0, max_open_positions=9)
        with pytest.raises(Exception, match="daily notional"):
            revived.check(1.0)

    def test_an_unreadable_record_halts_rather_than_starting_from_zero(self, tmp_path):
        (tmp_path / EXPOSURE_FILE).write_text("{not json", encoding="utf-8")
        rails = _rails(tmp_path)
        halted, reason = rails.is_halted()
        assert halted and "exposure" in reason
        with pytest.raises(TradingHalted):
            rails.check(1.0)

    def test_the_record_is_plain_json(self, tmp_path):
        rails = _rails(tmp_path)
        rails.note_order(12.5)
        data = json.loads((tmp_path / EXPOSURE_FILE).read_text(encoding="utf-8"))
        assert data["notional_today_usd"] == pytest.approx(12.5)
        assert data["open_positions"] == 1


class TestANewDay:
    def test_the_roll_resets_the_days_pnl(self, tmp_path):
        rails = _rails(tmp_path, max_daily_loss_usd=5.0)
        rails.note_settled(-4.0)
        tomorrow = time.time() + 86_400
        rails.check(1.0, now=tomorrow)
        assert rails.exposure.realised_pnl_usd == 0.0

    def test_yesterdays_losses_do_not_count_against_today(self, tmp_path):
        rails = _rails(tmp_path, max_daily_loss_usd=5.0)
        rails.note_settled(-4.0)
        tomorrow = time.time() + 86_400
        rails.check(1.0, now=tomorrow)
        rails.note_settled(-4.0)  # today's first loss, under the limit
        rails.check(1.0, now=tomorrow)

    def test_an_open_position_outlives_midnight(self, tmp_path):
        """The notional budget is daily; a held position is not."""
        rails = _rails(tmp_path, max_open_positions=1)
        rails.check(10.0)
        rails.note_order(10.0)
        tomorrow = time.time() + 86_400
        with pytest.raises(Exception, match="already open"):
            rails.check(10.0, now=tomorrow)

    def test_a_halt_outlives_the_roll(self, tmp_path):
        rails = _rails(tmp_path, max_daily_loss_usd=5.0)
        rails.note_settled(-5.0)
        with pytest.raises(TradingHalted):
            rails.check(1.0)
        assert (tmp_path / KILL_FILE).exists()
        with pytest.raises(TradingHalted):
            rails.check(1.0, now=time.time() + 86_400)


class TestNothingLeavesTheBooksUnwritten:
    """Found reviewing this work: an approval's gas left with an exception
    when the swap after it was refused, and an order could be sent whose
    booking never reached the disk."""

    @pytest.mark.asyncio
    async def test_a_swap_refused_after_its_approval_still_books_the_approvals_gas(self, tmp_path):
        """The pool now pays $60 for what the caller valued at $50: refused
        after the approval was mined, whose 0.0001 BNB ($0.06) is spent."""
        rails = _rails(tmp_path)
        trader = EvmTrader(
            rpc=FakeRpc(allowance=0, simulated=60 * 10**18, receipt=OK_RECEIPT),
            wallet=Wallet(address=TEST_ADDRESS, _private_key=TEST_KEY),
            armed=True,
            rails=rails,
        )
        plan = _plan(token_in=TOKEN_OUT, token_out=TOKEN_IN, quote_token=TOKEN_IN,
                     amount_in_raw=1000 * 10**18, min_out_raw=4975 * 10**16,
                     quoted_out_raw=50 * 10**18)
        runner = CycleRunner(trader=trader, cex=FakeFillCex("51"), rails=rails)
        outcome = await runner.run(
            plan, "POP-USDT", Direction.BUY_CEX_SELL_DEX,
            cex_price=0.051, prices_usd=PRICES, notional_usd=50.0,
        )
        assert len(trader.rpc.sent) == 1  # the approval only
        assert "after its approval" in outcome.reason
        assert outcome.dex.extra_gas_wei == 100_000 * 10**9
        assert rails.exposure.realised_pnl_usd == pytest.approx(-0.06)
        assert rails.exposure.open_positions == 0

    def test_the_rails_say_when_the_books_did_not_reach_the_disk(self, tmp_path):
        rails = _rails(tmp_path)
        assert rails.note_order(10.0) is True
        rails.exposure_path.unlink()
        rails.exposure_path.mkdir()  # a directory where the record should be
        assert rails.note_order(10.0) is False
        assert rails.is_halted()[0] is True

    @pytest.mark.asyncio
    async def test_no_transaction_is_sent_that_the_books_do_not_hold(self, tmp_path):
        class UnwritableBooks(_OpenBooks):
            def note_order(self, notional_usd, kind="swap"):
                super().note_order(notional_usd, kind)
                return False

        rails = UnwritableBooks()
        rpc = FakeRpc(simulated=1000 * 10**18, receipt=OK_RECEIPT)
        trader = EvmTrader(
            rpc=rpc, wallet=Wallet(address=TEST_ADDRESS, _private_key=TEST_KEY),
            armed=True, rails=rails,
        )
        result = await trader.execute(_plan())
        assert rpc.sent == []
        assert result.sent is False and "books" in result.reason

    @pytest.mark.asyncio
    async def test_no_order_is_sent_that_the_books_do_not_hold(self):
        from arbsim.live.credentials import KuCoinCredentials
        from arbsim.live.kucoin_trade import KuCoinTrader, OrderRejected

        from .test_live_rails_both_legs import Exchange

        class UnwritableBooks(_OpenBooks):
            def note_order(self, notional_usd, kind="swap"):
                return False

        exchange = Exchange()
        trader = KuCoinTrader(
            exchange, KuCoinCredentials(key="k", secret="s", passphrase="p"),
            armed=True, rails=UnwritableBooks(),
        )
        with pytest.raises(OrderRejected, match="books"):
            await trader.place_limit_ioc("POP-USDT", "sell", 1000, 0.05, client_id="h1")
        assert exchange.posts == []


def test_exposure_round_trips_through_a_dict():
    original = Exposure(
        notional_today_usd=1.5, open_positions=1, realised_pnl_usd=-0.25,
        orders_placed=3, day="2026-09-24",
    )
    assert Exposure.from_dict(original.as_dict()) == original
