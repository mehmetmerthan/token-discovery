"""Both legs answer to the rails, and the rails judge the trade by its own amounts.

The review found two gaps.  ``rails.check`` ran only inside the EVM trader:
the KuCoin trader had no rails, no cap and no kill-file check, so the hedge
was bounded by nothing.  And the cap on the swap trusted a notional the
caller passed in: a plan spending $5,000 described as $50 passed every cap.

Now every order the KuCoin trader sends clears the kill switch, the
per-order cap and the daily caps first, and is on the books before it is
transmitted; an armed trader without rails refuses to exist.  The swap's
notional is derived from the plan -- its input when it spends the quote,
the pool's own simulated output when it sells for it -- and a caller's
figure that disagrees is refused rather than believed.
"""

from __future__ import annotations

import json

import pytest

import arbsim.live.cycle as cycle_module
from arbsim.live.credentials import KuCoinCredentials
from arbsim.live.cycle import CycleRunner, Direction
from arbsim.live.evm_trade import EvmTrader, SwapPlan, SwapResult, UnsafePlan
from arbsim.live.kucoin_trade import KuCoinTrader, OrderRejected
from arbsim.live.safety import APPROVAL, HEDGE, KILL_FILE, LimitBreached, SafetyRails
from arbsim.live.wallet import Wallet

from .test_evm_trade import FACTORY, TEST_ADDRESS, TEST_KEY, TOKEN_IN, TOKEN_OUT, FakeRpc

CREDS = KuCoinCredentials(key="apikey", secret="apisecret", passphrase="passphrase")
OK_RECEIPT = {"status": "0x1", "gasUsed": "0x5208", "effectiveGasPrice": "0x1"}

POP_RULES = {
    "symbol": "POP-USDT", "baseCurrency": "POP", "quoteCurrency": "USDT",
    "baseMinSize": "1", "quoteMinSize": "0.1", "baseIncrement": "1",
    "quoteIncrement": "0.000001", "priceIncrement": "0.000001", "minFunds": "0.1",
    "enableTrading": True,
}


class Exchange:
    """Accepts every order unless ``script`` says otherwise ("rate-limited"
    refuses one POST with 429000); remembers what reached it, and what the
    audit log already said when it did."""

    def __init__(self, audit_path=None, script=None):
        self.audit_path = audit_path
        self.script = list(script or [])
        self.posts: list[dict] = []
        self.audit_at_post: list[str] = []

    def request(self, method, url, data=None, headers=None):
        exchange = self
        endpoint = url.split("api.kucoin.com", 1)[1]

        class _Response:
            status = 200

            def __init__(self, body):
                self.body = body

            async def json(self, content_type=None):
                return self.body

        class _Context:
            async def __aenter__(self_inner):
                if method == "GET" and endpoint.startswith("/api/v2/symbols/"):
                    symbol = endpoint.rsplit("/", 1)[1]
                    base, quote = symbol.split("-")
                    return _Response({"code": "200000", "data": dict(
                        POP_RULES, symbol=symbol, baseCurrency=base, quoteCurrency=quote,
                        priceIncrement="0.0000000001", minFunds="0.0000001",
                        quoteMinSize="0.0000001",
                    )})
                if method == "POST" and endpoint == "/api/v1/hf/orders/sync":
                    body = json.loads(data)
                    exchange.posts.append(body)
                    if exchange.audit_path is not None and exchange.audit_path.exists():
                        exchange.audit_at_post.append(
                            exchange.audit_path.read_text(encoding="utf-8")
                        )
                    step = exchange.script.pop(0) if exchange.script else "accept"
                    if step == "rate-limited":
                        response = _Response({"code": "429000", "msg": "Too Many Requests"})
                        response.status = 429
                        return response
                    return _Response({"code": "200000", "data": {
                        "orderId": "ord-1", "clientOid": body["clientOid"], "orderTime": 1759132800000,
                        "originSize": body["size"], "dealSize": body["size"], "remainSize": "0",
                        "canceledSize": "0", "status": "done", "matchTime": 1759132800002,
                    }})
                raise AssertionError(f"unexpected {method} {endpoint}")

            async def __aexit__(self_inner, *exc):
                return False

        return _Context()


