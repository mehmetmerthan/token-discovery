"""The hedge closes what the swap delivered, measured, not what it was simulated to.

The review found the swap's received amount was never measured.  The hedge
was sized from ``eth_call``'s answer a moment before signing, so a pool that
moved before the block, or a token that keeps a share in transfer -- which
a V3 router's minimum never sees, because it checks the pool's output, not
what arrives -- left the hedge and the wallet out of step with nothing to
say so, and the P&L booked the simulation.

Now the trader reads the wallet's ``token_out`` balance at the swap's block
and the one before (falling back to the receipt's Transfer events), the
cycle hedges and books what arrived, and a delivery that cannot be measured,
arrives under the minimum, or does not arrive at all stops the bot.
"""

from __future__ import annotations

import time
from decimal import Decimal

import pytest

import arbsim.live.cycle as cycle_module
import arbsim.live.evm_trade as evm_trade
from arbsim.exchanges.evm_rpc import RpcUnavailable
from arbsim.live.cycle import CycleRunner, Direction
from arbsim.live.evm_trade import TRANSFER_TOPIC, EvmTrader, SwapPlan, SwapResult, transfers_to
from arbsim.live.kucoin_trade import Fill
from arbsim.live.wallet import Wallet

from .live_fakes import OpenRails, serve_loose_rules
from .test_evm_trade import FACTORY, TEST_ADDRESS, TEST_KEY, TOKEN_IN, TOKEN_OUT, FakeRpc

USDT, POP = TOKEN_IN, TOKEN_OUT
PRICES = {"BNB": 600.0, "USDT": 1.0}
POOL = "0x" + "77" * 20
BLOCK = 1_000


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    monkeypatch.setattr(evm_trade, "DELIVERY_READ_DELAY", 0.0)
    monkeypatch.setattr(cycle_module, "CEX_RETRY_DELAY", 0.0)
    monkeypatch.setattr(cycle_module, "CEX_LOOKUP_DELAY", 0.0)


def _word(value: int) -> str:
    return f"{value:064x}"


def _topic(address: str) -> str:
    return "0x" + address.lower().removeprefix("0x").rjust(64, "0")


def _transfer(token: str, source: str, destination: str, amount: int) -> dict:
    return {
        "address": token,
        "topics": [TRANSFER_TOPIC, _topic(source), _topic(destination)],
        "data": "0x" + _word(amount),
    }


def _receipt(logs=None, block=BLOCK) -> dict:
    receipt = {"status": "0x1", "gasUsed": hex(100_000), "effectiveGasPrice": hex(10**9)}
    if block is not None:
        receipt["blockNumber"] = hex(block)
    if logs is not None:
        receipt["logs"] = logs
    return receipt


def _plan(direction=Direction.BUY_DEX_SELL_CEX, **overrides) -> SwapPlan:
    if direction == Direction.BUY_DEX_SELL_CEX:
        spec = dict(token_in=USDT, token_out=POP, amount_in_raw=50 * 10**18,
                    min_out_raw=995 * 10**18, quoted_out_raw=1000 * 10**18)
    else:
        spec = dict(token_in=POP, token_out=USDT, amount_in_raw=1000 * 10**18,
                    min_out_raw=4975 * 10**16, quoted_out_raw=50 * 10**18)
    spec.update(
        chain="bsc", dex="pancakeswap", kind="v3", recipient=TEST_ADDRESS, fee_bps=1.0,
        pool_factory=FACTORY, quote_token=USDT, quote_usd=1.0, deadline=int(time.time()) - 1,
    )
    spec.update(overrides)
    return SwapPlan(**spec)


def _trader(rpc) -> EvmTrader:
    return EvmTrader(
        rpc=rpc, wallet=Wallet(address=TEST_ADDRESS, _private_key=TEST_KEY), armed=True,
        rails=OpenRails(), receipt_timeout=0.05, receipt_interval=0.01, deadline_margin=0.0,
    )


def _across_block(token: str, before: int, after: int) -> dict:
    return {(token.lower(), hex(BLOCK - 1)): before, (token.lower(), hex(BLOCK)): after}


class UnpinnedRpc(FakeRpc):
    """An endpoint that cannot serve reads pinned to a block."""

    async def call(self, chain, to, data, block_tag="latest"):
        if block_tag != "latest":
            raise RpcUnavailable("header not found")
        return await super().call(chain, to, data, block_tag)


