"""One hedge, one order: a lost answer must never become a second real order.

The first review wired a KuCoinTrader to a session that accepted each order
and then timed out reading the response.  The cycle retried with a fresh
clientOid every time: three orders, and in reality each may have filled.

The first fix reused one clientOid and looked the order up before a resend,
resending when the lookup twice said "order not exist".  The second review
read KuCoin's documentation for that lookup
(``GET /api/v1/order/client-order/{clientOid}``): it answers "order not
exist" for an order that "does not exist or has been settled", and an
immediate-or-cancel order settles at once.  So an accepted, filled hedge
whose answer was lost was still sent three times.  The tests passed only
because their fake exchange served settled orders from that lookup.

The fake here answers as KuCoin documents: the clientOid lookup sees active
orders only, and a settled order appears in the market's done-order list,
optionally a few reads late.  The rule under test: after a send whose
answer is lost the hedge is looked up in both, and never sent again --
not found is unknown, and unknown halts.  Only a rate-limit refusal, which
creates nothing, is resent.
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
    FOUND,
    UNKNOWN,
    KuCoinTrader,
    OrderRejected,
    OrderUncertain,
)
from arbsim.live.status import unwind_plan

from .live_fakes import OpenRails

CREDS = KuCoinCredentials(key="apikey", secret="apisecret", passphrase="passphrase")
USDT = "0x55d398326f99059ff775485246999027b3197955"
POP = "0x2222222222222222222222222222222222222222"
WALLET = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    monkeypatch.setattr(cycle_module, "CEX_RETRY_DELAY", 0.0)
    monkeypatch.setattr(cycle_module, "CEX_LOOKUP_DELAY", 0.0)
    monkeypatch.setattr(cycle_module, "FILL_CHECK_DELAY", 0.0)


class _Response:
    def __init__(self, status, body):
        self.status = status
        self.body = body

    async def json(self, content_type=None):
        return self.body


NOT_EXIST = {"code": "400100", "msg": "order not exist."}


class Exchange:
    """A scripted KuCoin whose lookups behave as its documentation says.

    ``post_script`` is consumed one entry per order POST:
      "accept"          -- accepted, filled at once (IOC), answered normally;
      "accept-timeout"  -- accepted and filled, then the response is lost;
      "resting-timeout" -- accepted and still active, then the response is lost;
      "reject-balance"  -- refused with KuCoin's insufficient-balance code;
      "rate-limited"    -- refused with 429000, nothing created;
      "lost"            -- never arrives, and the read times out.
    The clientOid lookup finds only active orders and answers every other
    one, settled or never placed, with 400100 "order not exist.".  The done
    list holds settled orders, each visible only after ``done_lag`` reads
    of it; ``done`` is "list" or "error".
    """

    def __init__(self, post_script, *, done="list", done_lag=0, active_lookup="docs"):
        self.post_script = list(post_script)
        self.done = done
        self.done_lag = done_lag
        self.active_lookup = active_lookup
        self.posts: list[dict] = []
        self.orders: dict[str, dict] = {}
        self.active_lookups = 0
        self.done_reads = 0

    def request(self, method, url, data=None, headers=None):
        exchange = self

        class _Context:
            async def __aenter__(self_inner):
                return exchange._answer(method, url, data)

            async def __aexit__(self_inner, *exc):
                return False

        return _Context()

    def _order(self, oid: str, active: bool) -> dict:
        order = {
            "id": f"order-{len(self.orders) + 1}", "clientOid": oid, "symbol": "POP-USDT",
            "isActive": active, "dealSize": "0" if active else "1000",
            "dealFunds": "0" if active else "51", "fee": "0" if active else "0.05",
            "feeCurrency": "USDT",
        }
        self.orders[oid] = order
        return order

    def _answer(self, method, url, data):
        endpoint = url.split("api.kucoin.com", 1)[1]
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
            if step in ("accept", "accept-timeout", "resting-timeout"):
                order = self._order(oid, active=step == "resting-timeout")
                if step != "accept":
                    raise asyncio.TimeoutError()
                return _Response(200, {"code": "200000", "data": {"orderId": order["id"]}})
            if step == "reject-balance":
                return _Response(200, {"code": "200004", "msg": "Balance insufficient!"})
            if step == "rate-limited":
                return _Response(429, {"code": "429000", "msg": "Too Many Requests"})
            if step == "lost":
                raise asyncio.TimeoutError()
            raise AssertionError(step)
        if method == "GET" and endpoint.startswith("/api/v1/order/client-order/"):
            self.active_lookups += 1
            if self.active_lookup == "error":
                raise asyncio.TimeoutError()
            oid = endpoint.rsplit("/", 1)[1]
            order = self.orders.get(oid)
            if order is not None and order["isActive"]:
                return _Response(200, {"code": "200000", "data": order})
            # "The system will send a prompt that the order does not exist
            # if the order does not exist or has been settled."
            return _Response(200, NOT_EXIST)
        if method == "GET" and endpoint.startswith("/api/v1/orders?status=done"):
            self.done_reads += 1
            if self.done == "error":
                raise asyncio.TimeoutError()
            visible = self.done_reads > self.done_lag
            items = [o for o in reversed(self.orders.values()) if not o["isActive"]] if visible else []
            return _Response(200, {"code": "200000", "data": {
                "currentPage": 1, "pageSize": 50, "totalNum": len(items), "totalPage": 1,
                "items": items,
            }})
        if method == "GET" and endpoint.startswith("/api/v1/orders/"):
            order_id = endpoint.rsplit("/", 1)[1]
            for order in self.orders.values():
                if order["id"] == order_id:
                    return _Response(200, {"code": "200000", "data": order})
            return _Response(200, NOT_EXIST)
        raise AssertionError(f"unexpected {method} {endpoint}")


class SettledTrader:
    async def execute(self, plan, notional_usd=None):
        return SwapResult(
            tx_hash="0xabc", sent=True, mined=True, succeeded=True,
            simulated_out_raw=1000 * 10**18, delivered_out_raw=1000 * 10**18,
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
    rails = OpenRails()
    runner = CycleRunner(
        trader=SettledTrader(),
        cex=KuCoinTrader(exchange, CREDS, armed=True, rails=rails),
        rails=rails,
    )
    outcome = await runner.run(
        _plan(), "POP-USDT", Direction.BUY_DEX_SELL_CEX,
        cex_price=0.051, prices_usd={"BNB": 600.0, "USDT": 1.0},
    )
    return outcome, rails


class TestALostAnswerIsNeverSentAgain:
    @pytest.mark.asyncio
    async def test_the_reviews_repro_a_settled_hedge_whose_answer_was_lost_is_sent_once(self):
        """Accepted, filled, answer lost; the clientOid lookup says "not exist"
        every time, as documented, and the done list cannot be read.  The old
        code sent this hedge three times and then called it unplaced."""
        exchange = Exchange(["accept-timeout"] * 3, done="error")
        outcome, rails = await _cycle(exchange)
        assert len(exchange.posts) == 1
        assert exchange.active_lookups == cycle_module.CEX_LOOKUPS
        assert outcome.hedge_unknown is True
        assert outcome.exposed is True
        assert outcome.complete is False
        assert rails.halted
        assert outcome.cex_client_oid in outcome.exposure_note
        assert "may have filled" in outcome.exposure_note

    @pytest.mark.asyncio
    async def test_the_unwind_plan_for_it_looks_the_hedge_up_and_sells_nothing(self):
        """The old planner read the unknown hedge as unplaced and printed a
        fourth sell of the full size."""
        exchange = Exchange(["accept-timeout"], done="error")
        outcome, _ = await _cycle(exchange)
        steps = unwind_plan(outcome.as_dict())
        assert len(steps) == 1
        assert steps[0].order["endpoint"].startswith("/api/v1/orders?status=done&symbol=POP-USDT")
        assert outcome.cex_client_oid in steps[0].order["match"]
        assert "sell" not in steps[0].order.get("side", "")

    @pytest.mark.asyncio
    async def test_a_settled_hedge_is_found_in_the_done_list_and_booked(self):
        exchange = Exchange(["accept-timeout", "accept-timeout"])
        outcome, rails = await _cycle(exchange)
        assert len(exchange.posts) == 1
        assert outcome.cex_order_id == "order-1"
        assert outcome.complete is True
        assert outcome.exposed is False
        assert not rails.halted

    @pytest.mark.asyncio
    async def test_a_done_list_that_lags_is_read_again_not_answered_by_a_resend(self):
        exchange = Exchange(["accept-timeout", "accept"], done_lag=1)
        outcome, _ = await _cycle(exchange)
        assert len(exchange.posts) == 1
        assert exchange.done_reads == 2
        assert outcome.cex_order_id == "order-1"
        assert outcome.complete is True

    @pytest.mark.asyncio
    async def test_a_done_list_that_never_shows_it_leaves_the_hedge_unknown(self):
        exchange = Exchange(["accept-timeout", "accept"], done_lag=99)
        outcome, rails = await _cycle(exchange)
        assert len(exchange.posts) == 1
        assert outcome.hedge_unknown is True
        assert rails.halted

    @pytest.mark.asyncio
    async def test_an_order_still_active_is_found_by_its_client_oid(self):
        exchange = Exchange(["resting-timeout"])
        outcome, _ = await _cycle(exchange)
        assert len(exchange.posts) == 1
        assert outcome.cex_order_id == "order-1"
        assert exchange.done_reads == 0

    @pytest.mark.asyncio
    async def test_a_post_that_never_arrived_is_not_sent_again_either(self):
        """Indistinguishable from a settled order the lists have not shown
        yet: resending it is the bet this module refuses to make."""
        exchange = Exchange(["lost", "accept"])
        outcome, rails = await _cycle(exchange)
        assert len(exchange.posts) == 1
        assert outcome.hedge_unknown is True
        assert rails.halted

    @pytest.mark.asyncio
    async def test_an_unanswerable_lookup_halts_instead_of_resending(self):
        exchange = Exchange(["accept-timeout"], done="error", active_lookup="error")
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
        assert outcome.hedge_unknown is False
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
    async def test_rate_limit_retries_stay_bounded(self):
        exchange = Exchange(["rate-limited"] * 10)
        outcome, rails = await _cycle(exchange)
        assert len(exchange.posts) == 1 + cycle_module.CEX_RETRIES
        assert outcome.exposed is True
        assert rails.halted


class TestTheTraderSaysWhatItKnows:
    @pytest.mark.asyncio
    async def test_a_timeout_after_sending_is_uncertain_not_rejected(self):
        trader = KuCoinTrader(Exchange(["accept-timeout"]), CREDS, armed=True, rails=OpenRails())
        with pytest.raises(OrderUncertain):
            await trader.place_limit_ioc(
                "POP-USDT", "sell", size_base=1000, limit_price="0.05", client_id="abc123"
            )

    @pytest.mark.asyncio
    async def test_an_exchange_error_code_is_a_rejection_with_its_code(self):
        trader = KuCoinTrader(Exchange(["reject-balance"]), CREDS, armed=True, rails=OpenRails())
        with pytest.raises(OrderRejected) as caught:
            await trader.place_limit_ioc(
                "POP-USDT", "sell", size_base=1000, limit_price="0.05", client_id="abc123"
            )
        assert caught.value.code == "200004"
        assert caught.value.rate_limited is False

    @pytest.mark.asyncio
    async def test_the_caller_names_the_client_oid(self):
        exchange = Exchange(["accept"])
        trader = KuCoinTrader(exchange, CREDS, armed=True, rails=OpenRails())
        await trader.place_limit_ioc(
            "POP-USDT", "sell", size_base=1000, limit_price="0.05", client_id="cycle42"
        )
        assert exchange.posts[0]["clientOid"] == "cycle42"

    @pytest.mark.asyncio
    async def test_a_client_oid_that_could_escape_the_lookup_path_is_refused(self):
        trader = KuCoinTrader(Exchange([]), CREDS, armed=True, rails=OpenRails())
        with pytest.raises(OrderRejected, match="clientOid"):
            await trader.place_limit_ioc(
                "POP-USDT", "sell", size_base=1000, limit_price="0.05", client_id="../orders"
            )

    @pytest.mark.asyncio
    async def test_lookup_states(self):
        exchange = Exchange(["accept", "resting-timeout"])
        trader = KuCoinTrader(exchange, CREDS, armed=True, rails=OpenRails())
        await trader.place_limit_ioc(
            "POP-USDT", "sell", size_base=1000, limit_price="0.05", client_id="settled1"
        )
        with pytest.raises(OrderUncertain):
            await trader.place_limit_ioc(
                "POP-USDT", "sell", size_base=1000, limit_price="0.05", client_id="resting1"
            )
        assert (await trader.find_order("resting1")).state == FOUND
        settled = await trader.find_order("settled1", "POP-USDT")
        assert settled.state == FOUND and settled.order["dealSize"] == "1000"
        # Settled, but only the active lookup is asked: it cannot tell.
        assert (await trader.find_order("settled1")).state == UNKNOWN
        # Never placed: still not "absent", since nothing can prove it.
        never = await trader.find_order("never1", "POP-USDT")
        assert never.state == UNKNOWN
        assert "not exist" in never.detail
        exchange.done = "error"
        assert (await trader.find_order("settled1", "POP-USDT")).state == UNKNOWN

    def test_there_is_no_absent_state_to_resend_on(self):
        import arbsim.live.kucoin_trade as kucoin_trade

        assert not hasattr(kucoin_trade, "ABSENT")

    @pytest.mark.asyncio
    async def test_the_lookup_is_a_get_and_goes_out_unarmed(self):
        exchange = Exchange([])
        trader = KuCoinTrader(exchange, CREDS, armed=False)
        await trader.find_order("never1", "POP-USDT")
        assert exchange.active_lookups == 1 and exchange.done_reads == 1
        assert exchange.posts == []
