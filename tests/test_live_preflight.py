"""Reading the account before trading on it: unarmed, read-only, and refusing.

The review found the KuCoin trader's authenticated reads shared the order
gate: unarmed, ``accounts()`` returned ``{}`` without asking, so no balance,
permission or account-type check could run before arming.  The key version
was hardcoded "2", and whether the account is a classic or a high-frequency
one -- whose balances the classic endpoint reads as empty -- was never asked.

Now a signed GET is sent armed or not (only POST and DELETE wait for
arming), the key version comes from the environment ("2" by default), and a
preflight reads the key's permissions, the account type, the balances, the
symbols' rules and the clock.  A key that can withdraw, or an account this
trader cannot trade correctly, is refused, and no order follows the refusal.
"""

from __future__ import annotations

import time
from decimal import Decimal

import pytest

from arbsim.live.credentials import (
    KUCOIN_KEY,
    KUCOIN_KEY_VERSION,
    KUCOIN_PASSPHRASE,
    KUCOIN_SECRET,
    KuCoinCredentials,
    MissingCredentials,
    load_kucoin,
)
from arbsim.live.cycle import CycleRunner, Direction
from arbsim.live.evm_trade import SwapPlan, SwapResult
from arbsim.live.kucoin_trade import KuCoinTrader, OrderRejected, sign_request

from .live_fakes import OpenRails

CREDS = KuCoinCredentials(key="apikey", secret="apisecret", passphrase="passphrase")
SECRETS = ("apisecret", "passphrase")

POP_RULES = {
    "symbol": "POP-USDT", "baseCurrency": "POP", "quoteCurrency": "USDT",
    "baseMinSize": "100", "quoteMinSize": "0.1", "baseIncrement": "1",
    "quoteIncrement": "0.000001", "priceIncrement": "0.000001", "minFunds": "0.1",
    "enableTrading": True,
}


class Account:
    """KuCoin as the preflight sees it.  Records every request; places nothing
    unless ``accept_orders``."""

    def __init__(self, permission="General,Spot", api_version=2, hf=False,
                 balances=None, skew_ms=0, key_error=False, accept_orders=False):
        self.permission = permission
        self.api_version = api_version
        self.hf = hf
        self.balances = balances if balances is not None else {"USDT": "250.5", "POP": "3000"}
        self.skew_ms = skew_ms
        self.key_error = key_error
        self.accept_orders = accept_orders
        self.requests: list[tuple[str, str, bool]] = []

    def request(self, method, url, data=None, headers=None):
        account = self
        endpoint = url.split("api.kucoin.com", 1)[1]
        self.requests.append((method, endpoint, bool(headers)))

        class _Response:
            def __init__(self, body, status=200):
                self.body = body
                self.status = status

            async def json(self, content_type=None):
                return self.body

        class _Context:
            async def __aenter__(self_inner):
                return account._answer(method, endpoint, _Response)

            async def __aexit__(self_inner, *exc):
                return False

        return _Context()

    def _answer(self, method, endpoint, response):
        ok = lambda data: response({"code": "200000", "data": data})  # noqa: E731
        if method == "GET" and endpoint == "/api/v1/user/api-key":
            if self.key_error:
                return response({"code": "400003", "msg": "KC-API-KEY not exists"}, 401)
            return ok({"remark": "arbsim", "apiKey": "apikey", "apiVersion": self.api_version,
                       "permission": self.permission, "ipWhitelist": "", "isMaster": True})
        if method == "GET" and endpoint == "/api/v1/hf/accounts/opened":
            return ok(self.hf)
        if method == "GET" and endpoint.startswith("/api/v1/accounts?type="):
            kind = endpoint.split("=", 1)[1]
            return ok([{"currency": c, "type": kind, "available": a, "balance": a, "holds": "0"}
                       for c, a in self.balances.items()])
        if method == "GET" and endpoint.startswith("/api/v2/symbols/"):
            return ok(POP_RULES)
        if method == "GET" and endpoint == "/api/v1/timestamp":
            return ok(int(time.time() * 1000) - self.skew_ms)
        if method == "POST" and endpoint == "/api/v1/orders" and self.accept_orders:
            return ok({"orderId": "ord-1"})
        raise AssertionError(f"unexpected {method} {endpoint}")


