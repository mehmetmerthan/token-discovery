"""One hedge, one order: a retry must never become a second real order.

The review wired a KuCoinTrader to a session that accepted each order and
then timed out reading the response.  The cycle retried with a fresh
clientOid every time: three orders transmitted, three distinct clientOids,
and in reality each of them may have filled -- up to two unintended
notional-sized positions from one hedge.

The fix has two halves, both tested here against the real trader and a
fake exchange: one clientOid per logical order, reused on every attempt;
and after any failure that leaves the order's fate unknown, the order is
looked up by that clientOid before anything is resent.  Only an exchange
that twice says it has no such order gets a resend.
"""

from __future__ import annotations

import asyncio
import json

import pytest

import arbsim.live.cycle as cycle_module
from arbsim.live.credentials import KuCoinCredentials
from arbsim.live.cycle import CycleRunner, Direction
from arbsim.live.evm_trade import SwapPlan, SwapResult
from arbsim.live.kucoin_trade import (
    ABSENT,
    FOUND,
    UNKNOWN,
    KuCoinTrader,
    OrderRejected,
    OrderUncertain,
)

CREDS = KuCoinCredentials(key="apikey", secret="apisecret", passphrase="passphrase")
USDT = "0x55d398326f99059ff775485246999027b3197955"
POP = "0x2222222222222222222222222222222222222222"
WALLET = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    monkeypatch.setattr(cycle_module, "CEX_RETRY_DELAY", 0.0)
    monkeypatch.setattr(cycle_module, "CEX_LOOKUP_DELAY", 0.0)


class Exchange:
    """A scripted KuCoin: what each POST does, and what lookups answer.

    ``post_script`` is consumed one entry per order POST:
      "accept"          -- accepted and answered normally;
      "accept-timeout"  -- accepted, then the response read times out;
      "reject-balance"  -- refused with KuCoin's insufficient-balance code;
      "rate-limited"    -- refused with 429000, nothing created;
      "lost"            -- never arrives, and the read times out.
    ``lookup`` is "truth" (answer from what was accepted), "error" (the
    lookup itself fails), or "absent-then-truth".
    """

    def __init__(self, post_script, lookup="truth"):
        self.post_script = list(post_script)
        self.lookup = lookup
        self.posts: list[dict] = []
        self.accepted: dict[str, str] = {}
        self.lookups = 0

    def request(self, method, url, data=None, headers=None):
        exchange = self

        class _Response:
            def __init__(self, status, body):
                self.status = status
                self.body = body

            async def json(self, content_type=None):
                return self.body

        class _Context:
            async def __aenter__(self_inner):
                return exchange._answer(method, url, data)

            async def __aexit__(self_inner, *exc):
                return False

        return _Context()

    def _answer(self, method, url, data):
        endpoint = url.split("api.kucoin.com", 1)[1]

        class _Response:
            def __init__(self, status, body):
                self.status = status
                self.body = body

            async def json(self, content_type=None):
                return self.body

        if method == "GET" and endpoint.startswith("/api/v2/symbols/"):
            symbol = endpoint.rsplit("/", 1)[1]
            rules = {
                "symbol": symbol, "baseCurrency": symbol.split("-")[0],
                "quoteCurrency": symbol.split("-")[1], "baseMinSize": "1",
                "quoteMinSize": "0.1", "baseIncrement": "1", "quoteIncrement": "0.000001",
                "priceIncrement": "0.000001", "minFunds": "0.1", "enableTrading": True,
            }
            return _Response(200, {"code": "200000", "data": rules})
        if method == "POST" and endpoint == "/api/v1/orders":
            body = json.loads(data)
            self.posts.append(body)
            step = self.post_script.pop(0) if self.post_script else "accept"
            oid = body["clientOid"]
            if step in ("accept", "accept-timeout"):
                self.accepted[oid] = f"order-{len(self.accepted) + 1}"
                if step == "accept-timeout":
                    raise asyncio.TimeoutError()
                return _Response(200, {"code": "200000", "data": {"orderId": self.accepted[oid]}})
            if step == "reject-balance":
                return _Response(200, {"code": "200004", "msg": "Balance insufficient!"})
            if step == "rate-limited":
                return _Response(429, {"code": "429000", "msg": "Too Many Requests"})
            if step == "lost":
                raise asyncio.TimeoutError()
            raise AssertionError(step)
        if method == "GET" and endpoint.startswith("/api/v1/order/client-order/"):
            self.lookups += 1
            oid = endpoint.rsplit("/", 1)[1]
            if self.lookup == "error":
                raise asyncio.TimeoutError()
            if self.lookup == "absent-then-truth" and self.lookups == 1:
                return _Response(200, {"code": "200000", "data": None})
            if oid in self.accepted:
                return _Response(200, {"code": "200000", "data": {
                    "id": self.accepted[oid], "clientOid": oid, "isActive": False,
                    "dealSize": "1000", "dealFunds": "51", "fee": "0.05", "feeCurrency": "USDT",
                }})
            return _Response(404, {"code": "400100", "msg": "order not exist."})
        if method == "GET" and endpoint.startswith("/api/v1/orders/"):
            order_id = endpoint.rsplit("/", 1)[1]
            return _Response(200, {"code": "200000", "data": {
                "id": order_id, "isActive": False, "dealSize": "1000",
                "dealFunds": "51", "fee": "0.05", "feeCurrency": "USDT",
            }})
        raise AssertionError(f"unexpected {method} {endpoint}")


