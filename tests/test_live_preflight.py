"""Reading the account before trading on it: unarmed, read-only, and refusing.

The review found the KuCoin trader's authenticated reads shared the order
gate: unarmed, ``accounts()`` returned ``{}`` without asking, so no balance,
permission or account-type check could run before arming.  The key version
was hardcoded "2", and whether the account is a classic or a high-frequency
one -- whose balances the classic endpoint reads as empty -- was never asked.

Now a signed GET is sent armed or not (only POST and DELETE wait for
arming), the key version comes from the environment ("2" by default), and a
preflight reads the key's record, the account's mode and type, the
balances, the symbols' rules, the fees and the clock.

KuCoin's research of 2026-09-29 (``docs/research/kucoin-api-2026.md``)
changed three things here.  The permission check was a search for the word
"withdraw", and KuCoin calls its withdrawal permission ``Transfer``: a key
that could withdraw passed, and the fixtures used a made-up "Withdrawal".
It is an allowlist now, and the fixtures use KuCoin's own values.  Since the
owner's decision of 2026-10-02 (the system moves its own funds) the list is
General, Spot, Transfer and FlexTransfers (InnerTransfer, the name the key's
record has also used); everything else is refused.  The high-frequency flag no longer refuses an
account: every classic account orders through ``/api/v1/hf/orders``, and the
flag only says whether its balances are under ``trade_hf`` or ``trade``.  And
two refusals are new: an account in the Unified (UTA) mode, which orders
through an API this trader does not speak, and a key of any KuCoin site but
the global one.  Every answer below is shaped as KuCoin documents it.
"""

from __future__ import annotations

import time
from decimal import Decimal

import pytest

from arbsim.config import FeeConfig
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
    "symbol": "POP-USDT", "name": "POP-USDT", "baseCurrency": "POP", "quoteCurrency": "USDT",
    "feeCurrency": "USDT", "market": "ALTS", "baseMinSize": "100", "quoteMinSize": "0.1",
    "baseMaxSize": "10000000000", "quoteMaxSize": "99999999", "baseIncrement": "1",
    "quoteIncrement": "0.000001", "priceIncrement": "0.000001", "priceLimitRate": "0.05",
    "minFunds": "0.1", "isMarginEnabled": False, "enableTrading": True, "feeCategory": 3,
    "makerFeeCoefficient": "1.00", "takerFeeCoefficient": "1.00", "st": False,
}
"""``GET /api/v2/symbols/POP-USDT``, as observed on 2026-09-29."""

POP_STATS = {
    "time": 1759132800000, "symbol": "POP-USDT", "buy": "0.001483", "sell": "0.001493",
    "changeRate": "-0.0114", "changePrice": "-0.000017", "high": "0.00152", "low": "0.00146",
    "vol": "36210000", "volValue": "53803.2", "last": "0.001488", "averagePrice": "0.0015",
    "takerFeeRate": "0.001", "makerFeeRate": "0.001", "takerCoefficient": "3", "makerCoefficient": "3",
}
"""``GET /api/v1/market/stats?symbol=POP-USDT``: the class fee the engine reads."""