async def _execute_and_measure(rpc):
    """The swap, then its delivery: ``execute`` leaves the measurement to the
    caller (the cycle does it inside the guard that records an interruption)."""
    trader = _trader(rpc)
    plan = _plan()
    result = await trader.execute(plan)
    assert result.delivered_out_raw is None and not result.delivery_source
    await trader.measure_delivery(plan, result)
    return result


class TestTheTraderMeasuresTheDelivery:
    @pytest.mark.asyncio
    async def test_it_is_the_balance_across_the_swaps_block(self):
        rpc = FakeRpc(simulated=1000 * 10**18, receipt=_receipt(),
                      balance_at=_across_block(POP, 5 * 10**18, 1002 * 10**18))
        result = await _execute_and_measure(rpc)
        assert result.delivered_out_raw == 997 * 10**18
        assert result.simulated_out_raw == 1000 * 10**18
        assert f"block {BLOCK}" in result.delivery_source

    @pytest.mark.asyncio
    async def test_a_token_that_keeps_a_share_shows_as_less(self):
        rpc = FakeRpc(simulated=1000 * 10**18, receipt=_receipt(),
                      balance_at=_across_block(POP, 0, 900 * 10**18))
        result = await _execute_and_measure(rpc)
        assert result.succeeded is True  # the chain ran it; the shortfall is the cycle's to judge
        assert result.delivered_out_raw == 900 * 10**18

    @pytest.mark.asyncio
    async def test_without_pinned_reads_the_receipts_transfer_events_are_used(self):
        logs = [
            _transfer(USDT, TEST_ADDRESS, POOL, 50 * 10**18),
            _transfer(POP, POOL, TEST_ADDRESS, 990 * 10**18),
            _transfer("0x" + "99" * 20, POOL, TEST_ADDRESS, 5 * 10**18),  # another token
        ]
        rpc = UnpinnedRpc(simulated=1000 * 10**18, receipt=_receipt(logs))
        result = await _execute_and_measure(rpc)
        assert result.delivered_out_raw == 990 * 10**18
        assert "Transfer events" in result.delivery_source

    @pytest.mark.asyncio
    async def test_a_delivery_that_cannot_be_measured_is_none_not_zero(self):
        rpc = UnpinnedRpc(simulated=1000 * 10**18, receipt=_receipt(logs=None, block=None))
        result = await _execute_and_measure(rpc)
        assert result.succeeded is True
        assert result.delivered_out_raw is None
        assert "not measured" in result.delivery_source

    def test_transfer_events_net_what_came_in_against_what_went_out(self):
        receipt = _receipt([
            _transfer(POP, POOL, TEST_ADDRESS, 100),
            _transfer(POP, TEST_ADDRESS, POOL, 30),
            {"address": POP, "topics": [TRANSFER_TOPIC], "data": "0x" + _word(7)},  # not a Transfer(a,b,v)
        ])
        assert transfers_to(receipt, POP, TEST_ADDRESS) == 70
        assert transfers_to(_receipt([]), POP, TEST_ADDRESS) == 0
        assert transfers_to(_receipt(), POP, TEST_ADDRESS) is None


class DeliveredSwap:
    def __init__(self, simulated, delivered, source="balance across block 1000"):
        self.simulated = simulated
        self.delivered = delivered
        self.source = source

    async def execute(self, plan, notional_usd=None):
        return SwapResult(
            tx_hash="0xabc", sent=True, mined=True, succeeded=True,
            simulated_out_raw=self.simulated, delivered_out_raw=self.delivered,
            delivery_source=self.source if self.delivered is not None else "not measured: no logs",
        )

    async def decimals(self, chain, token):
        return 18


class FillingCex:
    """Fills every hedge in full at its limit, with no fee."""

    symbol_rules = staticmethod(serve_loose_rules)

    def __init__(self):
        self.orders: list[dict] = []

    async def place_limit_ioc(self, symbol, side, size_base, limit_price, client_id=None, closing=False):
        self.orders.append({"side": side, "size": Decimal(size_base), "price": Decimal(limit_price)})

        class _Order:
            order_id = f"ord-{len(self.orders)}"
            dry = False

        return _Order()

    async def confirm_fill(self, order_id, symbol, checks=1, delay=0.0, matched_size=None):
        order = self.orders[-1]
        size = order["size"].quantize(Decimal("0.0001"), rounding="ROUND_FLOOR")
        return Fill(order_id=order_id, size=size, funds=size * order["price"], fee=Decimal(0),
                    fee_currency="USDT", active=False, raw={"id": order_id, "dealSize": str(size)})