def _rails(tmp_path, **kwargs) -> SafetyRails:
    defaults = dict(directory=tmp_path, armed=True, max_trade_usd=50.0)
    defaults.update(kwargs)
    return SafetyRails(**defaults)


class TestTheHedgeClearsTheRails:
    @pytest.mark.asyncio
    async def test_a_kill_file_stops_the_hedge(self, tmp_path):
        rails = _rails(tmp_path)
        (tmp_path / KILL_FILE).write_text("stop", encoding="utf-8")
        exchange = Exchange()
        trader = KuCoinTrader(exchange, CREDS, armed=True, rails=rails)
        with pytest.raises(OrderRejected, match="rails"):
            await trader.place_limit_ioc("POP-USDT", "sell", 1000, 0.05, client_id="a1")
        assert exchange.posts == []

    @pytest.mark.asyncio
    async def test_an_order_over_the_per_order_cap_is_not_sent(self, tmp_path):
        """4,000 POP at 0.05 is $200 against a $50 cap."""
        exchange = Exchange()
        trader = KuCoinTrader(exchange, CREDS, armed=True, rails=_rails(tmp_path))
        with pytest.raises(OrderRejected, match="per-trade cap"):
            await trader.place_limit_ioc("POP-USDT", "sell", 4000, 0.05, client_id="a1")
        assert exchange.posts == []

    @pytest.mark.asyncio
    async def test_a_hedge_may_run_a_little_over_the_cap_it_closes(self, tmp_path):
        """A swap capped at $50 can deliver a hedge worth $51.20; refusing
        that would turn a capped trade into an unhedged one."""
        exchange = Exchange()
        trader = KuCoinTrader(exchange, CREDS, armed=True, rails=_rails(tmp_path))
        await trader.place_limit_ioc("POP-USDT", "sell", 1024, 0.05, client_id="a1")
        assert len(exchange.posts) == 1

    @pytest.mark.asyncio
    async def test_the_daily_cap_binds_the_exchange_side_too(self, tmp_path):
        rails = _rails(tmp_path, max_daily_notional_usd=100.0)
        exchange = Exchange()
        trader = KuCoinTrader(exchange, CREDS, armed=True, rails=rails)
        await trader.place_limit_ioc("POP-USDT", "sell", 900, 0.05, client_id="a1")
        await trader.place_limit_ioc("POP-USDT", "sell", 900, 0.05, client_id="a2")
        with pytest.raises(OrderRejected, match="daily"):
            await trader.place_limit_ioc("POP-USDT", "sell", 900, 0.05, client_id="a3")
        assert len(exchange.posts) == 2
        assert rails.exposure.cex_notional_today_usd == pytest.approx(90.0)

    @pytest.mark.asyncio
    async def test_the_order_is_on_the_books_before_it_is_sent(self, tmp_path):
        """Record first: a crash after the POST must not leave an order
        nobody wrote down."""
        rails = _rails(tmp_path)
        exchange = Exchange(audit_path=rails.audit_path)
        trader = KuCoinTrader(exchange, CREDS, armed=True, rails=rails)
        await trader.place_limit_ioc("POP-USDT", "sell", 1000, 0.05, client_id="intent42")
        assert "intent42" in exchange.audit_at_post[0]
        assert rails.exposure.orders_placed == 1
        assert rails.exposure.open_positions == 0  # a hedge closes, it does not open

    def test_an_armed_trader_without_rails_is_refused(self):
        with pytest.raises(OrderRejected, match="rails"):
            KuCoinTrader(Exchange(), CREDS, armed=True)

    @pytest.mark.asyncio
    async def test_a_rehearsal_is_refused_by_the_same_caps(self, tmp_path):
        """A dry run that passes where the armed one would fail proves
        nothing; only arming itself is not checked unarmed."""
        rails = _rails(tmp_path, armed=False)
        trader = KuCoinTrader(Exchange(), CREDS, armed=False, rails=rails)
        with pytest.raises(OrderRejected, match="per-trade cap"):
            await trader.place_limit_ioc("POP-USDT", "sell", 4000, 0.05)
        result = await trader.place_limit_ioc("POP-USDT", "sell", 1000, 0.05)
        assert result.dry is True

    @pytest.mark.asyncio
    async def test_an_order_the_rails_cannot_value_is_refused(self, tmp_path):
        trader = KuCoinTrader(Exchange(), CREDS, armed=True, rails=_rails(tmp_path))
        with pytest.raises(OrderRejected, match="value"):
            await trader.place_limit_ioc("POP-BTC", "sell", 1000, 0.0000005)


