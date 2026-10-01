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
whose answer was lost was still sent three times.

On 2026-09-29 the trader moved to KuCoin's current order API
(``/api/v1/hf/orders*``; the old family is "abandoned").  Its clientOid
lookup (``GET /api/v1/hf/orders/client-order/{clientOid}?symbol=``) returns
done orders too, which is better -- but "not found" there still proves
nothing, because placement is asynchronous and a record can lag its order.
The fake here answers as KuCoin documents the HF endpoints, with the lags
that make the rule necessary: after a send whose answer is lost the hedge
is looked up by its clientOid and in the market's done orders, and never
sent again -- not found is unknown, and unknown halts.  Only a rate-limit
refusal, which creates nothing, is resent.
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal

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

ORDER_PATH = "/api/v1/hf/orders/sync"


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
"""What the HF clientOid lookup answers for an order it cannot show is not
documented; this fake uses a refusal code, and ``not_found`` can make it an
empty 200000 answer instead.  Either is "not found", and neither is absence."""

EMPTY = {"code": "200000", "data": None}


def _split(url: str) -> tuple[str, dict[str, str]]:
    endpoint = url.split("api.kucoin.com", 1)[1]
    path, _, query = endpoint.partition("?")
    params = dict(part.split("=", 1) for part in query.split("&") if "=" in part)
    return path, params