async def _cycle(swap, direction=Direction.BUY_DEX_SELL_CEX, cex=None, trader_rails=None):
    rails = trader_rails or OpenRails()
    cex = cex or FillingCex()
    runner = CycleRunner(trader=swap, cex=cex, rails=rails, cex_margin_bps=0.0)
    outcome = await runner.run(_plan(direction), "POP-USDT", direction,
                               cex_price=0.05, prices_usd=PRICES)
    return outcome, cex, rails


class TestTheCycleHedgesWhatArrived:
    @pytest.mark.asyncio
    async def test_the_hedge_sells_what_arrived_not_what_was_simulated(self):
        """The pool moved between the simulation and the block: 996 arrived."""
        outcome, cex, rails = await _cycle(DeliveredSwap(1000 * 10**18, 996 * 10**18))
        assert cex.orders[0]["size"] == Decimal("996")
        assert outcome.complete is True and outcome.exposed is False
        assert outcome.residual_base == 0
        assert rails.settled and not rails.halted

    @pytest.mark.asyncio
    async def test_a_sale_is_booked_at_the_quote_that_arrived(self):
        """Sold 1,000 POP; 49.90 USDT arrived, not the 50.00 simulated."""
        swap = DeliveredSwap(50 * 10**18, 499 * 10**17)
        outcome, cex, rails = await _cycle(swap, direction=Direction.BUY_CEX_SELL_DEX)
        assert cex.orders[0] == {"side": "buy", "size": Decimal("1000"), "price": Decimal("0.05")}
        # +49.90 on chain, -50.00 buying the 1,000 back; this fake spends no gas.
        assert outcome.pnl_usd == pytest.approx(49.90 - 50.00)

    @pytest.mark.asyncio
    async def test_a_delivery_under_the_minimum_is_booked_and_then_stops_the_bot(self):
        """900 arrived against a 995 minimum: the token kept a share."""
        outcome, cex, rails = await _cycle(DeliveredSwap(1000 * 10**18, 900 * 10**18))
        assert cex.orders[0]["size"] == Decimal("900")
        assert rails.settled  # both legs happened, and are booked at what arrived
        assert rails.halted and "keeps a share" in rails.halted
        assert "keeps a share" in outcome.delivery_flag

    @pytest.mark.asyncio
    async def test_an_unmeasured_delivery_is_hedged_on_the_simulation_and_left_open(self):
        outcome, cex, rails = await _cycle(DeliveredSwap(1000 * 10**18, None))
        assert cex.orders[0]["size"] == Decimal("1000")
        assert outcome.exposed is True
        assert outcome.complete is False
        assert rails.settled == []  # the remainder is unknown, so the slot stays taken
        assert rails.halted and "not measured" in outcome.exposure_note

    @pytest.mark.asyncio
    async def test_nothing_arriving_is_not_hedged(self):
        """Selling on the exchange tokens that never arrived opens a position."""
        outcome, cex, rails = await _cycle(DeliveredSwap(1000 * 10**18, 0))
        assert cex.orders == []
        assert outcome.exposed is True
        assert rails.halted and "nothing measurable" in outcome.exposure_note


class TestEndToEnd:
    @pytest.mark.asyncio
    async def test_the_real_trader_and_cycle_hedge_the_measured_balance_change(self):
        rails = OpenRails()
        rpc = FakeRpc(simulated=1000 * 10**18, receipt=_receipt(),
                      balance_at=_across_block(POP, 3 * 10**18, 1001 * 10**18))
        trader = EvmTrader(
            rpc=rpc, wallet=Wallet(address=TEST_ADDRESS, _private_key=TEST_KEY), armed=True,
            rails=rails, receipt_timeout=0.05, receipt_interval=0.01, deadline_margin=0.0,
        )
        outcome, cex, _ = await _cycle(trader, trader_rails=rails)
        assert cex.orders[0]["size"] == Decimal("998")
        assert outcome.delivered_raw == 998 * 10**18
        assert outcome.complete is True