class FakeRails:
    def __init__(self):
        self.halted = ""
        self.events = []
        self.settled = []

    def is_halted(self):
        return (bool(self.halted), self.halted)

    def record(self, event, payload):
        self.events.append(event)

    def halt(self, reason):
        self.halted = reason

    def note_settled(self, pnl):
        self.settled.append(pnl)

    def note_pnl(self, pnl):
        self.settled.append(pnl)


class SettledTrader:
    async def execute(self, plan, notional_usd=None):
        return SwapResult(
            tx_hash="0xabc", sent=True, mined=True, succeeded=True,
            simulated_out_raw=1000 * 10**18,
        )

    async def decimals(self, chain, token):
        return 18


def _plan() -> SwapPlan:
    return SwapPlan(
        chain="bsc", dex="pancakeswap", kind="v3", token_in=USDT, token_out=POP,
        amount_in_raw=50 * 10**18, min_out_raw=995 * 10**18,
        quoted_out_raw=1000 * 10**18, recipient=WALLET, fee_bps=1.0,
        pool_factory="0x0bfbcf9fa4f9c56b0f40a671ad40e0805a091865",
        quote_token=USDT, quote_usd=1.0,
    )


async def _cycle(exchange: Exchange):
    rails = FakeRails()
    runner = CycleRunner(
        trader=SettledTrader(),
        cex=KuCoinTrader(exchange, CREDS, armed=True),
        rails=rails,
    )
    outcome = await runner.run(
        _plan(), "POP-USDT", Direction.BUY_DEX_SELL_CEX,
        cex_price=0.051, prices_usd={"BNB": 600.0, "USDT": 1.0},
    )
    return outcome, rails