class Exchange:
    """A scripted KuCoin whose order endpoints behave as its documentation says.

    ``post_script`` is consumed one entry per order POST (``/api/v1/hf/orders/sync``):
      "accept"          -- matched at once (IOC, filled in full) and answered:
                           ``status`` done and its ``dealSize``;
      "accept-timeout"  -- matched and filled, then the response is lost;
      "resting-timeout" -- accepted and still active, then the response is lost;
      "accept-500000"   -- matched and filled, answered 500000 in an HTTP 200;
      "accept-102426"   -- matched and filled, answered 102426 "duplicate clientOid";
      "accept-503"      -- matched and filled, answered by the gateway with HTTP 503;
      "accept-no-id"    -- matched and filled, answered 200000 with no orderId;
      "accept-other"    -- matched and filled, answered for another clientOid;
      "busy-230005"     -- nothing created, answered 230005 "system busy";
      "reject-balance"  -- refused with ``reject_code``, nothing created;
      "rate-limited"    -- refused with 429000, nothing created;
      "lost"            -- never arrives, and the read times out.
    The clientOid lookup returns the order, active or done, once it has been
    asked about it ``lookup_lag`` times (placement is asynchronous, and a
    record can lag its order); before that, and for a clientOid it does not
    know, it answers ``not_found``.  The done list holds settled orders, each
    visible only after ``done_lag`` reads of it; ``done`` is "list" or
    "error".  Every order read needs ``symbol``, as KuCoin's do.
    """

    def __init__(self, post_script, *, done="list", done_lag=0, active_lookup="docs",
                 lookup_lag=0, not_found=NOT_EXIST, reject_code="102421"):
        self.post_script = list(post_script)
        self.done = done
        self.done_lag = done_lag
        self.active_lookup = active_lookup
        self.lookup_lag = lookup_lag
        self.not_found = not_found
        self.reject_code = reject_code
        self.posts: list[dict] = []
        self.paths: list[str] = []
        self.orders: dict[str, dict] = {}
        self.asked: dict[str, int] = {}
        self.active_lookups = 0
        self.done_reads = 0
        self.order_reads = 0

    def request(self, method, url, data=None, headers=None):
        exchange = self

        class _Context:
            async def __aenter__(self_inner):
                return exchange._answer(method, url, data)

            async def __aexit__(self_inner, *exc):
                return False

        return _Context()

    def _order(self, body: dict, active: bool) -> dict:
        """An order record as ``GET /api/v1/hf/orders/{orderId}`` documents it."""
        size = Decimal(body["size"])
        dealt = Decimal(0) if active else size
        order = {
            "id": f"order-{len(self.orders) + 1}", "clientOid": body["clientOid"],
            "symbol": body["symbol"], "opType": "DEAL", "type": body["type"], "side": body["side"],
            "price": body["price"], "size": body["size"], "funds": "0",
            "dealSize": str(dealt), "dealFunds": "0" if active else "51",
            "fee": "0" if active else "0.05", "feeCurrency": "USDT", "stp": None,
            "timeInForce": body["timeInForce"], "postOnly": False, "hidden": False, "iceberg": False,
            "visibleSize": "0", "cancelAfter": 0, "channel": "API", "remark": None, "tags": None,
            "cancelExist": False, "createdAt": 1759132800000, "lastUpdatedAt": 1759132800040,
            "tradeType": "TRADE", "inOrderBook": active, "cancelledSize": "0", "cancelledFunds": "0",
            "remainSize": body["size"] if active else "0", "remainFunds": "0", "tax": "0",
            "cancelReason": 0, "active": active,
        }
        self.orders[body["clientOid"]] = order
        return order

    @staticmethod
    def _sync_answer(order: dict, client_oid: str | None = None) -> dict:
        """``POST /api/v1/hf/orders/sync``'s documented answer for ``order``."""
        return {"code": "200000", "data": {
            "orderId": order["id"], "clientOid": client_oid or order["clientOid"],
            "orderTime": 1759132800000, "originSize": order["size"], "dealSize": order["dealSize"],
            "remainSize": order["remainSize"], "canceledSize": order["cancelledSize"],
            "status": "open" if order["active"] else "done", "matchTime": 1759132800002,
        }}

    def _answer(self, method, url, data):
        path, params = _split(url)
        self.paths.append(f"{method} {url.split('api.kucoin.com', 1)[1]}")
        if method == "GET" and path.startswith("/api/v2/symbols/"):
            symbol = path.rsplit("/", 1)[1]
            rules = {
                "symbol": symbol, "baseCurrency": symbol.split("-")[0],
                "quoteCurrency": symbol.split("-")[1], "baseMinSize": "1",
                "quoteMinSize": "0.1", "baseIncrement": "1", "quoteIncrement": "0.000001",
                "priceIncrement": "0.000001", "minFunds": "0.1", "enableTrading": True,
                "priceLimitRate": "0.05",
            }
            return _Response(200, {"code": "200000", "data": rules})
        if method == "POST" and path == ORDER_PATH:
            body = json.loads(data)
            self.posts.append(body)
            step = self.post_script.pop(0) if self.post_script else "accept"
            if step in ("accept", "accept-timeout", "resting-timeout", "accept-500000",
                        "accept-102426", "accept-503", "accept-no-id", "accept-other"):
                order = self._order(body, active=step == "resting-timeout")
                if step in ("accept-timeout", "resting-timeout"):
                    raise asyncio.TimeoutError()
                if step == "accept-500000":
                    return _Response(200, {"code": "500000", "msg": "Internal Server Error"})
                if step == "accept-102426":
                    return _Response(200, {"code": "102426", "msg": "Duplicate user-defined unique order ID"})
                if step == "accept-503":
                    return _Response(503, {"code": "503", "msg": "Service Unavailable"})
                if step == "accept-no-id":
                    return _Response(200, {"code": "200000", "data": {}})
                if step == "accept-other":
                    return _Response(200, self._sync_answer(order, client_oid="someone-else"))
                return _Response(200, self._sync_answer(order))
            if step == "busy-230005":
                return _Response(200, {"code": "230005", "msg": "The system is busy, please try again later"})
            if step == "reject-balance":
                return _Response(200, {"code": self.reject_code, "msg": "Insufficient account balance"})
            if step == "rate-limited":
                return _Response(429, {"code": "429000", "msg": "Too Many Requests"})
            if step == "lost":
                raise asyncio.TimeoutError()
            raise AssertionError(step)
        if method == "GET" and path.startswith("/api/v1/hf/"):
            if params.get("symbol") != "POP-USDT":
                return _Response(200, {"code": "400100", "msg": "symbol is required"})
        if method == "GET" and path.startswith("/api/v1/hf/orders/client-order/"):
            self.active_lookups += 1
            if self.active_lookup == "error":
                raise asyncio.TimeoutError()
            oid = path.rsplit("/", 1)[1]
            self.asked[oid] = self.asked.get(oid, 0) + 1
            order = self.orders.get(oid)
            if order is not None and self.asked[oid] > self.lookup_lag:
                return _Response(200, {"code": "200000", "data": order})
            return _Response(200, self.not_found)
        if method == "GET" and path == "/api/v1/hf/orders/done":
            self.done_reads += 1
            if self.done == "error":
                raise asyncio.TimeoutError()
            assert params.get("limit") == "100"
            visible = self.done_reads > self.done_lag
            items = [o for o in reversed(self.orders.values()) if not o["active"]] if visible else []
            return _Response(200, {"code": "200000", "data": {"lastId": 19814995255305, "items": items}})
        if method == "GET" and path.startswith("/api/v1/hf/orders/"):
            self.order_reads += 1
            order_id = path.rsplit("/", 1)[1]
            for order in self.orders.values():
                if order["id"] == order_id:
                    return _Response(200, {"code": "200000", "data": order})
            return _Response(200, NOT_EXIST)
        raise AssertionError(f"unexpected {method} {path}")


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