class TestReadsGoOutUnarmedOrdersDoNot:
    @pytest.mark.asyncio
    async def test_a_signed_read_is_sent_unarmed_and_an_order_is_not(self):
        account = Account()
        trader = KuCoinTrader(account, CREDS, armed=False)
        balances = await trader.balances()
        assert balances == {"USDT": Decimal("250.5"), "POP": Decimal("3000")}
        result = await trader.place_limit_ioc("POP-USDT", "sell", 1000, 0.05)
        assert result.dry is True
        assert [m for m, _, signed in account.requests if signed] == ["GET"]
        assert all(method == "GET" for method, _, _ in account.requests)


class TestTheKeyVersion:
    def test_two_is_the_default(self):
        assert sign_request(CREDS, "GET", "/x", "", 1).headers["KC-API-KEY-VERSION"] == "2"

    def test_the_environment_can_declare_three(self):
        env = {KUCOIN_KEY: "k", KUCOIN_SECRET: "s", KUCOIN_PASSPHRASE: "p", KUCOIN_KEY_VERSION: "3"}
        credentials = load_kucoin(env)
        assert credentials.key_version == "3"
        assert sign_request(credentials, "GET", "/x", "", 1).headers["KC-API-KEY-VERSION"] == "3"

    def test_a_version_this_module_cannot_sign_is_refused(self):
        """Version 1 sent the passphrase in clear."""
        env = {KUCOIN_KEY: "k", KUCOIN_SECRET: "s", KUCOIN_PASSPHRASE: "p", KUCOIN_KEY_VERSION: "1"}
        with pytest.raises(MissingCredentials, match="version"):
            load_kucoin(env)


class TestThePreflight:
    @pytest.mark.asyncio
    async def test_a_trade_only_key_on_a_classic_account_passes(self):
        account = Account()
        trader = KuCoinTrader(account, CREDS, armed=False)
        report = await trader.preflight(["POP-USDT"], {"USDT": 100, "POP": "2000"})
        assert report.ok, report.problems
        assert report.account_type == "classic"
        assert report.can_withdraw is False
        assert report.permissions == ["General", "Spot"]
        assert report.key_version == "2"
        assert report.balances["USDT"] == Decimal("250.5")
        assert report.rules["POP-USDT"].base_increment == Decimal("1")
        assert abs(report.clock_skew_ms) < 1_000
        assert trader.key_refusal == ""
        assert all(method == "GET" for method, _, _ in account.requests)

    @pytest.mark.asyncio
    async def test_a_key_that_can_withdraw_is_refused_and_no_order_follows(self):
        account = Account(permission="General,Spot,Withdrawal", accept_orders=True)
        trader = KuCoinTrader(account, CREDS, armed=True, rails=OpenRails())
        report = await trader.preflight(["POP-USDT"])
        assert report.ok is False
        assert report.can_withdraw is True
        assert "withdraw" in report.problems[0]
        with pytest.raises(OrderRejected, match="preflight"):
            await trader.place_limit_ioc("POP-USDT", "sell", 1000, 0.05, client_id="h1")
        assert all(method == "GET" for method, _, _ in account.requests)

    @pytest.mark.asyncio
    async def test_a_high_frequency_account_is_refused_and_its_own_balances_read(self):
        account = Account(hf=True)
        trader = KuCoinTrader(account, CREDS, armed=False)
        report = await trader.preflight(["POP-USDT"])
        assert report.account_type == "hf"
        assert any("high-frequency" in problem for problem in report.problems)
        assert ("GET", "/api/v1/accounts?type=trade_hf", True) in account.requests
        assert "high-frequency" in trader.key_refusal

    @pytest.mark.asyncio
    async def test_a_key_record_that_cannot_be_read_is_a_refusal(self):
        """An unverified key is not a verified one."""
        trader = KuCoinTrader(Account(key_error=True), CREDS, armed=False)
        report = await trader.preflight(["POP-USDT"])
        assert report.ok is False
        assert "could not be read" in trader.key_refusal

    @pytest.mark.asyncio
    async def test_a_key_without_spot_trading_or_of_another_version_is_named(self):
        trader = KuCoinTrader(Account(permission="General", api_version=3), CREDS, armed=False)
        report = await trader.preflight(["POP-USDT"])
        assert any("spot" in problem for problem in report.problems)
        assert any("version 3" in problem for problem in report.problems)

    @pytest.mark.asyncio
    async def test_short_balances_and_a_far_clock_are_named_but_do_not_bar_the_key(self):
        account = Account(balances={"USDT": "50"}, skew_ms=10_000)
        trader = KuCoinTrader(account, CREDS, armed=False)
        report = await trader.preflight(["POP-USDT"], {"USDT": 100})
        assert any("50 USDT available" in problem for problem in report.problems)
        assert any("ms off" in problem for problem in report.problems)
        assert trader.key_refusal == ""


