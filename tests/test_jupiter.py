"""Tests for the Jupiter quote client and the Solana measurement harness.

Jupiter is a different kind of source from a pool read: its quote is routed
and size-specific, so it already contains price impact and may price a
different pool than the feed named. The arithmetic that separates those
effects is what these tests pin.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from scripts.jupiter import (
    USDC_DECIMALS,
    USDC_MINT,
    JupiterClient,
    JupiterError,
    Quote,
    _route_labels,
    _to_float,
)
from scripts.measure_solana import SOLANA_SLOT_SECONDS, Sampler
from scripts.measure_feed_lag import Target


def make_quote(
    in_amount: float = 1.0,
    out_amount: float = 100.0,
    in_decimals: int = 9,
    out_decimals: int = 6,
    price_impact: float = 0.0,
    context_slot: int = 1000,
    routes: tuple[str, ...] = ("Raydium",),
) -> Quote:
    return Quote(
        input_mint="InMint",
        output_mint=USDC_MINT,
        in_amount_raw=int(in_amount * 10**in_decimals),
        out_amount_raw=int(out_amount * 10**out_decimals),
        in_decimals=in_decimals,
        out_decimals=out_decimals,
        price_impact=price_impact,
        context_slot=context_slot,
        route_labels=routes,
    )


class TestQuoteArithmetic:
    def test_raw_amounts_are_scaled_by_decimals(self):
        quote = make_quote(in_amount=2.5, out_amount=250.0)
        assert quote.in_amount == pytest.approx(2.5)
        assert quote.out_amount == pytest.approx(250.0)

    def test_executable_price_is_output_per_input(self):
        """The number a taker actually receives, impact and routing included."""
        quote = make_quote(in_amount=2.5, out_amount=250.0)
        assert quote.executable_price == pytest.approx(100.0)

    def test_spot_price_removes_this_trade_s_own_impact(self):
        """Recovers the near-spot price without a second, tiny quote."""
        quote = make_quote(in_amount=1.0, out_amount=99.0, price_impact=0.01)
        assert quote.executable_price == pytest.approx(99.0)
        assert quote.spot_price == pytest.approx(100.0)

    def test_zero_impact_leaves_the_price_unchanged(self):
        quote = make_quote(price_impact=0.0)
        assert quote.spot_price == pytest.approx(quote.executable_price)

    def test_negative_impact_is_handled(self):
        """A favourable route can report negative impact."""
        quote = make_quote(in_amount=1.0, out_amount=101.0, price_impact=-0.01)
        assert quote.spot_price == pytest.approx(100.0)

    @pytest.mark.parametrize("impact", [1.0, 1.5, -1.0, -2.0])
    def test_absurd_impact_falls_back_to_the_executable_price(self, impact):
        """Dividing by 1 - impact would be meaningless or explode."""
        quote = make_quote(price_impact=impact)
        assert quote.spot_price == pytest.approx(quote.executable_price)

    def test_zero_input_gives_zero_price(self):
        quote = Quote(
            input_mint="a", output_mint="b", in_amount_raw=0, out_amount_raw=1,
            in_decimals=9, out_decimals=6, price_impact=0.0,
            context_slot=0, route_labels=(),
        )
        assert quote.executable_price == 0.0

    def test_decimal_asymmetry_is_respected(self):
        """A 9-decimal token into 6-decimal USDC must not be off by 1000x."""
        quote = make_quote(in_amount=1.0, out_amount=102.0)
        assert quote.executable_price == pytest.approx(102.0)
        assert USDC_DECIMALS == 6


class TestRouteLabels:
    def test_extracts_labels_in_order(self):
        payload = {
            "routePlan": [
                {"swapInfo": {"label": "Raydium"}},
                {"swapInfo": {"label": "Meteora DLMM"}},
            ]
        }
        assert _route_labels(payload) == ("Raydium", "Meteora DLMM")

    def test_falls_back_to_amm_key(self):
        payload = {"routePlan": [{"swapInfo": {"ammKey": "abc123"}}]}
        assert _route_labels(payload) == ("abc123",)

    def test_missing_route_plan_is_empty(self):
        assert _route_labels({}) == ()

    def test_malformed_legs_are_skipped(self):
        payload = {"routePlan": [None, {"swapInfo": {}}, {"swapInfo": {"label": "X"}}]}
        assert _route_labels(payload) == ("X",)


class StubResponse:
    def __init__(self, status: int, payload: object) -> None:
        self.status = status
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, content_type=None):
        return self._payload

    async def text(self):
        return json.dumps(self._payload)


class StubSession:
    """Replays scripted GET/POST responses."""

    def __init__(self, gets: list, posts: list | None = None) -> None:
        self._gets = list(gets)
        self._posts = list(posts or [])
        self.get_urls: list[str] = []
        self.get_params: list[dict] = []

    def get(self, url, params=None):
        self.get_urls.append(url)
        self.get_params.append(params or {})
        item = self._gets.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def post(self, url, json=None):
        return self._posts.pop(0)

    async def close(self):
        return None


def with_session(client: JupiterClient, session: StubSession, factory):
    async def main():
        client._session = session
        return await factory()

    return asyncio.run(main())


class TestDecimals:
    def test_known_mints_are_preseeded(self):
        """USDC and SOL never need a lookup."""
        client = JupiterClient()
        session = StubSession([])
        assert with_session(client, session, lambda: client.decimals(USDC_MINT)) == 6
        assert session.get_urls == []

    def test_token_search_result_is_cached(self):
        client = JupiterClient(rate_per_second=1_000.0)
        session = StubSession(
            [StubResponse(200, [{"id": "Mint1", "decimals": 8, "symbol": "X"}])]
        )
        first = with_session(client, session, lambda: client.decimals("Mint1"))
        second = with_session(client, session, lambda: client.decimals("Mint1"))
        assert first == second == 8
        assert len(session.get_urls) == 1

    def test_matches_by_address_field_too(self):
        client = JupiterClient(rate_per_second=1_000.0)
        session = StubSession(
            [StubResponse(200, [{"address": "Mint2", "decimals": 5}])]
        )
        assert with_session(client, session, lambda: client.decimals("Mint2")) == 5

    def test_falls_back_to_the_first_entry(self):
        """Search may return the token without echoing the queried id."""
        client = JupiterClient(rate_per_second=1_000.0)
        session = StubSession([StubResponse(200, [{"decimals": 4}])])
        assert with_session(client, session, lambda: client.decimals("Mint3")) == 4

    def test_unknown_token_without_chain_fallback_is_none(self):
        client = JupiterClient(rate_per_second=1_000.0)
        session = StubSession(
            [StubResponse(200, [])], posts=[StubResponse(200, {"result": None})]
        )
        assert with_session(client, session, lambda: client.decimals("Mint4")) is None

    def test_chain_fallback_supplies_decimals(self):
        """A token Jupiter has not indexed is still readable from the mint."""
        client = JupiterClient(rate_per_second=1_000.0)
        session = StubSession(
            [StubResponse(200, [])],
            posts=[StubResponse(200, {"result": {"value": {"decimals": 7}}})],
        )
        assert with_session(client, session, lambda: client.decimals("Mint5")) == 7


class TestQuoteFetching:
    def _client(self) -> JupiterClient:
        client = JupiterClient(rate_per_second=1_000.0)
        client._decimals["TokenMint"] = 9
        return client

    def test_parses_a_quote(self):
        client = self._client()
        session = StubSession(
            [
                StubResponse(
                    200,
                    {
                        "inAmount": str(10**9),
                        "outAmount": str(102 * 10**6),
                        "priceImpactPct": "0.0001",
                        "contextSlot": 12345,
                        "routePlan": [{"swapInfo": {"label": "Orca"}}],
                    },
                )
            ]
        )
        quote = with_session(
            client, session, lambda: client.quote("TokenMint", USDC_MINT, 10**9)
        )
        assert quote is not None
        assert quote.executable_price == pytest.approx(102.0)
        assert quote.context_slot == 12345
        assert quote.route_labels == ("Orca",)

    def test_sends_the_requested_amount(self):
        client = self._client()
        session = StubSession(
            [StubResponse(200, {"inAmount": "1", "outAmount": "1"})]
        )
        with_session(
            client, session, lambda: client.quote("TokenMint", USDC_MINT, 4242)
        )
        assert session.get_params[0]["amount"] == "4242"

    @pytest.mark.parametrize("amount", [0, -5])
    def test_non_positive_amount_returns_none(self, amount):
        client = self._client()
        assert (
            with_session(
                client, StubSession([]),
                lambda: client.quote("TokenMint", USDC_MINT, amount),
            )
            is None
        )

    def test_zero_output_returns_none(self):
        client = self._client()
        session = StubSession([StubResponse(200, {"inAmount": "1", "outAmount": "0"})])
        assert (
            with_session(
                client, session, lambda: client.quote("TokenMint", USDC_MINT, 10**9)
            )
            is None
        )

    def test_malformed_payload_returns_none(self):
        client = self._client()
        session = StubSession([StubResponse(200, {"nonsense": True})])
        assert (
            with_session(
                client, session, lambda: client.quote("TokenMint", USDC_MINT, 10**9)
            )
            is None
        )

    def test_unknown_decimals_returns_none(self):
        """Raw amounts are meaningless without decimals."""
        client = JupiterClient(rate_per_second=1_000.0)
        session = StubSession(
            [StubResponse(200, [])], posts=[StubResponse(200, {"result": None})]
        )
        assert (
            with_session(
                client, session, lambda: client.quote("Unknown", USDC_MINT, 10**9)
            )
            is None
        )

    def test_http_error_raises_and_is_swallowed_by_quote(self):
        client = self._client()
        session = StubSession([StubResponse(500, {"error": "boom"})])
        assert (
            with_session(
                client, session, lambda: client.quote("TokenMint", USDC_MINT, 10**9)
            )
            is None
        )

    def test_price_in_usdc_sizes_from_the_hint(self):
        """A $250 request on a $2 token should ask for ~125 tokens."""
        client = self._client()
        session = StubSession(
            [StubResponse(200, {"inAmount": "1", "outAmount": "1"})]
        )
        with_session(
            client,
            session,
            lambda: client.price_in_usdc("TokenMint", 250.0, 2.0),
        )
        assert int(session.get_params[0]["amount"]) == 125 * 10**9

    @pytest.mark.parametrize(
        "notional,hint", [(0.0, 2.0), (250.0, 0.0), (-1.0, 2.0)]
    )
    def test_price_in_usdc_rejects_degenerate_inputs(self, notional, hint):
        client = self._client()
        assert (
            with_session(
                client, StubSession([]),
                lambda: client.price_in_usdc("TokenMint", notional, hint),
            )
            is None
        )

    def test_use_without_context_manager_is_an_error(self):
        client = JupiterClient()
        with pytest.raises(RuntimeError, match="async context manager"):
            asyncio.run(client._get("http://x"))


class TestThrottle:
    def test_requests_are_spaced_out(self):
        async def main():
            client = JupiterClient(rate_per_second=20.0)
            import time as _time

            started = _time.monotonic()
            for _ in range(4)         :
                await client._throttle()
            return _time.monotonic() - started

        # Three gaps at 20/s is ~0.15s; allow scheduling slack.
        assert asyncio.run(main()) >= 0.1


def make_target(**overrides) -> Target:
    defaults = dict(
        token="TKN", cex_symbol="TKN-USDT", chain="solana", dex="raydium",
        pool_address="0xPOOL", pair_label="TKN/USDC",
        reserve_source="reported", labels=(), liquidity_usd=1_000_000.0,
        base_address="TokenMint", quote_address=USDC_MINT,
    )
    defaults.update(overrides)
    return Target(**defaults)


class FeedRecord:
    def __init__(
        self,
        price_usd: float,
        base_address: str = "TokenMint",
        price_native: float | None = None,
        quote_symbol: str = "USDC",
    ) -> None:
        self.price_usd = price_usd
        self.price_native = price_usd if price_native is None else price_native
        self.base_address = base_address
        self.quote_address = USDC_MINT
        self.base_symbol = "TKN"
        self.quote_symbol = quote_symbol


class TestFeedPrecision:
    """The feed's coarser field would bury the signal it is measuring."""

    def test_stable_quoted_pool_uses_the_native_price(self):
        """priceUsd='1.61' vs priceNative='1.6115' -- take the precise one."""
        feed = FeedRecord(price_usd=1.61, price_native=1.6115, quote_symbol="USDC")
        value, field = Sampler.feed_price_usd(feed)
        assert value == pytest.approx(1.6115)
        assert field == "price_native"

    def test_volatile_quoted_pool_falls_back_to_price_usd(self):
        """A SOL-quoted native price would need a second, error-prone price."""
        feed = FeedRecord(price_usd=0.1441, price_native=0.00141, quote_symbol="SOL")
        value, field = Sampler.feed_price_usd(feed)
        assert value == pytest.approx(0.1441)
        assert field == "price_usd"

    def test_wrapped_stable_is_recognised(self):
        feed = FeedRecord(price_usd=1.0, price_native=1.00002, quote_symbol="usdt")
        assert Sampler.feed_price_usd(feed)[1] == "price_native"

    def test_missing_native_price_falls_back(self):
        feed = FeedRecord(price_usd=2.0, price_native=0.0, quote_symbol="USDC")
        assert Sampler.feed_price_usd(feed)[1] == "price_usd"


