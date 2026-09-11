"""Tests for the HTTP layer and the exchange clients' parsing paths."""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from arbsim.exchanges.dexscreener import DexScreenerClient
from arbsim.exchanges.http import DiskCache, HttpClient, HttpError, RateLimiter
from arbsim.exchanges.kucoin import KuCoinClient, apply_tickers, _to_float

from .factories import dexscreener_record, make_symbol


class TestRateLimiter:
    def test_burst_is_served_immediately(self):
        async def main():
            limiter = RateLimiter(rate_per_second=100.0, burst=5.0)
            started = time.monotonic()
            for _ in range(5):
                await limiter.acquire()
            return time.monotonic() - started

        assert asyncio.run(main()) < 0.05

    def test_sustained_rate_is_throttled(self):
        async def main():
            limiter = RateLimiter(rate_per_second=20.0, burst=1.0)
            started = time.monotonic()
            for _ in range(5):
                await limiter.acquire()
            return time.monotonic() - started

        # Four refills at 20/s is ~0.2s; allow generous slack for scheduling.
        assert asyncio.run(main()) >= 0.15

    def test_rejects_a_non_positive_rate(self):
        with pytest.raises(ValueError):
            RateLimiter(0.0)


class TestDiskCache:
    def test_round_trips_a_value(self, tmp_path):
        cache = DiskCache(tmp_path, ttl_seconds=60)
        cache.set("key", {"a": 1})
        assert cache.get("key") == {"a": 1}

    def test_missing_key_returns_none(self, tmp_path):
        assert DiskCache(tmp_path, 60).get("nope") is None

    def test_expired_entry_is_ignored(self, tmp_path):
        cache = DiskCache(tmp_path, ttl_seconds=0.01)
        cache.set("key", {"a": 1})
        time.sleep(0.05)
        assert cache.get("key") is None

    def test_zero_ttl_disables_expiry_check(self, tmp_path):
        cache = DiskCache(tmp_path, ttl_seconds=0)
        cache.set("key", 5)
        assert cache.get("key") == 5

    def test_corrupt_entry_is_treated_as_a_miss(self, tmp_path):
        cache = DiskCache(tmp_path, 60)
        cache.set("key", {"a": 1})
        cache._path_for("key").write_text("{not json", encoding="utf-8")
        assert cache.get("key") is None

    def test_unserialisable_value_does_not_raise(self, tmp_path):
        DiskCache(tmp_path, 60).set("key", object())

    def test_distinct_keys_do_not_collide(self, tmp_path):
        cache = DiskCache(tmp_path, 60)
        cache.set("a", 1)
        cache.set("b", 2)
        assert (cache.get("a"), cache.get("b")) == (1, 2)


class FakeResponse:
    def __init__(self, status: int, payload, headers: dict | None = None) -> None:
        self.status = status
        self._payload = payload
        self.headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, content_type=None):
        return self._payload

    async def text(self):
        return json.dumps(self._payload)


class FakeSession:
    """Replays a scripted sequence of responses."""

    def __init__(self, responses: list) -> None:
        self._responses = list(responses)
        self.calls: list[str] = []

    def get(self, url, params=None):
        self.calls.append(url)
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self):
        return None


def run_with_session(client: HttpClient, session: FakeSession, coro_factory):
    async def main():
        client._session = session
        return await coro_factory()

    return asyncio.run(main())


