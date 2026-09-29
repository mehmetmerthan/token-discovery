"""KuCoin's per-symbol rules, applied before an order is built.

The review read POP-USDT's public rules -- baseIncrement 1, baseMinSize 100,
quoteIncrement 0.000001, minFunds 0.1 -- and showed what the trader would
have sent: a sell size of ``1234.567891234567`` (not a multiple of 1) and
funds of ``49.12345679`` (not a multiple of 0.000001).  KuCoin rejects both,
so a hedge sized from a swap's output was refused three times after the
swap had already settled, and the cycle ended exposed.

Nothing in the live package read those rules.  Now the trader loads them,
rounds down as Decimal (never up: a sell rounded up sells tokens we do not
have), refuses what is below the minimums, and the cycle checks all of it
before the swap, while refusing is still free.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from arbsim.live.credentials import KuCoinCredentials
from arbsim.live.cycle import CycleRunner, Direction
from arbsim.live.evm_trade import SwapPlan, SwapResult
from arbsim.live.kucoin_trade import KuCoinTrader, OrderRejected, SymbolRules

CREDS = KuCoinCredentials(key="apikey", secret="apisecret", passphrase="passphrase")

# The public answer for POP-USDT as the review read it, 2026-09-23.
POP_USDT = {
    "symbol": "POP-USDT",
    "name": "POP-USDT",
    "baseCurrency": "POP",
    "quoteCurrency": "USDT",
    "feeCurrency": "USDT",
    "market": "USDS",
    "baseMinSize": "100",
    "quoteMinSize": "0.1",
    "baseMaxSize": "10000000000",
    "quoteMaxSize": "99999999",
    "baseIncrement": "1",
    "quoteIncrement": "0.000001",
    "priceIncrement": "0.000001",
    "priceLimitRate": "0.1",
    "minFunds": "0.1",
    "isMarginEnabled": False,
    "enableTrading": True,
}

USDT = "0x55d398326f99059ff775485246999027b3197955"
POP = "0x2222222222222222222222222222222222222222"
WALLET = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"


class PublicOnlySession:
    """Serves the public symbol endpoint; any other request fails the test."""

    def __init__(self, rules: dict | None = None):
        self.rules = rules if rules is not None else POP_USDT
        self.gets: list[str] = []

    def request(self, method, url, data=None, headers=None):
        session = self

        class _Response:
            status = 200

            async def json(self, content_type=None):
                return {"code": "200000", "data": session.rules}

        class _Context:
            async def __aenter__(self_inner):
                assert method == "GET", f"unexpected {method} {url}"
                assert "/api/v2/symbols/" in url, f"unexpected {url}"
                session.gets.append(url)
                return _Response()

            async def __aexit__(self_inner, *exc):
                return False

        return _Context()


def _rules(**overrides) -> SymbolRules:
    data = dict(POP_USDT)
    data.update(overrides)
    return SymbolRules.from_api(data)


class TestTheRulesAreRead:
    def test_the_public_answer_parses_as_decimals(self):
        rules = _rules()
        assert rules.base_increment == Decimal("1")
        assert rules.quote_increment == Decimal("0.000001")
        assert rules.base_min_size == Decimal("100")
        assert rules.min_funds == Decimal("0.1")
        assert rules.base_currency == "POP" and rules.quote_currency == "USDT"

    def test_a_missing_increment_is_refused_not_defaulted(self):
        data = dict(POP_USDT)
        del data["baseIncrement"]
        with pytest.raises(ValueError, match="baseIncrement"):
            SymbolRules.from_api(data)

    @pytest.mark.asyncio
    async def test_the_trader_loads_them_from_the_public_endpoint_and_keeps_them(self):
        session = PublicOnlySession()
        trader = KuCoinTrader(session, CREDS, armed=False)
        first = await trader.symbol_rules("POP-USDT")
        second = await trader.symbol_rules("POP-USDT")
        assert first.base_increment == Decimal("1")
        assert second is first
        assert len(session.gets) == 1
        assert session.gets[0].endswith("/api/v2/symbols/POP-USDT")

    @pytest.mark.asyncio
    async def test_stale_rules_are_read_again(self):
        session = PublicOnlySession()
        trader = KuCoinTrader(session, CREDS, armed=False)
        await trader.symbol_rules("POP-USDT")
        await trader.symbol_rules("POP-USDT", max_age=0.0)
        assert len(session.gets) == 2


class TestRoundingIsDownAndExact:
    def test_a_size_rounds_down_to_the_base_increment(self):
        """The review's example: 1234.567891234567 POP, increment 1."""
        assert _rules().round_size(1234.567891234567) == Decimal("1234")

    def test_funds_round_down_to_the_quote_increment(self):
        assert _rules().round_funds(49.123456789) == Decimal("49.123456")

    def test_a_float_is_read_as_its_shortest_decimal(self):
        """Decimal(0.3) is 0.29999...; rounding that down to 0.000001 would
        lose a whole increment the caller never asked to lose."""
        assert _rules().round_funds(0.3) == Decimal("0.3")

    def test_an_increment_that_is_not_a_power_of_ten(self):
        assert _rules(baseIncrement="5").round_size(Decimal("1234")) == Decimal("1230")

    def test_rounding_never_crosses_up_through_an_increment(self):
        """Thirty significant digits: the default Decimal context would round
        this to the next integer, and a sell would exceed what is held."""
        size = Decimal("999999999999.999999999999999999")
        assert _rules().round_size(size) == Decimal("999999999999")

    def test_prices_round_toward_the_stricter_side(self):
        """A sell limit rounds up (asks more), a buy limit rounds down."""
        rules = _rules(priceIncrement="0.0001")
        assert rules.round_price(Decimal("0.05123"), "sell") == Decimal("0.0513")
        assert rules.round_price(Decimal("0.05127"), "buy") == Decimal("0.0512")