class TestTheHedgeGoesToTheCurrentEndpoints:
    @pytest.mark.asyncio
    async def test_it_is_placed_synchronously_and_read_back_on_its_market(self):
        """Placed through /api/v1/hf/orders/sync, whose answer says done and
        how much matched, then read back with its symbol for the funds and
        the fee, which that answer does not carry."""
        exchange = Exchange(["accept"])
        outcome, rails = await _cycle(exchange)
        assert outcome.complete is True and not rails.halted
        assert exchange.paths[1].startswith(f"POST {ORDER_PATH}")
        assert exchange.paths[2] == "GET /api/v1/hf/orders/order-1?symbol=POP-USDT"
        assert outcome.fill["dealFunds"] == "51" and outcome.fill["fee"] == "0.05"
        assert not any(path.startswith(("POST /api/v1/orders", "GET /api/v1/orders")) for path in exchange.paths)

    @pytest.mark.asyncio
    async def test_the_answer_to_the_order_is_kept(self):
        trader = KuCoinTrader(Exchange(["accept"]), CREDS, armed=True, rails=OpenRails())
        result = await trader.place_limit_ioc(
            "POP-USDT", "sell", size_base=1000, limit_price="0.05", client_id="kept1"
        )
        assert result.order_id == "order-1"
        assert result.status == "done"
        assert result.deal_size == Decimal("1000")
        assert result.cancelled_size == Decimal("0")
        assert result.request.endpoint == ORDER_PATH

    @pytest.mark.asyncio
    async def test_a_record_that_disagrees_with_the_answer_leaves_the_fill_unknown(self):
        """Two answers about one order cannot both be booked."""

        class Disagreeing(Exchange):
            def _answer(self, method, url, data):
                response = super()._answer(method, url, data)
                path, _ = _split(url)
                if method == "GET" and path == "/api/v1/hf/orders/order-1":
                    response.body = {"code": "200000", "data": dict(response.body["data"], dealSize="600")}
                return response

        exchange = Disagreeing(["accept"])
        outcome, rails = await _cycle(exchange)
        assert exchange.order_reads == cycle_module.FILL_CHECKS
        assert outcome.hedge_unknown is True and outcome.exposed is True
        assert "600" in outcome.reason and rails.halted
        assert len(exchange.posts) == 1