class TestHttpClient:
    def test_returns_decoded_json(self):
        client = HttpClient(rate_per_second=1_000.0)
        session = FakeSession([FakeResponse(200, {"ok": True})])
        result = run_with_session(
            client, session, lambda: client.get_json("http://x")
        )
        assert result == {"ok": True}
        assert client.request_count == 1

    def test_client_errors_are_not_retried(self):
        """A 404 for a per-token lookup is an outcome, not a transient fault."""
        client = HttpClient(rate_per_second=1_000.0, max_retries=3)
        session = FakeSession([FakeResponse(404, {"error": "nope"})])
        with pytest.raises(HttpError):
            run_with_session(client, session, lambda: client.get_json("http://x"))
        assert len(session.calls) == 1

    def test_server_errors_are_retried_then_raise(self):
        client = HttpClient(rate_per_second=1_000.0, max_retries=2)
        session = FakeSession([FakeResponse(500, {}) for _ in range(3)])
        with pytest.raises(HttpError):
            run_with_session(client, session, lambda: client.get_json("http://x"))
        assert len(session.calls) == 3

    def test_retry_recovers_after_a_transient_failure(self):
        client = HttpClient(rate_per_second=1_000.0, max_retries=2)
        session = FakeSession([FakeResponse(500, {}), FakeResponse(200, {"ok": 1})])
        result = run_with_session(
            client, session, lambda: client.get_json("http://x")
        )
        assert result == {"ok": 1}

    def test_rate_limit_response_sleeps_then_retries(self):
        client = HttpClient(rate_per_second=1_000.0, max_retries=2)
        session = FakeSession(
            [
                FakeResponse(429, {}, headers={"Retry-After": "0"}),
                FakeResponse(200, {"ok": 1}),
            ]
        )
        result = run_with_session(
            client, session, lambda: client.get_json("http://x")
        )
        assert result == {"ok": 1}

    def test_safe_variant_swallows_errors(self):
        """One failing token must not abort a fan-out of hundreds."""
        client = HttpClient(rate_per_second=1_000.0, max_retries=0)
        session = FakeSession([FakeResponse(404, {})])
        result = run_with_session(
            client,
            session,
            lambda: client.get_json_safe("http://x", default=[]),
        )
        assert result == []

    def test_cache_prevents_a_second_request(self, tmp_path):
        cache = DiskCache(tmp_path, 60)
        client = HttpClient(rate_per_second=1_000.0, cache=cache)
        session = FakeSession([FakeResponse(200, {"v": 1})])
        first = run_with_session(
            client, session, lambda: client.get_json("http://x", use_cache=True)
        )
        second = run_with_session(
            client, session, lambda: client.get_json("http://x", use_cache=True)
        )
        assert first == second == {"v": 1}
        assert len(session.calls) == 1

    def test_use_without_context_manager_is_an_error(self):
        client = HttpClient(rate_per_second=1_000.0)
        with pytest.raises(RuntimeError, match="async context manager"):
            asyncio.run(client.get_json("http://x"))


class StubHttp:
    """Returns a fixed payload for any request."""

    def __init__(self, payload) -> None:
        self.payload = payload
        self.urls: list[str] = []

    async def get_json(self, url, use_cache=False, params=None):
        self.urls.append(url)
        return self.payload

    async def get_json_safe(self, url, use_cache=False, params=None, default=None):
        self.urls.append(url)
        return self.payload if self.payload is not None else default


class TestKuCoinClient:
    def test_parses_symbols(self):
        payload = {
            "data": [
                {
                    "symbol": "TKN-USDT",
                    "baseCurrency": "TKN",
                    "quoteCurrency": "USDT",
                    "minFunds": "0.1",
                    "baseMinSize": "0.01",
                    "priceIncrement": "0.0001",
                    "baseIncrement": "0.01",
                    "enableTrading": True,
                }
            ]
        }
        client = KuCoinClient(StubHttp(payload))
        symbols = asyncio.run(client.fetch_symbols())
        assert symbols["TKN-USDT"].base == "TKN"
        assert symbols["TKN-USDT"].enabled

    def test_parses_currencies_with_contract_addresses(self):
        """The address is what makes CEX/DEX identity matching exact."""
        payload = {
            "data": [
                {
                    "currency": "TKN",
                    "fullName": "Token",
                    "chains": [
                        {
                            "chainId": "base",
                            "contractAddress": "0xABC",
                            "withdrawalMinFee": "0.5",
                            "isWithdrawEnabled": True,
                            "isDepositEnabled": True,
                            "withdrawalMinSize": "1",
                        }
                    ],
                }
            ]
        }
        currencies = asyncio.run(KuCoinClient(StubHttp(payload)).fetch_currencies())
        token = currencies["TKN"].tokens["base"]
        assert token.address == "0xABC"
        assert token.withdrawal_fee == pytest.approx(0.5)
        assert token.key == "base:0xabc"

    def test_chains_without_an_id_are_skipped(self):
        payload = {
            "data": [
                {"currency": "TKN", "chains": [{"contractAddress": "0xABC"}]}
            ]
        }
        currencies = asyncio.run(KuCoinClient(StubHttp(payload)).fetch_currencies())
        assert currencies["TKN"].tokens == {}

    def test_orderbook_is_parsed(self):
        payload = {
            "code": "200000",
            "data": {
                "time": 1,
                "bids": [["1.99", "100"]],
                "asks": [["2.01", "100"]],
            },
        }
        book = asyncio.run(
            KuCoinClient(StubHttp(payload)).fetch_orderbook("TKN-USDT")
        )
        assert book.is_valid
        assert book.best_bid == pytest.approx(1.99)

    def test_orderbook_error_response_returns_none(self):
        payload = {"code": "400100", "data": None}
        assert (
            asyncio.run(KuCoinClient(StubHttp(payload)).fetch_orderbook("X-USDT"))
            is None
        )

    def test_empty_orderbook_returns_none(self):
        payload = {"code": "200000", "data": {"bids": [], "asks": []}}
        assert (
            asyncio.run(KuCoinClient(StubHttp(payload)).fetch_orderbook("X-USDT"))
            is None
        )

    def test_depth_selects_the_endpoint(self):
        http = StubHttp({"code": "200000", "data": {"bids": [["1", "1"]], "asks": [["2", "1"]]}})
        asyncio.run(KuCoinClient(http).fetch_orderbook("X-USDT", depth=20))
        assert "level2_20" in http.urls[0]
        asyncio.run(KuCoinClient(http).fetch_orderbook("X-USDT", depth=100))
        assert "level2_100" in http.urls[1]

    def test_fetch_orderbooks_drops_failures(self):
        class Flaky(StubHttp):
            async def get_json_safe(self, url, **kwargs):
                if "BAD" in str(kwargs.get("params", {})):
                    return None
                return self.payload

        payload = {
            "code": "200000",
            "data": {"bids": [["1.99", "100"]], "asks": [["2.01", "100"]]},
        }
        client = KuCoinClient(Flaky(payload))
        books = asyncio.run(client.fetch_orderbooks(["GOOD-USDT", "BAD-USDT"]))
        assert "GOOD-USDT" in books
        assert "BAD-USDT" not in books

    def test_empty_symbol_list_short_circuits(self):
        assert asyncio.run(KuCoinClient(StubHttp(None)).fetch_orderbooks([])) == {}