class TestSolanaRecord:
    def _sampler(self, tmp_path, notional: float = 250.0) -> Sampler:
        return Sampler(
            targets=[make_target()], dex=None, jupiter=None, kucoin=None,
            output=tmp_path / "s.jsonl", notional_usd=notional,
        )

    def test_divergence_compares_feed_against_jupiter_spot(self, tmp_path):
        """The divergence column must isolate staleness, not impact."""
        sampler = self._sampler(tmp_path)
        quote = make_quote(in_amount=1.0, out_amount=99.0, price_impact=0.01)
        record = sampler._build_record(
            make_target(), FeedRecord(100.0), quote,
            {"TKN-USDT": {"buy": "101", "sell": "101.1"}}, 1000, 0.0,
        )
        # Jupiter spot is 100.0; the feed says 100.0, so no staleness.
        assert record["divergence_bps"] == pytest.approx(0.0, abs=1e-6)
        assert record["jup_executable_price_usd"] == pytest.approx(99.0)
        assert record["price_impact_bps"] == pytest.approx(100.0)

    def test_edge_is_computed_on_the_executable_price(self, tmp_path):
        """Edge survival must answer 'would this have worked', at size."""
        sampler = self._sampler(tmp_path)
        quote = make_quote(in_amount=1.0, out_amount=99.0, price_impact=0.0)
        record = sampler._build_record(
            make_target(), FeedRecord(100.0), quote,
            {"TKN-USDT": {"buy": "101", "sell": "101.1"}}, 1000, 0.0,
        )
        # Feed at 100 vs bid 101 is ~100 bps; executable at 99 is ~202 bps.
        assert record["edge_feed_bps"] == pytest.approx(100.0, rel=1e-2)
        assert record["edge_rpc_bps"] == pytest.approx(202.0, rel=1e-2)

    def test_slot_lag_is_clamped_at_zero(self, tmp_path):
        """A quote fresher than the reference read is not negative lag."""
        sampler = self._sampler(tmp_path)
        quote = make_quote(context_slot=1100)
        record = sampler._build_record(
            make_target(), FeedRecord(100.0), quote, {}, 1000, 0.0
        )
        assert record["slot_lag"] == 0

    def test_slot_lag_converts_to_seconds(self, tmp_path):
        sampler = self._sampler(tmp_path)
        quote = make_quote(context_slot=900)
        record = sampler._build_record(
            make_target(), FeedRecord(100.0), quote, {}, 1000, 0.0
        )
        assert record["slot_lag"] == 100
        assert record["quote_age_seconds"] == pytest.approx(100 * SOLANA_SLOT_SECONDS)

    def test_missing_feed_record_yields_nothing(self, tmp_path):
        sampler = self._sampler(tmp_path)
        assert (
            sampler._build_record(
                make_target(), None, make_quote(), {}, 1000, 0.0
            )
            is None
        )

    def test_zero_feed_price_yields_nothing(self, tmp_path):
        sampler = self._sampler(tmp_path)
        assert (
            sampler._build_record(
                make_target(), FeedRecord(0.0), make_quote(), {}, 1000, 0.0
            )
            is None
        )

    def test_record_is_schema_compatible_with_the_evm_analyser(self, tmp_path):
        """Reusing the analyser depends on these exact field names."""
        sampler = self._sampler(tmp_path)
        record = sampler._build_record(
            make_target(), FeedRecord(100.0), make_quote(),
            {"TKN-USDT": {"buy": "101", "sell": "101.1"}}, 1000, 0.0,
        )
        for field in (
            "t", "token", "chain", "dex", "pair", "kind", "reserve_source",
            "liquidity_usd", "feed_price_native", "rpc_price_native",
            "divergence_bps", "edge_feed_bps", "edge_rpc_bps",
        ):
            assert field in record, field

    def test_records_the_route_for_interpretation(self, tmp_path):
        """A routed quote may price a different pool than the feed named."""
        sampler = self._sampler(tmp_path)
        quote = make_quote(routes=("Meteora DLMM", "AlphaQ"))
        record = sampler._build_record(
            make_target(), FeedRecord(100.0), quote, {}, 1000, 0.0
        )
        assert record["route"] == ["Meteora DLMM", "AlphaQ"]


