"""The hedge is a bounded order, and it counts as filled only when filled.

The review found the CEX leg was a market order with no price limit, on
books this project has measured to be thin -- POP's median real1 trade was
$43, set by the book, and its ask side was one bot's $2-9 order walking
down.  A $50-300 market order can sweep several levels past the decision
price, and the plan's price protection covered only the DEX leg.  And an
order counted as filled the moment KuCoin acknowledged it.

Now the hedge is a limit order, ``timeInForce: IOC``, at the decided price
plus a bounded margin; what filled is read back from the order itself
(dealSize, dealFunds, fee); and whatever did not fill, beyond dust, is an
open position that stops the bot.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

import arbsim.live.cycle as cycle_module
from arbsim.live.credentials import KuCoinCredentials
from arbsim.live.cycle import CycleRunner, Direction
from arbsim.live.evm_trade import SwapPlan, SwapResult, UnsafePlan
from arbsim.live.kucoin_trade import KuCoinTrader

from .live_fakes import OpenRails

CREDS = KuCoinCredentials(key="apikey", secret="apisecret", passphrase="passphrase")
USDT = "0x55d398326f99059ff775485246999027b3197955"
POP = "0x2222222222222222222222222222222222222222"
WALLET = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
PRICES = {"BNB": 600.0, "USDT": 1.0}

POP_RULES = {
    "symbol": "POP-USDT", "baseCurrency": "POP", "quoteCurrency": "USDT",
    "baseMinSize": "100", "quoteMinSize": "0.1", "baseMaxSize": "10000000000",
    "baseIncrement": "1", "quoteIncrement": "0.000001", "priceIncrement": "0.000001",
    "minFunds": "0.1", "enableTrading": True,
}


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    monkeypatch.setattr(cycle_module, "CEX_RETRY_DELAY", 0.0)
    monkeypatch.setattr(cycle_module, "CEX_LOOKUP_DELAY", 0.0)
    monkeypatch.setattr(cycle_module, "FILL_CHECK_DELAY", 0.0, raising=False)


class Book:
    """KuCoin, as far as one IOC order is concerned.

    ``fills`` is how much of each order fills (base units, as text), and
    ``active_reads`` how many status reads still show the order active.
    """

    def __init__(self, fill="all", active_reads=0, status_fails=False, fee="0.051"):
        self.fill = fill
        self.active_reads = active_reads
        self.status_fails = status_fails
        self.fee = fee
        self.posts: list[dict] = []
        self.status_reads = 0

    def request(self, method, url, data=None, headers=None):
        book = self
        endpoint = url.split("api.kucoin.com", 1)[1]

        class _Response:
            def __init__(self, body, status=200):
                self.body = body
                self.status = status

            async def json(self, content_type=None):
                return self.body

        class _Context:
            async def __aenter__(self_inner):
                return book._answer(method, endpoint, data, _Response)

            async def __aexit__(self_inner, *exc):
                return False

        return _Context()

    def _dealt(self) -> tuple[Decimal, Decimal]:
        order = self.posts[-1]
        size = Decimal(order["size"])
        return size, (size if self.fill == "all" else Decimal(self.fill))

    def _answer(self, method, endpoint, data, response):
        if method == "GET" and endpoint.startswith("/api/v2/symbols/"):
            return response({"code": "200000", "data": POP_RULES})
        if method == "POST" and endpoint == "/api/v1/hf/orders/sync":
            self.posts.append(json.loads(data))
            size, dealt = self._dealt()
            # KuCoin's documented answer: after matching, an IOC is done.
            return response({"code": "200000", "data": {
                "orderId": "ord-1", "clientOid": self.posts[-1]["clientOid"],
                "orderTime": 1759132800000, "originSize": str(size), "dealSize": str(dealt),
                "remainSize": "0", "canceledSize": str(size - dealt), "status": "done",
                "matchTime": 1759132800002,
            }})
        if method == "GET" and endpoint == "/api/v1/hf/orders/ord-1?symbol=POP-USDT":
            self.status_reads += 1
            if self.status_fails:
                return response({"code": "500000", "msg": "busy"}, status=503)
            order = self.posts[-1]
            size, dealt = self._dealt()
            active = self.status_reads <= self.active_reads
            return response({"code": "200000", "data": {
                "id": "ord-1", "clientOid": order["clientOid"], "symbol": order["symbol"],
                "opType": "DEAL", "type": order["type"], "side": order["side"],
                "price": order["price"], "size": order["size"], "funds": "0",
                "timeInForce": order["timeInForce"], "active": active, "inOrderBook": False,
                "cancelExist": dealt < size, "cancelledSize": str(size - dealt),
                "cancelledFunds": str((size - dealt) * Decimal(order["price"])),
                "remainSize": "0", "remainFunds": "0",
                "cancelReason": 1 if dealt < size else 0,
                "dealSize": str(dealt), "dealFunds": str(dealt * Decimal(order["price"])),
                "fee": self.fee, "feeCurrency": "USDT", "tax": "0",
                "createdAt": 1759132800000, "lastUpdatedAt": 1759132800002,
            }})
        raise AssertionError(f"unexpected {method} {endpoint}")


class SettledSwap:
    def __init__(self, out_raw=1000 * 10**18):
        self.out_raw = out_raw

    async def execute(self, plan, notional_usd=None):
        return SwapResult(tx_hash="0xabc", sent=True, mined=True, succeeded=True,
                          simulated_out_raw=self.out_raw, delivered_out_raw=self.out_raw)

    async def decimals(self, chain, token):
        return 18


def _plan(direction=Direction.BUY_DEX_SELL_CEX) -> SwapPlan:
    if direction == Direction.BUY_DEX_SELL_CEX:
        token_in, token_out, amount, quoted = USDT, POP, 50 * 10**18, 1000 * 10**18
    else:
        token_in, token_out, amount, quoted = POP, USDT, 1000 * 10**18, 50 * 10**18
    return SwapPlan(
        chain="bsc", dex="pancakeswap", kind="v3", token_in=token_in, token_out=token_out,
        amount_in_raw=amount, min_out_raw=quoted * 995 // 1000, quoted_out_raw=quoted,
        recipient=WALLET, fee_bps=1.0,
        pool_factory="0x0bfbcf9fa4f9c56b0f40a671ad40e0805a091865",
        quote_token=USDT, quote_usd=1.0,
    )


async def _cycle(book, direction=Direction.BUY_DEX_SELL_CEX, price=0.0512, **runner_kw):
    rails = OpenRails()
    runner = CycleRunner(
        trader=SettledSwap(), cex=KuCoinTrader(book, CREDS, armed=True, rails=rails), rails=rails,
        **runner_kw,
    )
    outcome = await runner.run(
        _plan(direction), "POP-USDT", direction, cex_price=price, prices_usd=PRICES,
    )
    return outcome, rails


class TestTheHedgeIsBounded:
    @pytest.mark.asyncio
    async def test_a_sell_is_an_ioc_limit_at_the_bid_less_the_margin(self):
        book = Book()
        await _cycle(book, price=0.0512, cex_margin_bps=25.0)
        order = book.posts[0]
        assert order["type"] == "limit"
        assert order["timeInForce"] == "IOC"
        assert "funds" not in order
        # 0.0512 x (1 - 0.0025) = 0.051072, already on the 0.000001 grid.
        assert Decimal(order["price"]) == Decimal("0.051072")
        assert order["side"] == "sell"
        assert order["size"] == "1000"

    @pytest.mark.asyncio
    async def test_a_buy_is_an_ioc_limit_at_the_ask_plus_the_margin(self):
        book = Book()
        await _cycle(book, direction=Direction.BUY_CEX_SELL_DEX, price=0.0512,
                     cex_margin_bps=25.0)
        order = book.posts[0]
        assert order["side"] == "buy"
        assert order["type"] == "limit" and order["timeInForce"] == "IOC"
        # 0.0512 x 1.0025 = 0.051328, the most this hedge will pay.
        assert Decimal(order["price"]) == Decimal("0.051328")
        assert order["size"] == "1000"  # buys back the tokens sold on chain

    @pytest.mark.asyncio
    async def test_the_limit_rounds_toward_the_stricter_side(self):
        book = Book()
        await _cycle(book, price=0.05123457, cex_margin_bps=10.0)
        # 0.05123457 x 0.999 = 0.0511833354..., a sell rounds up to 0.051184.
        assert Decimal(book.posts[0]["price"]) == Decimal("0.051184")

    def test_the_margin_is_bounded(self):
        with pytest.raises(UnsafePlan, match="margin"):
            CycleRunner(trader=SettledSwap(), cex=None, cex_margin_bps=500.0)
        with pytest.raises(UnsafePlan, match="margin"):
            CycleRunner(trader=SettledSwap(), cex=None, cex_margin_bps=-1.0)

    def test_there_is_no_market_order_left_to_call(self):
        """The unbounded path is gone rather than merely unused."""
        assert not hasattr(KuCoinTrader, "place_market_order")


class TestFillsAreReadBackNotAssumed:
    @pytest.mark.asyncio
    async def test_a_full_fill_is_confirmed_from_the_order(self):
        book = Book(active_reads=2)  # still settling on the first two reads
        outcome, rails = await _cycle(book)
        assert book.status_reads == 3
        assert outcome.complete is True
        assert outcome.exposed is False
        assert outcome.fill["dealSize"] == "1000"
        assert rails.settled and rails.settled[0] == pytest.approx(outcome.pnl_usd)

    @pytest.mark.asyncio
    async def test_the_pnl_uses_what_filled_not_what_was_asked(self):
        book = Book(fee="0.051072")
        outcome, _ = await _cycle(book, price=0.0512, cex_margin_bps=25.0)
        # Sold 1000 at the limit 0.051072 = 51.072, fee 0.051072, spent
        # 50 on chain, no gas in this fake.
        assert outcome.pnl_usd == pytest.approx(51.072 - 0.051072 - 50.0)

    @pytest.mark.asyncio
    async def test_a_partial_fill_is_an_open_position(self):
        book = Book(fill="600")
        outcome, rails = await _cycle(book)
        assert outcome.complete is False
        assert outcome.exposed is True
        assert rails.halted
        assert rails.settled == []  # the position stays open
        assert outcome.residual_base == Decimal("400")
        assert "400" in outcome.exposure_note

    @pytest.mark.asyncio
    async def test_nothing_filled_is_the_whole_position_open(self):
        book = Book(fill="0")
        outcome, rails = await _cycle(book)
        assert outcome.exposed is True
        assert outcome.residual_base == Decimal("1000")
        assert rails.halted

    @pytest.mark.asyncio
    async def test_a_residual_under_dust_settles(self):
        """Rounding 1000.6 POP down to the increment leaves 0.6 POP, about
        three cents: recorded, not a halt."""

        class OddSwap(SettledSwap):
            def __init__(self):
                super().__init__(out_raw=1000_600_000_000_000_000_000)

        rails = OpenRails()
        runner = CycleRunner(
            trader=OddSwap(), cex=KuCoinTrader(Book(), CREDS, armed=True, rails=rails), rails=rails,
        )
        outcome = await runner.run(
            _plan(), "POP-USDT", Direction.BUY_DEX_SELL_CEX, cex_price=0.0512,
            prices_usd=PRICES,
        )
        assert outcome.complete is True
        assert outcome.exposed is False
        assert outcome.residual_base == Decimal("0.6")
        assert rails.settled

    @pytest.mark.asyncio
    async def test_a_fill_that_cannot_be_read_is_unknown_and_halts(self):
        book = Book(status_fails=True)
        outcome, rails = await _cycle(book)
        assert outcome.exposed is True
        assert rails.halted
        assert "ord-1" in outcome.exposure_note
        assert rails.settled == []

    @pytest.mark.asyncio
    async def test_the_cancelled_remainder_is_read_in_either_spelling(self):
        """The order record says cancelledSize, the placement's answer
        canceledSize; both are read."""
        book = Book(fill="600")
        trader = KuCoinTrader(book, CREDS, armed=True, rails=OpenRails())
        placed = await trader.place_limit_ioc("POP-USDT", "sell", 1000, "0.05", client_id="p1")
        assert placed.status == "done" and placed.deal_size == Decimal("600")
        assert placed.cancelled_size == Decimal("400")
        fill = await trader.confirm_fill("ord-1", "POP-USDT", delay=0.0, matched_size=placed.deal_size)
        assert fill.size == Decimal("600") and fill.cancelled == Decimal("400")
        assert fill.active is False

    @pytest.mark.asyncio
    async def test_the_fill_is_read_on_its_market(self):
        """KuCoin's order read needs the symbol; a malformed one is never sent."""
        from arbsim.live.kucoin_trade import OrderUncertain

        book = Book()
        trader = KuCoinTrader(book, CREDS, armed=True, rails=OpenRails())
        await trader.place_limit_ioc("POP-USDT", "sell", 1000, "0.05", client_id="p2")
        with pytest.raises(OrderUncertain, match="market"):
            await trader.confirm_fill("ord-1", "POP-USDT&x=1", delay=0.0)
        assert book.status_reads == 0
        assert (await trader.confirm_fill("ord-1", "pop-usdt", delay=0.0)).size == Decimal("1000")