class Account:
    """KuCoin as the preflight sees it.  Records every request; places nothing
    unless ``accept_orders``.  Balances sit under the account type the
    ``hf`` flag names, and the other one reads empty, as KuCoin's does."""

    def __init__(self, permission="General,Spot", api_version=2, hf=False,
                 balances=None, skew_ms=0, key_error=False, accept_orders=False,
                 mode="CLASSIC", mode_error=False, site="global", region="TR",
                 opened_error=False, taker="0.003", fees_error=False, stats_error=False):
        self.permission = permission
        self.api_version = api_version
        self.hf = hf
        self.balances = balances if balances is not None else {"USDT": "250.5", "POP": "3000"}
        self.skew_ms = skew_ms
        self.key_error = key_error
        self.accept_orders = accept_orders
        self.mode = mode
        self.mode_error = mode_error
        self.site = site
        self.region = region
        self.opened_error = opened_error
        self.taker = taker
        self.fees_error = fees_error
        self.stats_error = stats_error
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
            record = {"remark": "arbsim", "apiKey": "68d4a2645******3841d", "apiVersion": self.api_version,
                      "permission": self.permission, "ipWhitelist": "203.0.113.7", "createdAt": 1758765668000,
                      "uid": 165000215, "isMaster": True, "region": self.region, "kycStatus": 1}
            if self.site is not None:
                record["siteType"] = self.site
            return ok(record)
        if method == "GET" and endpoint == "/api/ua/v2/account/mode":
            if self.mode_error:
                return response({"code": "400007", "msg": "Access denied, require more permission"})
            return ok({"selfAccountMode": self.mode, "unifiedSubAccount": [], "classicSubAccount": []})
        if method == "GET" and endpoint == "/api/v1/hf/accounts/opened":
            if self.opened_error:
                return response({"code": "500000", "msg": "Internal Server Error"}, 503)
            return ok(self.hf)
        if method == "GET" and endpoint.startswith("/api/v1/accounts?type="):
            kind = endpoint.split("=", 1)[1]
            held = kind == ("trade_hf" if self.hf else "trade")
            return ok([{"id": f"a{n}", "currency": c, "type": kind, "balance": a, "available": a, "holds": "0"}
                       for n, (c, a) in enumerate(self.balances.items())] if held else [])
        if method == "GET" and endpoint.startswith("/api/v2/symbols/"):
            return ok(POP_RULES)
        if method == "GET" and endpoint == "/api/v1/trade-fees?symbols=POP-USDT":
            if self.fees_error:
                return response({"code": "400007", "msg": "Access denied"})
            return ok([{"symbol": "POP-USDT", "takerFeeRate": self.taker, "makerFeeRate": self.taker}])
        if method == "GET" and endpoint == "/api/v1/market/stats?symbol=POP-USDT":
            if self.stats_error:
                raise OSError("unreachable")
            return ok(POP_STATS)
        if method == "GET" and endpoint == "/api/v1/timestamp":
            return ok(int(time.time() * 1000) - self.skew_ms)
        if method == "POST" and endpoint == "/api/v1/hf/orders/sync" and self.accept_orders:
            return ok({"orderId": "ord-1", "clientOid": "h1", "orderTime": 1759132800000,
                       "originSize": "1000", "dealSize": "1000", "remainSize": "0",
                       "canceledSize": "0", "status": "done", "matchTime": 1759132800002})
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
        assert result.request.endpoint == "/api/v1/hf/orders/sync"
        # where the balances are, then the balances; the order is not sent
        assert [endpoint for _, endpoint, signed in account.requests if signed] == [
            "/api/v1/hf/accounts/opened", "/api/v1/accounts?type=trade",
        ]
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
    async def test_a_first_read_refused_for_its_timestamp_is_signed_again(self):
        """The owner's preflight of 2026-10-03: the first signed request, the
        key's record, came back 400002 "Invalid KC-API-TIMESTAMP" while every
        later one passed."""
        account = Account(permission="General,Spot,Transfer,FlexTransfers")
        answer = account._answer
        refused = []

        def first_late(method, endpoint, response):
            if method == "GET" and endpoint == "/api/v1/user/api-key" and not refused:
                refused.append(endpoint)
                return response({"code": "400002", "msg": "Invalid KC-API-TIMESTAMP."})
            return answer(method, endpoint, response)

        account._answer = first_late
        trader = KuCoinTrader(account, CREDS, armed=False)
        report = await trader.preflight(["POP-USDT"])
        assert report.ok, report.problems
        assert report.can_withdraw is True and "FlexTransfers" in report.permissions
        sent = [endpoint for _, endpoint, _ in account.requests]
        assert sent[0] == "/api/v1/timestamp", "the connection is opened unsigned first"
        assert sent.count("/api/v1/user/api-key") == 2

    @pytest.mark.asyncio
    async def test_a_key_refused_for_its_ip_says_so(self):
        """The owner's dry run of 2026-10-04: the home connection's address
        had changed, KuCoin answered 400006 to every signed request, and the
        start-up said only "no key"."""
        account = Account(permission="General,Spot,Transfer,FlexTransfers")
        answer = account._answer

        def wrong_ip(method, endpoint, response):
            if endpoint == "/api/v1/timestamp":
                return answer(method, endpoint, response)
            return response({"code": "400006", "msg": "Invalid request ip, the current clientIp is:1.2.3.4."})

        account._answer = wrong_ip
        report = await KuCoinTrader(account, CREDS, armed=False).preflight(["POP-USDT"])
        assert not report.ok
        assert any("400006" in p and "IP restriction" in p for p in report.problems), report.problems

    @pytest.mark.asyncio
    async def test_an_order_refused_for_its_timestamp_is_not_resent(self):
        account = Account(accept_orders=True)

        def late(method, endpoint, response):
            return response({"code": "400002", "msg": "Invalid KC-API-TIMESTAMP."})

        account._answer = late
        trader = KuCoinTrader(account, CREDS, armed=True, rails=OpenRails())
        # only a read is signed again: an order goes through _send once, and
        # KuCoin's 400002 is a refusal before acceptance
        with pytest.raises(OrderRejected, match="400002"):
            await trader._send(sign_request(CREDS, "POST", "/api/v1/hf/orders/sync", "{}"), {})
        assert [m for m, _, _ in account.requests] == ["POST"]

    @pytest.mark.asyncio
    async def test_a_general_and_spot_key_on_a_classic_account_passes(self):
        account = Account()
        trader = KuCoinTrader(account, CREDS, armed=False)
        report = await trader.preflight(["POP-USDT"], {"USDT": 100, "POP": "2000"})
        assert report.ok, report.problems
        assert report.account_mode == "CLASSIC"
        assert report.site_type == "global" and report.region == "TR"
        assert report.account_type == "classic" and report.balance_account == "trade"
        assert report.can_withdraw is False
        assert report.permissions == ["General", "Spot"]
        assert report.refused_permissions == []
        assert report.key_version == "2"
        assert report.ip_restricted is True
        assert report.balances["USDT"] == Decimal("250.5")
        assert report.rules["POP-USDT"].base_increment == Decimal("1")
        assert report.rules["POP-USDT"].price_limit_rate == Decimal("0.05")
        assert abs(report.clock_skew_ms) < 1_000
        assert trader.key_refusal == ""
        assert all(method == "GET" for method, _, _ in account.requests)

    @pytest.mark.asyncio
    async def test_a_key_that_can_withdraw_passes_and_says_so(self):
        """The owner decided on 2026-10-02 that the system moves its own
        funds: Transfer (KuCoin's name for withdrawal) and FlexTransfers
        (Funding <-> Trading) pass, and the report says the key can withdraw."""
        account = Account(permission="General,Spot,Transfer,FlexTransfers", accept_orders=True)
        trader = KuCoinTrader(account, CREDS, armed=False)
        report = await trader.preflight(["POP-USDT"])
        assert report.ok, report.problems
        assert report.can_withdraw is True
        assert report.refused_permissions == []
        assert trader.key_refusal == ""

    @pytest.mark.asyncio
    async def test_a_margin_key_is_still_refused_and_no_order_follows(self):
        account = Account(permission="General,Spot,Transfer,Margin", accept_orders=True)
        trader = KuCoinTrader(account, CREDS, armed=True, rails=OpenRails())
        report = await trader.preflight(["POP-USDT"])
        assert report.ok is False
        assert report.refused_permissions == ["Margin"]
        assert "Margin" in report.problems[0]
        with pytest.raises(OrderRejected, match="preflight"):
            await trader.place_limit_ioc("POP-USDT", "sell", 1000, 0.05, client_id="h1")
        assert all(method == "GET" for method, _, _ in account.requests)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("permission, refused", [
        ("General,Spot,Transfer", []),
        ("General,Spot,InnerTransfer", []),
        ("General,Spot,FlexTransfers", []),
        ("General,Spot,Transfer,FlexTransfers", []),
        ("General,Spot,Margin", ["Margin"]),
        ("General,Spot,Futures", ["Futures"]),
        ("General,Spot,Unified", ["Unified"]),
        ("General,Spot,Earn", ["Earn"]),
        ("General,Spot,SomethingKuCoinAddsLater", ["SomethingKuCoinAddsLater"]),
        # KuCoin's own example record
        ("General,Futures,Unified,Spot,Earn,InnerTransfer,Margin",
         ["Futures", "Unified", "Earn", "Margin"]),
    ])
    async def test_only_the_allowlist_passes(self, permission, refused):
        trader = KuCoinTrader(Account(permission=permission), CREDS, armed=False)
        report = await trader.preflight(["POP-USDT"])
        assert report.refused_permissions == refused
        if refused:
            assert report.ok is False
            assert "beyond General, Spot, Transfer and FlexTransfers" in trader.key_refusal
        else:
            assert report.ok, report.problems

    @pytest.mark.asyncio
    async def test_the_allowlist_ignores_case_and_spacing(self):
        trader = KuCoinTrader(Account(permission="general, SPOT"), CREDS, armed=False)
        report = await trader.preflight(["POP-USDT"])
        assert report.ok, report.problems

    @pytest.mark.asyncio
    async def test_a_high_frequency_flag_selects_the_trade_hf_balances_and_is_not_refused(self):
        """The flag says where the balances are; orders go to /api/v1/hf/orders
        either way.  Its balances are read from trade_hf, never from trade."""
        account = Account(hf=True)
        trader = KuCoinTrader(account, CREDS, armed=False)
        report = await trader.preflight(["POP-USDT"], {"USDT": 100})
        assert report.ok, report.problems
        assert report.account_type == "hf" and report.balance_account == "trade_hf"
        assert report.balances["USDT"] == Decimal("250.5")
        assert ("GET", "/api/v1/accounts?type=trade_hf", True) in account.requests
        assert ("GET", "/api/v1/accounts?type=trade", True) not in account.requests
        assert trader.key_refusal == ""
        # remembered: a later read without an account type reads the same one
        before = len(account.requests)
        assert (await trader.accounts())["USDT"] == 250.5
        assert account.requests[before:] == [("GET", "/api/v1/accounts?type=trade_hf", True)]

    @pytest.mark.asyncio
    async def test_an_unreadable_account_type_refuses_and_reads_no_balance(self):
        """Reading the wrong account reads empty, which would pass for a
        shortfall; so nothing is read."""
        account = Account(opened_error=True)
        trader = KuCoinTrader(account, CREDS, armed=False)
        report = await trader.preflight(["POP-USDT"], {"USDT": 100})
        assert "account type" in trader.key_refusal
        assert not any(endpoint.startswith("/api/v1/accounts") for _, endpoint, _ in account.requests)
        assert any("not read" in problem for problem in report.problems)

    @pytest.mark.asyncio
    async def test_a_unified_account_is_refused(self):
        """A Unified Trading Account orders through /api/ua/v2/..., which this
        trader does not speak.  KuCoin 5.0 migrates accounts from October 2026."""
        account = Account(mode="UNIFIED", accept_orders=True)
        trader = KuCoinTrader(account, CREDS, armed=True, rails=OpenRails())
        report = await trader.preflight(["POP-USDT"])
        assert report.account_mode == "UNIFIED"
        assert report.ok is False
        assert "UNIFIED" in trader.key_refusal and "UTA" in trader.key_refusal
        with pytest.raises(OrderRejected, match="preflight"):
            await trader.place_limit_ioc("POP-USDT", "sell", 1000, 0.05, client_id="h1")
        assert all(method == "GET" for method, _, _ in account.requests)

    @pytest.mark.asyncio
    async def test_an_account_mode_that_cannot_be_read_is_a_refusal(self):
        trader = KuCoinTrader(Account(mode_error=True), CREDS, armed=False)
        await trader.preflight(["POP-USDT"])
        assert "account mode" in trader.key_refusal

    @pytest.mark.asyncio
    @pytest.mark.parametrize("site, words", [
        ("turkey", "https://api.kucoin.tr"),
        ("europe", "siteType europe"),
        ("australia", "siteType australia"),
        ("thailand", "siteType thailand"),
        (None, "does not say"),
    ])
    async def test_a_key_of_any_site_but_the_global_one_is_refused(self, site, words):
        trader = KuCoinTrader(Account(site=site), CREDS, armed=False)
        report = await trader.preflight(["POP-USDT"])
        assert report.ok is False
        assert words in trader.key_refusal
        assert "api.kucoin.com" in trader.key_refusal

    @pytest.mark.asyncio
    async def test_a_key_record_that_cannot_be_read_is_a_refusal(self):
        """An unverified key is not a verified one; a key declared at the
        wrong version is the likely cause, and the refusal says so."""
        trader = KuCoinTrader(Account(key_error=True), CREDS, armed=False)
        report = await trader.preflight(["POP-USDT"])
        assert report.ok is False
        assert "could not be read" in trader.key_refusal
        assert "KUCOIN_API_KEY_VERSION=3" in trader.key_refusal

    @pytest.mark.asyncio
    async def test_a_key_without_spot_trading_or_of_another_version_is_named(self):
        trader = KuCoinTrader(Account(permission="General", api_version=3), CREDS, armed=False)
        report = await trader.preflight(["POP-USDT"])
        assert any("spot" in problem for problem in report.problems)
        assert any("version 3" in problem and "KUCOIN_API_KEY_VERSION=3" in problem
                   for problem in report.problems)

    @pytest.mark.asyncio
    async def test_short_balances_and_a_far_clock_are_named_but_do_not_bar_the_key(self):
        account = Account(balances={"USDT": "50"}, skew_ms=10_000)
        trader = KuCoinTrader(account, CREDS, armed=False)
        report = await trader.preflight(["POP-USDT"], {"USDT": 100})
        assert any("50 USDT available" in problem for problem in report.problems)
        assert any("ms off" in problem for problem in report.problems)
        assert trader.key_refusal == ""


