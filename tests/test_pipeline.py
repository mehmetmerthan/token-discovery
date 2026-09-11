"""End-to-end tests of the discovery pipeline, with stubbed feeds."""

from __future__ import annotations

import asyncio

import pytest

from arbsim.config import Config
from arbsim.core.models import Strategy
from arbsim.discovery.discover import (
    DiscoveryPipeline,
    _counterparty_is_listed,
    _listed_addresses,
)
from arbsim.selftest import run_selftest

from .factories import make_pool


class StubKuCoinReference:
    """Serves a small, fully specified KuCoin universe."""

    def __init__(self, symbols: dict, tickers: dict, currencies: dict) -> None:
        self._symbols = symbols
        self._tickers = tickers
        self._currencies = currencies

    async def fetch_symbols(self, use_cache=True):
        return self._symbols

    async def fetch_tickers(self):
        return self._tickers

    async def fetch_currencies(self, use_cache=True):
        return self._currencies


class StubDexScreenerFeed:
    def __init__(self, pools_by_lookup: dict) -> None:
        self._pools = pools_by_lookup
        self.requested: list[tuple[str, str]] = []

    async def fetch_token_pools_many(self, requests):
        requests = list(requests)
        self.requested.extend(requests)
        return {key: self._pools.get(key, []) for key in requests}


def build_reference(extra_symbols=None, extra_currencies=None):
    from arbsim.core.models import CexSymbol
    from arbsim.exchanges.kucoin import CurrencyChains

    from .factories import make_chain_token

    symbols = {
        "TKN-USDT": CexSymbol(
            symbol="TKN-USDT", base="TKN", quote="USDT", enabled=True
        ),
        "ETH-USDT": CexSymbol(
            symbol="ETH-USDT", base="ETH", quote="USDT", enabled=True
        ),
    }
    symbols.update(extra_symbols or {})
    tickers = {
        "TKN-USDT": {"last": "2.0", "buy": "1.999", "sell": "2.001", "volValue": "5000000"},
        "ETH-USDT": {"last": "3000", "buy": "2999", "sell": "3001", "volValue": "90000000"},
    }
    currencies = {
        "TKN": CurrencyChains(
            "TKN", "Token", {"base": make_chain_token(symbol="TKN", address="0xtkn")}
        ),
        "ETH": CurrencyChains(
            "ETH", "Ether", {"base": make_chain_token(symbol="ETH", address="0xweth")}
        ),
    }
    currencies.update(extra_currencies or {})
    return symbols, tickers, currencies


def run_pipeline(pools_by_lookup, config=None):
    symbols, tickers, currencies = build_reference()
    config = config or Config()
    config.filters.min_cex_volume_24h_usd = 1_000.0
    config.filters.min_pool_liquidity_usd = 100_000.0
    config.filters.min_pool_volume_24h_usd = 1_000.0
    pipeline = DiscoveryPipeline(
        StubKuCoinReference(symbols, tickers, currencies),
        StubDexScreenerFeed(pools_by_lookup),
        config,
    )
    return asyncio.run(pipeline.run())


