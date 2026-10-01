"""Tests for request signing and executable DEX quotes.

A signing bug does not show up until the exchange rejects a live order, by
which point there is a position on one leg and none on the other. So the
signature is checked against an independently computed HMAC rather than
against itself, and the two details that actually break in practice are
pinned: the signed endpoint must include the query string exactly as sent,
and the signed body must be the byte-identical JSON transmitted.

The router quoting is the other half. The simulator prices a swap from
reserves; the router prices it the way it will when we trade. Encoding a
dynamic address array wrongly reverts rather than returning a wrong number,
which is the failure to prefer, but decoding wrongly would be silent -- so
the length prefix is verified rather than assumed.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json

import pytest

from arbsim.live.credentials import KuCoinCredentials
from arbsim.live.dex_quote import (
    ROUTERS,
    RouterQuote,
    decode_amounts_out,
    encode_get_amounts_out,
    router_for,
)
from arbsim.live.kucoin_trade import OrderRejected, KuCoinTrader, sign_request

from .live_fakes import loose_rules

CREDS = KuCoinCredentials(key="apikey", secret="apisecret", passphrase="passphrase")


def _expected(secret: str, payload: str) -> str:
    """Independently computed, so the test does not repeat the code."""
    return base64.b64encode(
        hmac.new(secret.encode(), payload.encode(), hashlib.sha256).digest()
    ).decode()


class TestSigning:
    def test_the_signature_matches_an_independent_hmac(self):
        request = sign_request(CREDS, "GET", "/api/v1/accounts", "", 1_700_000_000_000)
        payload = "1700000000000GET/api/v1/accounts"
        assert request.headers["KC-API-SIGN"] == _expected("apisecret", payload)

    def test_the_passphrase_is_signed_not_sent_in_clear(self):
        request = sign_request(CREDS, "GET", "/x", "", 1)
        assert request.headers["KC-API-PASSPHRASE"] != "passphrase"
        assert request.headers["KC-API-PASSPHRASE"] == _expected(
            "apisecret", "passphrase"
        )

    def test_the_query_string_is_part_of_the_signature(self):
        """Signing the bare path is how a signature silently stops matching."""
        plain = sign_request(CREDS, "GET", "/api/v1/accounts", "", 1)
        with_query = sign_request(CREDS, "GET", "/api/v1/accounts?type=trade", "", 1)
        assert plain.headers["KC-API-SIGN"] != with_query.headers["KC-API-SIGN"]

    def test_the_body_is_part_of_the_signature(self):
        empty = sign_request(CREDS, "POST", "/api/v1/orders", "", 1)
        filled = sign_request(CREDS, "POST", "/api/v1/orders", '{"a":1}', 1)
        assert empty.headers["KC-API-SIGN"] != filled.headers["KC-API-SIGN"]

    def test_the_method_is_part_of_the_signature(self):
        get = sign_request(CREDS, "GET", "/x", "", 1)
        post = sign_request(CREDS, "POST", "/x", "", 1)
        assert get.headers["KC-API-SIGN"] != post.headers["KC-API-SIGN"]

    def test_the_timestamp_is_part_of_the_signature(self):
        first = sign_request(CREDS, "GET", "/x", "", 1)
        second = sign_request(CREDS, "GET", "/x", "", 2)
        assert first.headers["KC-API-SIGN"] != second.headers["KC-API-SIGN"]

    def test_version_two_is_declared(self):
        """v1 and v2 sign the passphrase differently; the header selects."""
        assert sign_request(CREDS, "GET", "/x", "", 1).headers["KC-API-KEY-VERSION"] == "2"

    def test_the_url_is_the_base_plus_the_signed_endpoint(self):
        request = sign_request(CREDS, "GET", "/api/v1/accounts?type=trade", "", 1)
        assert request.url.endswith("/api/v1/accounts?type=trade")
        assert request.url.startswith("https://api.kucoin.com")


class _Session:
    """Serves public market data and signed reads; fails the test on any
    request that would change the account.

    An unarmed trader still reads a market's public rules -- unsigned, the
    same read the simulator makes -- so it can round and check an order it
    will not send, and it reads its own balances with a signed GET, which
    changes nothing.  No POST or DELETE may leave.
    """

    def __init__(self):
        self.calls = []
        self.signed: list[str] = []

    def request(self, method, url, data=None, headers=None):
        if method == "GET" and headers and ("/api/v1/accounts" in url or "/api/v1/hf/accounts/opened" in url):
            self.signed.append(f"GET {url.split('api.kucoin.com', 1)[1]}")
            opened = "/api/v1/hf/accounts/opened" in url

            class _Balances:
                status = 200

                async def json(self, content_type=None):
                    if opened:  # KuCoin's documented answer: a boolean
                        return {"code": "200000", "data": False}
                    return {"code": "200000", "data": [
                        {"id": "548674591753", "currency": "USDT", "type": "trade",
                         "balance": "12.5", "available": "12.5", "holds": "0"},
                    ]}

            class _BalancesContext:
                async def __aenter__(self_inner):
                    return _Balances()

                async def __aexit__(self_inner, *exc):
                    return False

            return _BalancesContext()
        if method == "GET" and "/api/v2/symbols/" in url and not headers:
            symbol = url.rsplit("/", 1)[1]
            rules = loose_rules(symbol)

            class _Response:
                status = 200

                async def json(self, content_type=None):
                    return {"code": "200000", "data": {
                        "symbol": rules.symbol, "baseCurrency": rules.base_currency,
                        "quoteCurrency": rules.quote_currency, "baseMinSize": "0.0001",
                        "quoteMinSize": "0.01", "baseIncrement": "0.0001",
                        "quoteIncrement": "0.000001", "priceIncrement": "0.00000001",
                        "minFunds": "0.1", "enableTrading": True,
                    }}

            class _Context:
                async def __aenter__(self_inner):
                    return _Response()

                async def __aexit__(self_inner, *exc):
                    return False

            return _Context()
        raise AssertionError("an unarmed trader must not transmit")  # pragma: no cover


class TestUnarmedNeverTransmits:
    """The rehearsal has to run the same code, and send nothing."""

    @pytest.mark.asyncio
    async def test_placing_an_order_unarmed_sends_nothing(self):
        trader = KuCoinTrader(_Session(), CREDS, armed=False)
        result = await trader.place_limit_ioc("TUT-USDT", "buy", size_base=100, limit_price=0.5)
        assert result.dry is True
        assert trader.requests_sent == 0
        assert trader.dry_requests == 1

    @pytest.mark.asyncio
    async def test_reading_balances_unarmed_is_a_real_read(self):
        """A signed GET changes nothing, and a rehearsal that cannot read the
        account it would trade on is not rehearsing it."""
        session = _Session()
        trader = KuCoinTrader(session, CREDS, armed=False)
        assert await trader.accounts() == {"USDT": 12.5}
        # Where the balances are is asked first (trade here), once.
        assert session.signed == ["GET /api/v1/hf/accounts/opened", "GET /api/v1/accounts?type=trade"]
        assert await trader.accounts() == {"USDT": 12.5}
        assert session.signed[2:] == ["GET /api/v1/accounts?type=trade"]
        assert trader.requests_sent == 3
        assert trader.dry_requests == 0

    @pytest.mark.asyncio
    async def test_a_rehearsal_still_validates_its_arguments(self):
        """Otherwise a dry run passes and the armed one fails."""
        trader = KuCoinTrader(_Session(), CREDS, armed=False)
        with pytest.raises(OrderRejected, match="buy or sell"):
            await trader.place_limit_ioc("TUT-USDT", "hodl", size_base=100, limit_price=0.5)
        with pytest.raises(OrderRejected, match="non-positive size"):
            await trader.place_limit_ioc("TUT-USDT", "buy", size_base=0, limit_price=0.5)
        with pytest.raises(OrderRejected, match="non-positive limit"):
            await trader.place_limit_ioc("TUT-USDT", "buy", size_base=100, limit_price=0)


class TestOrderEncoding:
    @pytest.mark.asyncio
    async def test_both_sides_are_sized_in_base_units_with_a_limit(self):
        trader = KuCoinTrader(_Session(), CREDS, armed=False)
        for side in ("buy", "sell"):
            result = await trader.place_limit_ioc(
                "TUT-USDT", side, size_base=1234.5, limit_price=0.5
            )
            body = json.loads(result.request.body)
            assert body["size"] == "1234.5"
            assert body["price"] == "0.5"
            assert body["type"] == "limit" and body["timeInForce"] == "IOC"
            assert "funds" not in body

    @pytest.mark.asyncio
    async def test_each_order_carries_a_unique_client_id(self):
        """The exchange dedupes on it; a collision would drop a leg."""
        trader = KuCoinTrader(_Session(), CREDS, armed=False)
        ids = set()
        for _ in range(5):
            result = await trader.place_limit_ioc(
                "TUT-USDT", "buy", size_base=100, limit_price=0.5
            )
            ids.add(json.loads(result.request.body)["clientOid"])
        assert len(ids) == 5


class TestRouterQuoteEncoding:
    ADDRESS_A = "0x20d6015660b3fe52e6690a889b5C51F69902cE0e"
    ADDRESS_B = "0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c"

    def test_the_selector_leads(self):
        data = encode_get_amounts_out(1, [self.ADDRESS_A, self.ADDRESS_B])
        assert data.startswith("0xd06ca61f")

    def test_the_dynamic_array_offset_is_two_words(self):
        """Head is (amountIn, offset); the tail starts right after it."""
        data = encode_get_amounts_out(1, [self.ADDRESS_A, self.ADDRESS_B])
        body = data[10:]
        offset = int(body[64:128], 16)
        assert offset == 0x40

    def test_the_path_length_and_members_follow(self):
        data = encode_get_amounts_out(777, [self.ADDRESS_A, self.ADDRESS_B])
        body = data[10:]
        assert int(body[0:64], 16) == 777
        assert int(body[128:192], 16) == 2
        assert body[192:256].endswith(self.ADDRESS_A[2:].lower())
        assert body[256:320].endswith(self.ADDRESS_B[2:].lower())

    def test_a_malformed_address_is_refused(self):
        with pytest.raises(ValueError, match="not an address"):
            encode_get_amounts_out(1, ["0x1234", self.ADDRESS_B])

    def test_a_three_hop_path_encodes(self):
        data = encode_get_amounts_out(
            1, [self.ADDRESS_A, self.ADDRESS_B, self.ADDRESS_A]
        )
        assert int(data[10:][128:192], 16) == 3


class TestRouterQuoteDecoding:
    def _encoded(self, amounts: list[int]) -> str:
        words = [f"{0x20:064x}", f"{len(amounts):064x}"]
        words += [f"{a:064x}" for a in amounts]
        return "0x" + "".join(words)

    def test_amounts_decode_in_order(self):
        assert decode_amounts_out(self._encoded([100, 250]), 2) == [100, 250]

    def test_a_length_mismatch_is_refused_not_guessed(self):
        with pytest.raises(ValueError, match="expected 3"):
            decode_amounts_out(self._encoded([100, 250]), 3)

    def test_a_truncated_return_is_refused(self):
        with pytest.raises(ValueError):
            decode_amounts_out("0x1234", 2)


class TestDisagreementMetric:
    """The number the whole exercise exists to produce."""

    def test_agreement_is_zero_bps(self):
        quote = RouterQuote(amount_in=1.0, amount_out=100.0, model_out=100.0, router="r")
        assert quote.disagreement_bps == pytest.approx(0.0)

    def test_a_router_paying_more_is_positive(self):
        quote = RouterQuote(amount_in=1.0, amount_out=101.0, model_out=100.0, router="r")
        assert quote.disagreement_bps == pytest.approx(100.0)

    def test_a_router_paying_less_is_negative(self):
        """The direction that would mean the edge was never there."""
        quote = RouterQuote(amount_in=1.0, amount_out=99.0, model_out=100.0, router="r")
        assert quote.disagreement_bps == pytest.approx(-100.0)

    def test_a_zero_model_does_not_divide(self):
        quote = RouterQuote(amount_in=1.0, amount_out=99.0, model_out=0.0, router="r")
        assert quote.disagreement_bps == 0.0

    def test_price_is_out_over_in(self):
        quote = RouterQuote(amount_in=2.0, amount_out=50.0, model_out=50.0, router="r")
        assert quote.price == pytest.approx(25.0)


class TestRouterRegistry:
    def test_the_traded_venues_have_routers(self):
        """The routes that earned in the 24h run must be quotable."""
        assert router_for("base", "aerodrome")  # VIRTUAL, DEUS
        assert router_for("bsc", "pancakeswap")  # TUT, BR

    def test_an_unknown_venue_returns_none_rather_than_a_guess(self):
        assert router_for("base", "someunknowndex") is None
        assert router_for("solana", "raydium") is None

    def test_lookup_is_case_insensitive(self):
        assert router_for("BSC", "PancakeSwap") == router_for("bsc", "pancakeswap")

    def test_every_registered_router_is_an_address(self):
        for (chain, dex), address in ROUTERS.items():
            assert address.startswith("0x") and len(address) == 42, (chain, dex)