class TestWhatCannotBePlacedIsRefusedUnsent:
    @pytest.mark.asyncio
    async def test_the_sent_size_is_a_multiple_of_the_increment(self):
        trader = KuCoinTrader(PublicOnlySession(), CREDS, armed=False)
        result = await trader.place_limit_ioc(
            "POP-USDT", "sell", size_base=1234.567891234567, limit_price=0.05
        )
        assert json.loads(result.request.body)["size"] == "1234"

    @pytest.mark.asyncio
    async def test_the_sent_price_is_on_the_price_grid(self):
        trader = KuCoinTrader(PublicOnlySession(), CREDS, armed=False)
        result = await trader.place_limit_ioc(
            "POP-USDT", "buy", size_base=1000, limit_price=0.049123456789
        )
        assert json.loads(result.request.body)["price"] == "0.049123"

    @pytest.mark.asyncio
    async def test_a_size_below_the_minimum_is_refused(self):
        trader = KuCoinTrader(PublicOnlySession(), CREDS, armed=False)
        with pytest.raises(OrderRejected, match="minimum"):
            await trader.place_limit_ioc("POP-USDT", "sell", size_base=99.9, limit_price=0.05)
        assert trader.dry_requests == 0

    @pytest.mark.asyncio
    async def test_a_value_below_the_minimum_is_refused(self):
        """1,000 POP at 0.00005 is five cents, under minFunds of 0.1."""
        trader = KuCoinTrader(PublicOnlySession(), CREDS, armed=False)
        with pytest.raises(OrderRejected, match="minimum"):
            await trader.place_limit_ioc("POP-USDT", "buy", size_base=1000, limit_price=0.00005)

    @pytest.mark.asyncio
    async def test_a_market_closed_to_trading_is_refused(self):
        trader = KuCoinTrader(PublicOnlySession(dict(POP_USDT, enableTrading=False)), CREDS)
        with pytest.raises(OrderRejected, match="not open"):
            await trader.place_limit_ioc("POP-USDT", "sell", size_base=1000, limit_price=0.05)


class NeverTrader:
    """A rehearsal's swap: built and refused at the last step."""

    calls = 0

    async def execute(self, plan, notional_usd=None):
        NeverTrader.calls += 1
        return SwapResult(sent=False, reason="not armed")

    async def decimals(self, chain, token):
        return 18


def _plan(amount_in_raw, quoted_out_raw) -> SwapPlan:
    return SwapPlan(
        chain="bsc", dex="pancakeswap", kind="v3", token_in=USDT, token_out=POP,
        amount_in_raw=amount_in_raw, min_out_raw=quoted_out_raw * 995 // 1000,
        quoted_out_raw=quoted_out_raw, recipient=WALLET, fee_bps=1.0,
        pool_factory="0x0bfbcf9fa4f9c56b0f40a671ad40e0805a091865",
        quote_token=USDT, quote_usd=1.0,
    )