class TestTheFeeIsReadNotAssumed:
    @pytest.mark.asyncio
    async def test_the_accounts_fee_and_the_tickers_class_fee_are_both_read(self):
        account = Account()
        report = await KuCoinTrader(account, CREDS, armed=False).preflight(["POP-USDT"])
        check = report.fees["POP-USDT"]
        assert check.taker == Decimal("0.003") and check.maker == Decimal("0.003")
        assert check.class_taker == Decimal("0.003")  # 0.001 x class coefficient 3
        assert check.problems == []
        assert ("GET", "/api/v1/trade-fees?symbols=POP-USDT", True) in account.requests
        assert ("GET", "/api/v1/market/stats?symbol=POP-USDT", False) in account.requests

    @pytest.mark.asyncio
    async def test_a_fee_that_differs_or_cannot_be_read_is_reported_not_refused(self):
        """A fee is a cost, not a safety property: the operator judges it."""
        report = await KuCoinTrader(Account(taker="0.0025"), CREDS, armed=False).preflight(["POP-USDT"])
        assert report.ok, report.problems
        assert report.fees["POP-USDT"].taker == Decimal("0.0025")
        broken = await KuCoinTrader(Account(fees_error=True, stats_error=True), CREDS,
                                    armed=False).preflight(["POP-USDT"])
        assert broken.ok, broken.problems
        check = broken.fees["POP-USDT"]
        assert check.taker is None and check.class_taker is None
        assert len(check.problems) == 2