class TestRateLimitCooldown:
    """A 429 must pause the client, not retry into the same wall."""

    def test_cooldown_pushes_the_next_allowed_request_out(self):
        async def main():
            from scripts.jupiter import RATE_LIMIT_COOLDOWN_SECONDS

            client = JupiterClient(rate_per_second=1_000.0)
            loop = asyncio.get_running_loop()
            before = loop.time()
            await client._cool_down()
            assert client.rate_limited_count == 1
            assert client._next_allowed >= before + RATE_LIMIT_COOLDOWN_SECONDS - 0.1

        asyncio.run(main())

    def test_default_rate_is_conservative(self):
        """The free tier died at ~10 requests per 12s; stay well under."""
        assert JupiterClient().rate <= 1.0


class TestQuoteDeduplication:
    def test_one_quote_serves_every_pool_of_a_token(self, tmp_path):
        """Pools of one token get the identical routed price."""

        class StubJupiter:
            def __init__(self):
                self.quotes = 0

            async def price_in_usdc(self, mint, notional, hint):
                self.quotes += 1
                return make_quote(in_amount=1.0, out_amount=100.0)

            async def current_slot(self):
                return 1000

        class StubDex:
            async def refresh_pairs(self, chain, addresses):
                return {
                    addr.lower(): FeedRecord(100.0, base_address="SameMint")
                    for addr in addresses
                }

        class StubKuCoin:
            async def fetch_tickers(self):
                return {"TKN-USDT": {"buy": "101", "sell": "101.1"}}

        targets = []
        for index in range(3):
            target = make_target(pool_address=f"0xPOOL{index}")
            target.liquidity_usd = 1_000.0 * (index + 1)
            targets.append(target)

        jupiter = StubJupiter()
        sampler = Sampler(
            targets=targets, dex=StubDex(), jupiter=jupiter,
            kucoin=StubKuCoin(), output=tmp_path / "s.jsonl",
            notional_usd=250.0,
        )
        written = asyncio.run(sampler.tick())
        sampler.close()

        assert written == 3, "every pool should still get a record"
        assert jupiter.quotes == 1, "but only one quote should be spent"
        rows = [
            json.loads(line)
            for line in (tmp_path / "s.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        assert all(row["pools_sharing_quote"] == 3 for row in rows)
        assert len({row["rpc_price_native"] for row in rows}) == 1


class TestToFloat:
    @pytest.mark.parametrize(
        "value,expected",
        [("1.5", 1.5), (2, 2.0), (None, 0.0), ("", 0.0), ("abc", 0.0), ({}, 0.0)],
    )
    def test_coerces_safely(self, value, expected):
        assert _to_float(value) == pytest.approx(expected)