class TestTheCycleHearsTheRefusal:
    @pytest.mark.asyncio
    async def test_a_refused_key_stops_the_cycle_before_the_swap(self):
        """A hedge that will be refused after the swap is an unhedged
        position; the same refusal before it costs nothing."""
        account = Account(permission="General,Spot,Withdrawal")
        cex = KuCoinTrader(account, CREDS, armed=False)
        await cex.preflight(["POP-USDT"])

        class Swap:
            calls = 0

            async def execute(self, plan, notional_usd=None):
                Swap.calls += 1
                return SwapResult(sent=False, reason="not armed")

            async def decimals(self, chain, token):
                return 18

        plan = SwapPlan(
            chain="bsc", dex="pancakeswap", kind="v3",
            token_in="0x" + "11" * 20, token_out="0x" + "22" * 20,
            amount_in_raw=50 * 10**18, min_out_raw=995 * 10**18, quoted_out_raw=1000 * 10**18,
            recipient="0x" + "33" * 20, fee_bps=1.0, pool_factory="0x" + "44" * 20,
            quote_token="0x" + "11" * 20, quote_usd=1.0,
        )
        outcome = await CycleRunner(trader=Swap(), cex=cex).run(
            plan, "POP-USDT", Direction.BUY_DEX_SELL_CEX,
            cex_price=0.05, prices_usd={"BNB": 600.0, "USDT": 1.0},
        )
        assert Swap.calls == 0
        assert "preflight" in outcome.reason


class TestTheCommand:
    @pytest.mark.asyncio
    async def test_it_passes_a_good_account_and_prints_no_secret(self):
        from scripts.kucoin_preflight import run

        account = Account()
        status, lines = await run(account, CREDS, ["POP-USDT"], {"USDT": Decimal("100")})
        text = "\n".join(lines)
        assert status == 0
        assert "PASS" in text and "classic" in text
        assert not any(secret in text for secret in SECRETS)
        assert all(method == "GET" for method, _, _ in account.requests)

    @pytest.mark.asyncio
    async def test_it_fails_a_key_that_can_withdraw(self):
        from scripts.kucoin_preflight import run

        status, lines = await run(
            Account(permission="General,Spot,Withdrawal"), CREDS, ["POP-USDT"], {}
        )
        assert status == 1
        assert any("withdraw" in line for line in lines)

    def test_needs_are_exact_decimals(self):
        from scripts.kucoin_preflight import parse_needs

        assert parse_needs(["usdt=100.10", "POP=2000"]) == {
            "USDT": Decimal("100.10"), "POP": Decimal("2000"),
        }
        with pytest.raises(SystemExit):
            parse_needs(["USDT=lots"])