class TestApplyTickers:
    def test_merges_ticker_data(self):
        symbols = {"TKN-USDT": make_symbol(last_price=0.0, best_bid=0.0)}
        tickers = {
            "TKN-USDT": {
                "last": "2.0",
                "buy": "1.99",
                "sell": "2.01",
                "volValue": "123456",
            }
        }
        merged = apply_tickers(symbols, tickers)["TKN-USDT"]
        assert merged.last_price == pytest.approx(2.0)
        assert merged.volume_24h_usd == pytest.approx(123_456.0)
        assert merged.mid_price == pytest.approx(2.0)

    def test_symbols_without_tickers_are_preserved(self):
        symbols = {"TKN-USDT": make_symbol()}
        assert apply_tickers(symbols, {})["TKN-USDT"] is symbols["TKN-USDT"]


class TestToFloat:
    @pytest.mark.parametrize(
        "value,expected",
        [("1.5", 1.5), (2, 2.0), (None, 0.0), ("", 0.0), ("abc", 0.0), ([], 0.0)],
    )
    def test_coerces_safely(self, value, expected):
        assert _to_float(value) == pytest.approx(expected)


class TestDexScreenerFetch:
    def test_token_pools_are_parsed(self):
        client = DexScreenerClient(StubHttp([dexscreener_record()]))
        pools = asyncio.run(client.fetch_token_pools("ethereum", "0xbase"))
        assert len(pools) == 1
        assert pools[0].base_symbol == "TKN"

    def test_non_list_payload_is_ignored(self):
        client = DexScreenerClient(StubHttp({"unexpected": True}))
        assert asyncio.run(client.fetch_token_pools("ethereum", "0xbase")) == []

    def test_fetch_many_maps_results_to_requests(self):
        client = DexScreenerClient(StubHttp([dexscreener_record()]))
        results = asyncio.run(
            client.fetch_token_pools_many(
                [("ethereum", "0xa"), ("base", "0xb")]
            )
        )
        assert set(results) == {("ethereum", "0xa"), ("base", "0xb")}

    def test_fetch_many_with_no_requests(self):
        client = DexScreenerClient(StubHttp([]))
        assert asyncio.run(client.fetch_token_pools_many([])) == {}

    def test_refresh_pairs_handles_a_dict_payload(self):
        client = DexScreenerClient(StubHttp({"pairs": dexscreener_record()}))
        refreshed = asyncio.run(client.refresh_pairs("ethereum", ["0xPAIR"]))
        assert "0xpair" in refreshed

    def test_refresh_pairs_batches_requests(self):
        http = StubHttp({"pairs": []})
        client = DexScreenerClient(http)
        asyncio.run(client.refresh_pairs("ethereum", [f"0x{i}" for i in range(75)]))
        assert len(http.urls) == 3

    def test_refresh_pools_groups_by_chain(self):
        from .factories import make_pool

        http = StubHttp({"pairs": []})
        client = DexScreenerClient(http)
        pools = [make_pool(chain_id="base"), make_pool(chain_id="bsc")]
        asyncio.run(client.refresh_pools(pools))
        assert len(http.urls) == 2