def _plan(**overrides) -> SwapPlan:
    base = dict(
        chain="bsc", dex="pancakeswap", kind="v3", token_in=TOKEN_IN, token_out=TOKEN_OUT,
        amount_in_raw=50 * 10**18, min_out_raw=995 * 10**18, quoted_out_raw=1000 * 10**18,
        recipient=TEST_ADDRESS, fee_bps=1.0, pool_factory=FACTORY,
        quote_token=TOKEN_IN, quote_usd=1.0,
    )
    base.update(overrides)
    return SwapPlan(**base)


def _swapper(tmp_path, **answers) -> EvmTrader:
    answers.setdefault("receipt", OK_RECEIPT)
    answers.setdefault("simulated", 1000 * 10**18)
    return EvmTrader(
        rpc=FakeRpc(**answers),
        wallet=Wallet(address=TEST_ADDRESS, _private_key=TEST_KEY),
        armed=True,
        rails=_rails(tmp_path),
    )


class TestTheSwapIsJudgedByItsOwnAmounts:
    @pytest.mark.asyncio
    async def test_a_plan_worth_more_than_the_caller_says_is_refused(self, tmp_path):
        """The review's example: $5,000 of input described as $50."""
        trader = _swapper(tmp_path, simulated=100_000 * 10**18)
        plan = _plan(amount_in_raw=5_000 * 10**18, min_out_raw=99_500 * 10**18,
                     quoted_out_raw=100_000 * 10**18)
        with pytest.raises(UnsafePlan, match="caller"):
            await trader.execute(plan, notional_usd=50.0)
        assert trader.rpc.sent == []

    @pytest.mark.asyncio
    async def test_without_a_caller_figure_the_derived_one_meets_the_cap(self, tmp_path):
        trader = _swapper(tmp_path, simulated=1_200 * 10**18)
        plan = _plan(amount_in_raw=60 * 10**18, min_out_raw=1_194 * 10**18,
                     quoted_out_raw=1_200 * 10**18)
        with pytest.raises(LimitBreached, match="per-trade cap"):
            await trader.execute(plan)
        assert trader.rpc.sent == []

    @pytest.mark.asyncio
    async def test_a_sale_is_valued_at_the_pools_own_answer(self, tmp_path):
        """Selling 2,000 tokens the pool will pay 100 USDT for is a $100
        trade, whatever the caller thinks the tokens are worth."""
        trader = _swapper(tmp_path, simulated=100 * 10**18)
        plan = _plan(token_in=TOKEN_OUT, token_out=TOKEN_IN, quote_token=TOKEN_IN,
                     amount_in_raw=2_000 * 10**18, min_out_raw=99 * 10**18,
                     quoted_out_raw=100 * 10**18)
        with pytest.raises(LimitBreached, match="per-trade cap"):
            await trader.execute(plan)
        assert trader.rpc.sent == []

    @pytest.mark.asyncio
    async def test_an_agreeing_caller_figure_passes(self, tmp_path):
        trader = _swapper(tmp_path)
        result = await trader.execute(_plan(), notional_usd=49.0)
        assert result.sent is True
        assert trader.rails.exposure.notional_today_usd == pytest.approx(50.0)

    @pytest.mark.asyncio
    async def test_a_plan_that_does_not_say_which_side_is_dollars_is_refused(self, tmp_path):
        trader = _swapper(tmp_path)
        with pytest.raises(UnsafePlan, match="quote"):
            await trader.execute(_plan(quote_token="", quote_usd=0.0))
        assert trader.rpc.sent == []

    def test_an_armed_swapper_without_rails_is_refused(self):
        with pytest.raises(UnsafePlan, match="rails"):
            EvmTrader(
                rpc=FakeRpc(),
                wallet=Wallet(address=TEST_ADDRESS, _private_key=TEST_KEY),
                armed=True,
            )

    @pytest.mark.asyncio
    async def test_no_approval_is_sent_for_a_swap_the_caps_will_refuse(self, tmp_path):
        """A sale the pool will pay $60 for, against a $50 cap, with no
        allowance yet: the approval used to be mined first and the swap
        refused after, leaving the gas spent and the allowance standing."""
        trader = _swapper(tmp_path, allowance=0, simulated=60 * 10**18)
        plan = _plan(token_in=TOKEN_OUT, token_out=TOKEN_IN, quote_token=TOKEN_IN,
                     amount_in_raw=1_200 * 10**18, min_out_raw=59_700 * 10**15,
                     quoted_out_raw=60 * 10**18)
        with pytest.raises(LimitBreached, match="per-trade cap"):
            await trader.execute(plan)
        assert trader.rpc.sent == []
        assert trader.rails.exposure.orders_placed == 0