class TestDiscoveryPipeline:
    def test_builds_a_two_point_route_from_a_stable_pool(self):
        pool = make_pool(
            base_symbol="TKN",
            base_address="0xtkn",
            quote_symbol="USDT",
            quote_address="0xusdt",
            price_native=2.0,
            price_usd=2.0,
        )
        result = run_pipeline({("base", "0xtkn"): [pool]})
        assert len(result.routes) == 1
        assert result.routes[0].strategy is Strategy.TWO_POINT
        assert result.routes[0].token_symbol == "TKN"

    def test_builds_a_triangular_route_from_a_weth_pool(self):
        pool = make_pool(
            base_symbol="TKN",
            base_address="0xtkn",
            quote_symbol="WETH",
            quote_address="0xweth",
            price_native=2.0 / 3_000.0,
            price_usd=2.0,
            reserve_base=1_000_000.0,
        )
        result = run_pipeline({("base", "0xtkn"): [pool]})
        assert result.routes[0].strategy is Strategy.TRIANGULAR
        assert result.routes[0].bridge_symbol == "ETH-USDT"

    def test_pool_with_a_divergent_price_is_rejected(self):
        pool = make_pool(
            base_address="0xtkn", quote_symbol="USDT", price_usd=99.0
        )
        result = run_pipeline({("base", "0xtkn"): [pool]})
        assert result.routes == []
        assert result.pool_stats.get("price_divergence") == 1

    def test_a_pool_reached_from_both_tokens_is_kept_once(self):
        """The same pool must not be counted twice under two tickers."""
        pool = make_pool(
            base_symbol="TKN",
            base_address="0xtkn",
            quote_symbol="WETH",
            quote_address="0xweth",
            price_native=2.0 / 3_000.0,
            price_usd=2.0,
            reserve_base=1_000_000.0,
        )
        result = run_pipeline(
            {("base", "0xtkn"): [pool], ("base", "0xweth"): [pool]}
        )
        assert len(result.routes) == 1

    def test_funnel_reports_the_full_pipeline(self):
        pool = make_pool(base_address="0xtkn", quote_symbol="USDT")
        funnel = run_pipeline({("base", "0xtkn"): [pool]}).funnel()
        assert funnel["markets_usdt"] == 2
        assert funnel["pools_seen"] >= 1
        assert funnel["routes"] == 1
        assert funnel["routes_two_point"] == 1
        assert funnel["tokens_routed"] == 1

    def test_no_pools_yields_no_routes(self):
        result = run_pipeline({})
        assert result.routes == []
        assert result.tokens == []

    def test_max_routes_is_enforced(self):
        pools = []
        for index in range(10):
            pool = make_pool(
                base_address="0xtkn",
                quote_symbol="USDT",
                liquidity_usd=1_000_000.0 * (index + 1),
            )
            pool.pair_address = f"0xpair{index}"
            pools.append(pool)
        config = Config()
        config.filters.max_routes = 3
        config.filters.max_pools_per_token = 10
        result = run_pipeline({("base", "0xtkn"): pools}, config)
        assert len(result.routes) == 3

    def test_max_pools_per_token_caps_the_polling_budget(self):
        pools = []
        for index in range(10):
            pool = make_pool(
                base_address="0xtkn",
                quote_symbol="USDT",
                liquidity_usd=1_000_000.0 * (index + 1),
            )
            pool.pair_address = f"0xpair{index}"
            pools.append(pool)
        config = Config()
        config.filters.max_pools_per_token = 2
        result = run_pipeline({("base", "0xtkn"): pools}, config)
        assert len(result.routes) == 2

    def test_pools_on_the_wrong_chain_are_ignored(self):
        pool = make_pool(
            base_address="0xtkn", quote_symbol="USDT", chain_id="solana"
        )
        assert run_pipeline({("base", "0xtkn"): [pool]}).routes == []

    def test_lookups_are_deduplicated(self):
        symbols, tickers, currencies = build_reference()
        feed = StubDexScreenerFeed({})
        config = Config()
        config.filters.min_cex_volume_24h_usd = 1_000.0
        pipeline = DiscoveryPipeline(
            StubKuCoinReference(symbols, tickers, currencies), feed, config
        )
        asyncio.run(pipeline.run())
        assert len(feed.requested) == len(set(feed.requested))


class TestStablecoinOrientation:
    def test_listed_addresses_are_collected(self):
        from arbsim.discovery.universe import build_universe
        from arbsim.exchanges.kucoin import apply_tickers

        symbols, tickers, currencies = build_reference()
        universe = build_universe(
            apply_tickers(symbols, tickers), currencies, Config()
        )
        addresses = _listed_addresses(universe)
        assert "base:0xtkn" in addresses
        assert "base:0xweth" in addresses

    def test_counterparty_detection(self):
        pool = make_pool(chain_id="base", quote_address="0xWETH")
        assert _counterparty_is_listed(pool, {"base:0xweth"})
        assert not _counterparty_is_listed(pool, {"base:0xother"})


class TestSelfTest:
    def test_paper_replication_passes(self):
        """The published worked example must reproduce exactly."""
        assert run_selftest() == 0