class TestTheCycleHearsTheRefusal:
    @pytest.mark.asyncio
    async def test_a_refused_key_stops_the_cycle_before_the_swap(self):
        """A hedge that will be refused after the swap is an unhedged
        position; the same refusal before it costs nothing."""
        account = Account(permission="General,Spot,Margin")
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
        status, lines = await run(account, CREDS, ["POP-USDT"], {"USDT": Decimal("100")},
                                  FeeConfig(holds_kcs=False))
        text = "\n".join(lines)
        assert status == 0
        assert "PASS" in text
        assert "CLASSIC" in text and "global" in text and "under trade" in text
        assert "price protection 5%" in text
        assert "account 0.3%; class fee 0.3%; decision 0.3%" in text
        assert "WARNING" not in text
        assert not any(secret in text for secret in SECRETS)
        assert all(method == "GET" for method, _, _ in account.requests)

    @pytest.mark.asyncio
    async def test_the_kcs_discount_is_shown_and_warned_when_no_kcs_is_held(self):
        """Fees with the KCS discount (--kcs-discount; the code's defaults hold
        it too): the decision is 0.24% where the account's rate is 0.3%, since
        KuCoin applies the discount after the fill -- said as a note, not a
        warning -- and an account holding no KCS gets the full fee: warned."""
        from scripts.kucoin_preflight import run

        status, lines = await run(Account(), CREDS, ["POP-USDT"], {})
        text = "\n".join(lines)
        assert status == 0
        assert "decision 0.24%" in text and "before the KCS discount" in text
        assert "WARNINGS" in text and "holds no KCS" in text

    @pytest.mark.asyncio
    async def test_it_passes_a_key_that_can_withdraw_and_shows_it(self):
        from scripts.kucoin_preflight import run

        status, lines = await run(
            Account(permission="General,Spot,Transfer,FlexTransfers"), CREDS, ["POP-USDT"], {}
        )
        assert status == 0
        assert any("can withdraw" in line and "yes" in line for line in lines)

    @pytest.mark.asyncio
    async def test_it_fails_a_key_with_a_permission_outside_the_allowlist(self):
        from scripts.kucoin_preflight import run

        status, lines = await run(
            Account(permission="General,Spot,Transfer,Futures"), CREDS, ["POP-USDT"], {}
        )
        assert status == 1
        assert any("refused: Futures" in line for line in lines)

    @pytest.mark.asyncio
    async def test_it_fails_a_unified_account_and_a_turkiye_key(self):
        from scripts.kucoin_preflight import run

        status, lines = await run(Account(mode="UNIFIED", site="turkey", region="TR"), CREDS,
                                  ["POP-USDT"], {})
        text = "\n".join(lines)
        assert status == 1
        assert "account mode      UNIFIED" in text
        assert "site              turkey (KYC region TR)" in text
        assert "api.kucoin.tr" in text

    def test_needs_are_exact_decimals(self):
        from scripts.kucoin_preflight import parse_needs

        assert parse_needs(["usdt=100.10", "POP=2000"]) == {
            "USDT": Decimal("100.10"), "POP": Decimal("2000"),
        }
        with pytest.raises(SystemExit):
            parse_needs(["USDT=lots"])