class TestAResendIsOneOrder:
    @pytest.mark.asyncio
    async def test_a_resend_after_a_rate_limit_is_booked_once(self, tmp_path):
        """Two transmissions of one clientOid are one order on the books,
        and both transmissions are in the audit log."""
        rails = _rails(tmp_path)
        exchange = Exchange(script=["rate-limited", "accept"])
        trader = KuCoinTrader(exchange, CREDS, armed=True, rails=rails)
        with pytest.raises(OrderRejected) as refused:
            await trader.place_limit_ioc("POP-USDT", "sell", 1000, 0.05, client_id="h1")
        assert refused.value.rate_limited
        await trader.place_limit_ioc("POP-USDT", "sell", 1000, 0.05, client_id="h1")
        assert len(exchange.posts) == 2
        assert rails.exposure.orders_placed == 1
        assert rails.exposure.cex_notional_today_usd == pytest.approx(50.0)
        lines = rails.audit_path.read_text(encoding="utf-8").splitlines()
        sent = [json.loads(line) for line in lines if '"cex_order"' in line]
        assert [line["resend"] for line in sent] == [False, True]

    @pytest.mark.asyncio
    async def test_a_resend_still_stops_at_the_kill_switch(self, tmp_path):
        rails = _rails(tmp_path)
        exchange = Exchange(script=["rate-limited", "accept"])
        trader = KuCoinTrader(exchange, CREDS, armed=True, rails=rails)
        with pytest.raises(OrderRejected):
            await trader.place_limit_ioc("POP-USDT", "sell", 1000, 0.05, client_id="h1")
        (tmp_path / KILL_FILE).write_text("stop", encoding="utf-8")
        with pytest.raises(OrderRejected, match="rails"):
            await trader.place_limit_ioc("POP-USDT", "sell", 1000, 0.05, client_id="h1")
        assert len(exchange.posts) == 1

    @pytest.mark.asyncio
    async def test_one_client_oid_cannot_name_a_second_order(self, tmp_path):
        exchange = Exchange()
        trader = KuCoinTrader(exchange, CREDS, armed=True, rails=_rails(tmp_path))
        await trader.place_limit_ioc("POP-USDT", "sell", 1000, 0.05, client_id="h1")
        with pytest.raises(OrderRejected, match="different order"):
            await trader.place_limit_ioc("POP-USDT", "sell", 900, 0.05, client_id="h1")
        assert len(exchange.posts) == 1