class TestTheCycleChecksTheHedgeBeforeTheSwap:
    @pytest.mark.asyncio
    async def test_a_hedge_below_the_minimum_stops_the_cycle_before_the_swap(self):
        """50 POP could be bought on chain and never sold on KuCoin."""
        NeverTrader.calls = 0
        runner = CycleRunner(trader=NeverTrader(), cex=KuCoinTrader(PublicOnlySession(), CREDS))
        outcome = await runner.run(
            _plan(2 * 10**18, 50 * 10**18), "POP-USDT", Direction.BUY_DEX_SELL_CEX,
            cex_price=0.04, prices_usd={"BNB": 600.0, "USDT": 1.0},
        )
        assert NeverTrader.calls == 0
        assert outcome.dex is None
        assert "hedge cannot be placed" in outcome.reason
        assert outcome.exposed is False

    @pytest.mark.asyncio
    async def test_a_placeable_hedge_lets_the_swap_go(self):
        NeverTrader.calls = 0
        runner = CycleRunner(trader=NeverTrader(), cex=KuCoinTrader(PublicOnlySession(), CREDS))
        outcome = await runner.run(
            _plan(50 * 10**18, 1000 * 10**18), "POP-USDT", Direction.BUY_DEX_SELL_CEX,
            cex_price=0.05, prices_usd={"BNB": 600.0, "USDT": 1.0},
        )
        assert NeverTrader.calls == 1
        assert outcome.reason == "not armed"

    @pytest.mark.asyncio
    async def test_a_symbol_whose_rules_cannot_be_read_stops_the_cycle(self):
        class BrokenSession(PublicOnlySession):
            def request(self, method, url, data=None, headers=None):
                raise OSError("unreachable")

        NeverTrader.calls = 0
        runner = CycleRunner(trader=NeverTrader(), cex=KuCoinTrader(BrokenSession(), CREDS))
        outcome = await runner.run(
            _plan(50 * 10**18, 1000 * 10**18), "POP-USDT", Direction.BUY_DEX_SELL_CEX,
            cex_price=0.05, prices_usd={"BNB": 600.0, "USDT": 1.0},
        )
        assert NeverTrader.calls == 0
        assert "hedge cannot be placed" in outcome.reason


class TestPriceProtection:
    """KuCoin cancels a limit order priced past the market's ``priceLimitRate``
    ("Threshold for price protection"): such a hedge would fill nothing after
    the swap had settled.  POP-USDT states 0.05; the hedge's margin is at most
    100 bps, so it cannot bite there, but a market with a tighter threshold
    is refused before the swap."""

    def test_the_threshold_is_read_when_stated_and_none_when_not(self):
        assert _rules().price_limit_rate == Decimal("0.1")
        assert _rules(priceLimitRate="0.05").price_limit_rate == Decimal("0.05")
        for missing in ("", None, "0", "junk"):
            assert _rules(priceLimitRate=missing).price_limit_rate is None
        data = dict(POP_USDT)
        del data["priceLimitRate"]
        assert SymbolRules.from_api(data).price_limit_rate is None

    @pytest.mark.asyncio
    async def test_a_limit_at_or_past_the_threshold_stops_the_cycle_before_the_swap(self):
        NeverTrader.calls = 0
        session = PublicOnlySession(dict(POP_USDT, priceLimitRate="0.005"))
        runner = CycleRunner(trader=NeverTrader(), cex=KuCoinTrader(session, CREDS), cex_margin_bps=50.0)
        outcome = await runner.run(
            _plan(50 * 10**18, 1000 * 10**18), "POP-USDT", Direction.BUY_DEX_SELL_CEX,
            cex_price=0.05, prices_usd={"BNB": 600.0, "USDT": 1.0},
        )
        assert NeverTrader.calls == 0
        assert "price protection of 50 bps" in outcome.reason

    @pytest.mark.asyncio
    async def test_a_limit_inside_the_threshold_lets_the_swap_go(self):
        NeverTrader.calls = 0
        session = PublicOnlySession(dict(POP_USDT, priceLimitRate="0.05"))
        runner = CycleRunner(trader=NeverTrader(), cex=KuCoinTrader(session, CREDS), cex_margin_bps=100.0)
        outcome = await runner.run(
            _plan(50 * 10**18, 1000 * 10**18), "POP-USDT", Direction.BUY_DEX_SELL_CEX,
            cex_price=0.05, prices_usd={"BNB": 600.0, "USDT": 1.0},
        )
        assert NeverTrader.calls == 1
        assert outcome.reason == "not armed"