class TestTheOrderRecordIsReadAsKuCoinWritesIt:
    """The HF record says ``active`` and ``cancelledSize``; the abandoned
    endpoints said ``isActive``, and the synchronous placement says
    ``canceledSize``.  Both spellings are read, and a state that cannot be
    read is not a finished order."""

    RECORD = {"id": "o1", "dealSize": "600", "dealFunds": "30", "fee": "0.09", "feeCurrency": "USDT"}

    @pytest.mark.parametrize("flags, active", [
        ({"active": False}, False),
        ({"active": True}, True),
        ({"isActive": False}, False),
        ({"active": False, "isActive": False}, False),
        ({"active": "false"}, False),
        ({"active": "TRUE"}, True),
        ({"active": False, "isActive": None}, False),
    ])
    def test_either_flag_is_read(self, flags, active):
        from arbsim.live.kucoin_trade import Fill

        assert Fill.from_status({**self.RECORD, **flags}).active is active

    @pytest.mark.parametrize("flags", [
        {}, {"active": None}, {"active": "maybe"}, {"active": 0}, {"active": False, "isActive": True},
    ])
    def test_an_unreadable_or_contradictory_state_is_not_a_finished_order(self, flags):
        from arbsim.live.kucoin_trade import Fill

        with pytest.raises(ValueError, match="active"):
            Fill.from_status({**self.RECORD, **flags})

    @pytest.mark.parametrize("field", ["cancelledSize", "canceledSize"])
    def test_the_cancelled_size_is_read_in_either_spelling(self, field):
        from arbsim.live.kucoin_trade import Fill, cancelled_size

        record = {**self.RECORD, "active": False, field: "400"}
        assert Fill.from_status(record).cancelled == Decimal("400")
        assert cancelled_size(record) == Decimal("400")
        assert cancelled_size(self.RECORD) is None


class TestTheTraderBuildsTheOrder:
    @pytest.mark.asyncio
    async def test_the_request_is_a_limit_ioc_with_rounded_fields(self):
        trader = KuCoinTrader(Book(), CREDS, armed=False)
        result = await trader.place_limit_ioc(
            "POP-USDT", "sell", size_base=1234.567, limit_price=Decimal("0.05123456789"),
            client_id="abc",
        )
        body = json.loads(result.request.body)
        assert body == {
            "clientOid": "abc", "symbol": "POP-USDT", "side": "sell", "type": "limit",
            "price": "0.051235", "size": "1234", "timeInForce": "IOC",
        }
        assert result.dry is True
        assert result.size == Decimal("1234")
        assert result.price == Decimal("0.051235")

    @pytest.mark.asyncio
    async def test_an_order_worth_less_than_the_minimum_is_refused(self):
        from arbsim.live.kucoin_trade import OrderRejected

        trader = KuCoinTrader(Book(), CREDS, armed=False)
        with pytest.raises(OrderRejected, match="minimum"):
            await trader.place_limit_ioc(
                "POP-USDT", "sell", size_base=100, limit_price=Decimal("0.0001"),
            )