class BookedSwap:
    """A settled swap that books itself, and the approval it needed, on the
    rails as the real trader does."""

    def __init__(self, rails):
        self.rails = rails
        self.calls = 0

    async def execute(self, plan, notional_usd=None):
        self.calls += 1
        self.rails.note_order(0.0, kind=APPROVAL)
        self.rails.note_order(50.0)
        return SwapResult(tx_hash="0xabc", sent=True, mined=True, succeeded=True,
                          simulated_out_raw=1000 * 10**18, delivered_out_raw=1000 * 10**18)

    async def decimals(self, chain, token):
        return 18


async def _cycle_with(rails, exchange=None):
    swap = BookedSwap(rails)
    runner = CycleRunner(
        trader=swap,
        cex=KuCoinTrader(exchange or Exchange(), CREDS, armed=True, rails=rails),
        rails=rails,
    )
    outcome = await runner.run(
        _plan(), "POP-USDT", Direction.BUY_DEX_SELL_CEX,
        cex_price=0.051, prices_usd={"BNB": 600.0, "USDT": 1.0},
    )
    return outcome, swap


class TestTheCycleAsksTheRailsBeforeTheSwap:
    """A hedge the rails refuse after the swap has settled is an unhedged
    position; the same refusal before the swap costs nothing."""

    @pytest.fixture(autouse=True)
    def _no_waiting(self, monkeypatch):
        monkeypatch.setattr(cycle_module, "CEX_RETRY_DELAY", 0.0)
        monkeypatch.setattr(cycle_module, "CEX_LOOKUP_DELAY", 0.0)

    @pytest.mark.asyncio
    async def test_a_hedge_over_the_exchanges_daily_cap_stops_the_cycle_first(self, tmp_path):
        """$90 of hedges today and a $100 cap: the next $51 hedge cannot go."""
        rails = _rails(tmp_path, max_daily_notional_usd=100.0, max_open_positions=5)
        rails.note_order(45.0, kind=HEDGE)
        rails.note_order(45.0, kind=HEDGE)
        outcome, swap = await _cycle_with(rails)
        assert swap.calls == 0
        assert outcome.dex is None
        assert "hedge cannot be placed" in outcome.reason
        assert outcome.exposed is False
        assert rails.is_halted()[0] is False

    @pytest.mark.asyncio
    async def test_a_day_whose_orders_the_swap_would_use_up_stops_the_cycle_first(self, tmp_path):
        """Two orders left today: the approval and the swap would take both,
        and the hedge would be the order over the cap."""
        rails = _rails(tmp_path, max_orders_per_day=4, max_open_positions=5)
        rails.note_order(0.0, kind=APPROVAL)
        rails.note_order(0.0, kind=APPROVAL)
        outcome, swap = await _cycle_with(rails)
        assert swap.calls == 0
        assert "orders today" in outcome.reason
        assert outcome.exposed is False

    @pytest.mark.asyncio
    async def test_a_cycle_inside_every_cap_runs_both_legs(self, tmp_path):
        rails = _rails(tmp_path, max_open_positions=5)
        exchange = Exchange()
        outcome, swap = await _cycle_with(rails, exchange)
        assert swap.calls == 1
        assert len(exchange.posts) == 1
        assert rails.exposure.orders_placed == 3  # approval, swap, hedge


class TestOneSetOfBooks:
    def test_legs_with_different_rails_are_refused(self, tmp_path):
        mine, other = _rails(tmp_path / "a"), _rails(tmp_path / "b")
        with pytest.raises(UnsafePlan, match="one set of books"):
            CycleRunner(
                trader=BookedSwap(mine),
                cex=KuCoinTrader(Exchange(), CREDS, armed=True, rails=other),
                rails=mine,
            )

    def test_a_cycle_given_no_rails_keeps_its_legs_books(self, tmp_path):
        rails = _rails(tmp_path)
        runner = CycleRunner(
            trader=BookedSwap(rails),
            cex=KuCoinTrader(Exchange(), CREDS, armed=True, rails=rails),
        )
        assert runner.rails is rails