class TestOneOrderPerHedge:
    @pytest.mark.asyncio
    async def test_an_accepted_order_whose_answer_was_lost_is_found_not_resent(self):
        """The review's repro G: accepted, then the read timed out."""
        exchange = Exchange(["accept-timeout", "accept-timeout", "accept-timeout"])
        outcome, rails = await _cycle(exchange)
        assert len(exchange.posts) == 1
        assert outcome.complete is True
        assert outcome.cex_order_id == "order-1"
        assert outcome.exposed is False

    @pytest.mark.asyncio
    async def test_a_resend_reuses_the_same_client_oid(self):
        """The first POST never arrived: resend, but as the same order."""
        exchange = Exchange(["lost", "accept"])
        outcome, _ = await _cycle(exchange)
        assert outcome.complete is True
        assert len(exchange.posts) == 2
        assert len({post["clientOid"] for post in exchange.posts}) == 1

    @pytest.mark.asyncio
    async def test_one_absent_answer_is_not_enough_to_resend(self):
        """An order can take a moment to become visible to the lookup."""
        exchange = Exchange(["accept-timeout"], lookup="absent-then-truth")
        outcome, _ = await _cycle(exchange)
        assert len(exchange.posts) == 1
        assert outcome.cex_order_id == "order-1"

    @pytest.mark.asyncio
    async def test_an_unanswerable_lookup_halts_instead_of_resending(self):
        """Not knowing whether the order exists is the state to stop in."""
        exchange = Exchange(["accept-timeout"], lookup="error")
        outcome, rails = await _cycle(exchange)
        assert len(exchange.posts) == 1
        assert outcome.exposed is True
        assert outcome.complete is False
        assert rails.halted
        assert "unknown" in outcome.exposure_note

    @pytest.mark.asyncio
    async def test_a_definitive_refusal_is_not_retried(self):
        """Resending an order the exchange refused gets the same refusal."""
        exchange = Exchange(["reject-balance", "accept"])
        outcome, rails = await _cycle(exchange)
        assert len(exchange.posts) == 1
        assert outcome.exposed is True
        assert rails.halted
        assert "Balance insufficient" in outcome.reason

    @pytest.mark.asyncio
    async def test_a_rate_limit_is_retried_as_the_same_order(self):
        """429 means nothing was created: safe to resend, same clientOid."""
        exchange = Exchange(["rate-limited", "accept"])
        outcome, _ = await _cycle(exchange)
        assert outcome.complete is True
        assert len(exchange.posts) == 2
        assert len({post["clientOid"] for post in exchange.posts}) == 1

    @pytest.mark.asyncio
    async def test_retries_stay_bounded_when_orders_keep_vanishing(self):
        exchange = Exchange(["lost"] * 10)
        outcome, rails = await _cycle(exchange)
        assert len(exchange.posts) == 1 + cycle_module.CEX_RETRIES
        assert outcome.exposed is True
        assert rails.halted


class TestTheTraderSaysWhatItKnows:
    @pytest.mark.asyncio
    async def test_a_timeout_after_sending_is_uncertain_not_rejected(self):
        trader = KuCoinTrader(Exchange(["accept-timeout"]), CREDS, armed=True)
        with pytest.raises(OrderUncertain):
            await trader.place_limit_ioc(
                "POP-USDT", "sell", size_base=1000, limit_price="0.05", client_id="abc123"
            )

    @pytest.mark.asyncio
    async def test_an_exchange_error_code_is_a_rejection_with_its_code(self):
        trader = KuCoinTrader(Exchange(["reject-balance"]), CREDS, armed=True)
        with pytest.raises(OrderRejected) as caught:
            await trader.place_limit_ioc(
                "POP-USDT", "sell", size_base=1000, limit_price="0.05", client_id="abc123"
            )
        assert caught.value.code == "200004"
        assert caught.value.rate_limited is False

    @pytest.mark.asyncio
    async def test_the_caller_names_the_client_oid(self):
        exchange = Exchange(["accept"])
        trader = KuCoinTrader(exchange, CREDS, armed=True)
        await trader.place_limit_ioc(
            "POP-USDT", "sell", size_base=1000, limit_price="0.05", client_id="cycle42"
        )
        assert exchange.posts[0]["clientOid"] == "cycle42"

    @pytest.mark.asyncio
    async def test_a_client_oid_that_could_escape_the_lookup_path_is_refused(self):
        trader = KuCoinTrader(Exchange([]), CREDS, armed=True)
        with pytest.raises(OrderRejected, match="clientOid"):
            await trader.place_limit_ioc(
                "POP-USDT", "sell", size_base=1000, limit_price="0.05", client_id="../orders"
            )

    @pytest.mark.asyncio
    async def test_lookup_states(self):
        exchange = Exchange(["accept"])
        trader = KuCoinTrader(exchange, CREDS, armed=True)
        await trader.place_limit_ioc(
            "POP-USDT", "sell", size_base=1000, limit_price="0.05", client_id="known1"
        )
        assert (await trader.find_order("known1")).state == FOUND
        assert (await trader.find_order("never1")).state == ABSENT
        exchange.lookup = "error"
        assert (await trader.find_order("known1")).state == UNKNOWN