class TestALostAnswerIsNeverSentAgain:
    @pytest.mark.asyncio
    async def test_the_reviews_repro_a_settled_hedge_whose_answer_was_lost_is_sent_once(self):
        """Accepted, filled, answer lost; the clientOid lookup has not caught
        up with it any of the times it is asked, and the done list cannot be
        read.  The old code sent this hedge three times and then called it
        unplaced."""
        exchange = Exchange(["accept-timeout"] * 3, done="error", lookup_lag=99)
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
        exchange = Exchange(["accept-timeout"], done="error", lookup_lag=99)
        outcome, _ = await _cycle(exchange)
        steps = unwind_plan(outcome.as_dict())
        assert len(steps) == 1
        assert steps[0].order["endpoint"] == (
            f"/api/v1/hf/orders/client-order/{outcome.cex_client_oid}?symbol=POP-USDT"
        )
        assert steps[0].order["then"] == "/api/v1/hf/orders/done?symbol=POP-USDT&limit=100"
        assert outcome.cex_client_oid in steps[0].order["match"]
        assert "sell" not in steps[0].order.get("side", "")

    @pytest.mark.asyncio
    async def test_a_settled_hedge_is_found_by_its_client_oid_and_booked(self):
        """The HF lookup returns done orders, so the done list is not needed."""
        exchange = Exchange(["accept-timeout"])
        outcome, rails = await _cycle(exchange)
        assert len(exchange.posts) == 1
        assert outcome.cex_order_id == "order-1"
        assert outcome.complete is True and outcome.exposed is False
        assert exchange.done_reads == 0
        assert not rails.halted

    @pytest.mark.asyncio
    async def test_a_settled_hedge_the_lookup_lags_is_found_in_the_done_list_and_booked(self):
        exchange = Exchange(["accept-timeout", "accept-timeout"], lookup_lag=99)
        outcome, rails = await _cycle(exchange)
        assert len(exchange.posts) == 1
        assert outcome.cex_order_id == "order-1"
        assert outcome.complete is True
        assert outcome.exposed is False
        assert not rails.halted

    @pytest.mark.asyncio
    async def test_a_lookup_that_catches_up_on_a_later_try_finds_it(self):
        exchange = Exchange(["accept-timeout", "accept"], lookup_lag=1, done_lag=99)
        outcome, _ = await _cycle(exchange)
        assert len(exchange.posts) == 1
        assert exchange.active_lookups == 2
        assert outcome.complete is True

    @pytest.mark.asyncio
    async def test_a_done_list_that_lags_is_read_again_not_answered_by_a_resend(self):
        exchange = Exchange(["accept-timeout", "accept"], done_lag=1, lookup_lag=99)
        outcome, _ = await _cycle(exchange)
        assert len(exchange.posts) == 1
        assert exchange.done_reads == 2
        assert outcome.cex_order_id == "order-1"
        assert outcome.complete is True

    @pytest.mark.asyncio
    async def test_a_done_list_that_never_shows_it_leaves_the_hedge_unknown(self):
        exchange = Exchange(["accept-timeout", "accept"], done_lag=99, lookup_lag=99)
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
    @pytest.mark.parametrize("step", [
        "accept-500000", "accept-102426", "accept-503", "accept-no-id", "accept-other",
    ])
    async def test_an_ambiguous_answer_to_an_accepted_order_is_looked_up_and_booked_once(self, step):
        """500000 in an HTTP 200, a duplicate clientOid, a gateway 5xx, an
        acceptance with no id, an answer for another clientOid: each may sit
        on an order that exists. Looked up by our own clientOid, found, read
        by its id -- never sent again."""
        exchange = Exchange([step, "accept"])
        outcome, rails = await _cycle(exchange)
        assert len(exchange.posts) == 1
        assert outcome.cex_order_id == "order-1"
        assert outcome.complete is True and not rails.halted

    @pytest.mark.asyncio
    async def test_a_busy_answer_that_created_nothing_still_halts_as_unknown(self):
        """230005 "system busy" does not prove refusal: looked up, not
        found, unknown -- and not sent again."""
        exchange = Exchange(["busy-230005", "accept"])
        outcome, rails = await _cycle(exchange)
        assert len(exchange.posts) == 1
        assert outcome.hedge_unknown is True and rails.halted

    @pytest.mark.asyncio
    @pytest.mark.parametrize("not_found", [NOT_EXIST, EMPTY])
    async def test_any_not_found_answer_from_the_lookup_is_unknown(self, not_found):
        """Which answer the HF lookup gives for an order it cannot show is
        not documented; neither kind is taken as absence."""
        exchange = Exchange(["lost", "accept"], not_found=not_found)
        outcome, rails = await _cycle(exchange)
        assert len(exchange.posts) == 1
        assert outcome.hedge_unknown is True and rails.halted

    @pytest.mark.asyncio
    @pytest.mark.parametrize("code", ["102421", "200004"])
    async def test_a_definitive_refusal_is_not_retried(self, code):
        """Resending an order the exchange refused gets the same refusal."""
        exchange = Exchange(["reject-balance", "accept"], reject_code=code)
        outcome, rails = await _cycle(exchange)
        assert len(exchange.posts) == 1
        assert outcome.exposed is True
        assert outcome.hedge_unknown is False
        assert rails.halted
        assert "Insufficient account balance" in outcome.reason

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
        assert caught.value.code == "102421"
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
        assert (await trader.find_order("resting1", "POP-USDT")).state == FOUND
        settled = await trader.find_order("settled1", "POP-USDT")
        assert settled.state == FOUND and settled.order["dealSize"] == "1000"
        assert exchange.done_reads == 0  # the HF lookup returns done orders
        # Without the market nothing can be asked: KuCoin's reads need it.
        asked = exchange.active_lookups
        without = await trader.find_order("settled1")
        assert without.state == UNKNOWN and "market" in without.detail
        assert exchange.active_lookups == asked
        # Never placed: still not "absent", since nothing can prove it.
        never = await trader.find_order("never1", "POP-USDT")
        assert never.state == UNKNOWN
        assert "not exist" in never.detail
        # Settled, but the lookup lags and the done list fails: unknown.
        exchange.lookup_lag, exchange.done = 99, "error"
        assert (await trader.find_order("settled1", "POP-USDT")).state == UNKNOWN

    @pytest.mark.asyncio
    async def test_a_record_for_another_client_oid_or_market_is_not_ours(self):
        class Misnaming(Exchange):
            def _answer(self, method, url, data):
                path, _ = _split(url)
                if path.startswith("/api/v1/hf/orders/client-order/"):
                    self.active_lookups += 1
                    return _Response(200, {"code": "200000", "data": {
                        "id": "x1", "clientOid": "someone-else", "symbol": "POP-USDT", "active": False}})
                if path == "/api/v1/hf/orders/done":
                    self.done_reads += 1
                    return _Response(200, {"code": "200000", "data": {"lastId": 1, "items": [
                        {"id": "x2", "clientOid": "mine1", "symbol": "AKE-USDT", "active": False},
                        {"id": "x3", "symbol": "POP-USDT", "active": False},
                    ]}})
                return super()._answer(method, url, data)

        trader = KuCoinTrader(Misnaming([]), CREDS, armed=False)
        lookup = await trader.find_order("mine1", "POP-USDT")
        assert lookup.state == UNKNOWN

    @pytest.mark.asyncio
    async def test_the_done_list_is_paged_by_last_id(self):
        class Paged(Exchange):
            def _answer(self, method, url, data):
                path, params = _split(url)
                if path == "/api/v1/hf/orders/done":
                    self.done_reads += 1
                    self.paths.append(f"{method} {url.split('api.kucoin.com', 1)[1]}")
                    if "lastId" not in params:
                        items = [{"id": f"o{n}", "clientOid": f"other{n}", "symbol": "POP-USDT"}
                                 for n in range(100)]
                        return _Response(200, {"code": "200000", "data": {"lastId": 777, "items": items}})
                    assert params["lastId"] == "777"
                    return _Response(200, {"code": "200000", "data": {"lastId": 776, "items": [
                        {"id": "mine", "clientOid": "late1", "symbol": "POP-USDT", "active": False}]}})
                return super()._answer(method, url, data)

        exchange = Paged([], lookup_lag=99)
        lookup = await KuCoinTrader(exchange, CREDS, armed=False).find_order("late1", "POP-USDT")
        assert lookup.state == FOUND and lookup.order["id"] == "mine"
        assert exchange.done_reads == 2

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
        assert all(path.startswith("GET /api/v1/hf/orders/") for path in exchange.paths)
