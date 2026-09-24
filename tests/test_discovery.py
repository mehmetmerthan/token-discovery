"""Tests for pool parsing, identity matching, filtering and route building."""

from __future__ import annotations

import pytest

from arbsim.config import CHAIN_ID_MAP, Config, STABLE_SYMBOLS
from arbsim.core.amm import AmmModel, spot_price
from arbsim.core.models import Strategy
from arbsim.discovery.pools import PoolFilter, orient_to_token, rank_pools
from arbsim.discovery.routes import (
    build_routes,
    deduplicate_routes,
    normalise_quote_symbol,
)
from arbsim.discovery.universe import build_universe, map_chain
from arbsim.exchanges.dexscreener import DexScreenerClient, _reconcile_reserves
from arbsim.exchanges.kucoin import CurrencyChains

from .factories import (
    dexscreener_record,
    make_chain_token,
    make_pool,
    make_route,
    make_symbol,
)


class TestReserveReconciliation:
    """The single most consequential parsing decision in the system."""

    def test_consistent_reserves_are_kept_as_reported(self):
        result = _reconcile_reserves(
            reserve_base=100.0,
            reserve_quote=200.0,
            price_native=2.0,
            price_usd=2.0,
            liquidity_usd=400.0,
            labels=("v2",),
            concentration_factor=1.0,
        )
        base, quote, model, _, source, error = result
        assert (base, quote) == (100.0, 200.0)
        assert model is AmmModel.CPMM
        assert source == "reported"
        assert error == pytest.approx(0.0)

    def test_mismatched_reserves_are_synthesised_from_tvl(self):
        """A V3-style record whose reserves do not price the pool."""
        result = _reconcile_reserves(
            reserve_base=100.0,
            reserve_quote=200.0,  # implies price 2.0
            price_native=4.0,  # but the pool actually trades at 4.0
            price_usd=4.0,
            liquidity_usd=800.0,
            labels=(),
            concentration_factor=1.0,
        )
        base, quote, model, _, source, error = result
        assert model is AmmModel.CONCENTRATED
        assert source == "synthetic"
        assert error == pytest.approx(0.5)
        # Synthetic reserves must reproduce the true price exactly.
        assert quote / base == pytest.approx(4.0)
        # And must be worth the reported TVL.
        assert base * 4.0 + quote * 1.0 == pytest.approx(800.0)

    def test_unlabelled_concentrated_pool_is_detected_from_data(self):
        """Empty labels must not be taken to mean constant product.

        DexScreener leaves ``labels`` empty for many concentrated pools; the
        50%+ reserve/price disagreement is the only reliable signal.
        """
        result = _reconcile_reserves(
            reserve_base=1.0,
            reserve_quote=33_907.0,
            price_native=76_803.0,
            price_usd=76_803.0,
            liquidity_usd=1_591_898.0,
            labels=(),
            concentration_factor=1.0,
        )
        _, _, model, _, source, _ = result
        assert model is AmmModel.CONCENTRATED
        assert source == "synthetic"

    def test_labelled_v3_is_synthesised_even_when_reserves_look_consistent(self):
        result = _reconcile_reserves(
            reserve_base=100.0,
            reserve_quote=200.0,
            price_native=2.0,
            price_usd=2.0,
            liquidity_usd=400.0,
            labels=("v3",),
            concentration_factor=1.0,
        )
        assert result[2] is AmmModel.CONCENTRATED

    def test_concentration_factor_is_carried_through(self):
        result = _reconcile_reserves(
            reserve_base=100.0,
            reserve_quote=200.0,
            price_native=2.0,
            price_usd=2.0,
            liquidity_usd=400.0,
            labels=("v3",),
            concentration_factor=4.0,
        )
        assert result[3] == pytest.approx(4.0)

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"price_native": 0.0},
            {"price_usd": 0.0},
        ],
    )
    def test_unpriceable_records_are_rejected(self, kwargs):
        args = dict(
            reserve_base=100.0,
            reserve_quote=200.0,
            price_native=2.0,
            price_usd=2.0,
            liquidity_usd=400.0,
            labels=(),
            concentration_factor=1.0,
        )
        args.update(kwargs)
        assert _reconcile_reserves(**args) is None

    def test_mismatched_record_without_tvl_is_rejected(self):
        assert (
            _reconcile_reserves(
                reserve_base=100.0,
                reserve_quote=200.0,
                price_native=4.0,
                price_usd=4.0,
                liquidity_usd=0.0,
                labels=(),
                concentration_factor=1.0,
            )
            is None
        )


class TestParsePair:
    @pytest.fixture
    def client(self) -> DexScreenerClient:
        return DexScreenerClient(http=None)

    def test_parses_a_well_formed_record(self, client):
        pool = client._parse_pair(dexscreener_record())
        assert pool is not None
        assert pool.base_symbol == "TKN"
        assert pool.quote_symbol == "WETH"
        assert pool.chain_id == "ethereum"

    def test_parsed_pool_always_prices_consistently(self, client):
        """Whatever the input, spot_price must match the quoted price."""
        for record in [
            dexscreener_record(),
            dexscreener_record(reserve_base=1.0, reserve_quote=1.0, labels=["v3"]),
            dexscreener_record(reserve_base=5.0, reserve_quote=99.0),
        ]:
            pool = client._parse_pair(record)
            assert pool is not None
            assert spot_price(pool.to_pool()) == pytest.approx(
                pool.price_native, rel=1e-9
            )

    def test_rejects_records_with_no_reserves(self, client):
        record = dexscreener_record()
        record["liquidity"] = {"usd": 100.0}
        assert client._parse_pair(record) is None

    def test_rejects_records_missing_token_addresses(self, client):
        record = dexscreener_record()
        record["baseToken"]["address"] = ""
        assert client._parse_pair(record) is None

    def test_applies_dex_fee_table(self, client):
        record = dexscreener_record(dex_id="pancakeswap", labels=["v2"])
        assert client._parse_pair(record).fee == pytest.approx(0.0025)

    def test_fee_override_takes_precedence(self):
        client = DexScreenerClient(http=None, fee_overrides={"uniswap": 0.0005})
        record = dexscreener_record(dex_id="uniswap")
        assert client._parse_pair(record).fee == pytest.approx(0.0005)

    def test_versioned_fee_override(self):
        client = DexScreenerClient(http=None, fee_overrides={"uniswap:v3": 0.0001})
        record = dexscreener_record(dex_id="uniswap", labels=["v3"])
        assert client._parse_pair(record).fee == pytest.approx(0.0001)

    def test_malformed_record_returns_none_rather_than_raising(self, client):
        assert client._parse_pair({"liquidity": "not-a-dict"}) is None


class TestOrientation:
    def test_pool_already_oriented_is_returned_unchanged(self):
        pool = make_pool(base_address="0xAAA")
        assert orient_to_token(pool, "0xaaa") is pool

    def test_pool_is_inverted_when_token_is_the_quote(self):
        pool = make_pool(
            base_symbol="WETH",
            quote_symbol="TKN",
            base_address="0xweth",
            quote_address="0xtkn",
            price_native=1_000.0,
            price_usd=3_000.0,
            reserve_base=100.0,
            reserve_quote=100_000.0,
        )
        flipped = orient_to_token(pool, "0xtkn")
        assert flipped is not None
        assert flipped.base_symbol == "TKN"
        assert flipped.quote_symbol == "WETH"
        assert flipped.reserve_base == pytest.approx(100_000.0)
        assert flipped.reserve_quote == pytest.approx(100.0)

    def test_inversion_reciprocates_the_native_price(self):
        pool = make_pool(
            base_address="0xa", quote_address="0xb", price_native=1_000.0
        )
        flipped = orient_to_token(pool, "0xb")
        assert flipped.price_native == pytest.approx(1 / 1_000.0)

    def test_inversion_recovers_the_quote_tokens_usd_price(self):
        """PEPE/WETH at 1.323e-9 native and 3.251e-6 USD implies ETH ~2457."""
        pool = make_pool(
            base_symbol="PEPE",
            quote_symbol="WETH",
            base_address="0xpepe",
            quote_address="0xweth",
            price_native=1.323e-9,
            price_usd=3.251e-6,
        )
        flipped = orient_to_token(pool, "0xweth")
        assert flipped.price_usd == pytest.approx(2457.3, rel=1e-3)

    def test_inversion_preserves_price_consistency(self):
        pool = make_pool(
            base_address="0xa",
            quote_address="0xb",
            price_native=2.0,
            reserve_base=1_000.0,
            reserve_quote=2_000.0,
        )
        flipped = orient_to_token(pool, "0xb")
        assert spot_price(flipped.to_pool()) == pytest.approx(flipped.price_native)

    def test_double_inversion_is_the_identity(self):
        pool = make_pool(
            base_address="0xa",
            quote_address="0xb",
            price_native=2.0,
            reserve_base=1_000.0,
            reserve_quote=2_000.0,
        )
        back = orient_to_token(orient_to_token(pool, "0xb"), "0xa")
        assert back.reserve_base == pytest.approx(pool.reserve_base)
        assert back.price_native == pytest.approx(pool.price_native)

    def test_returns_none_when_token_is_absent(self):
        assert orient_to_token(make_pool(), "0xnothere") is None

    def test_returns_none_when_price_is_unusable(self):
        pool = make_pool(base_address="0xa", quote_address="0xb", price_native=0.0)
        assert orient_to_token(pool, "0xb") is None


class TestPoolFilter:
    @pytest.fixture
    def config(self) -> Config:
        config = Config()
        config.filters.min_pool_liquidity_usd = 100_000.0
        config.filters.min_pool_volume_24h_usd = 10_000.0
        config.filters.min_pool_age_days = 14.0
        return config

    def test_accepts_a_healthy_pool(self, config):
        assert PoolFilter(config).accept(make_pool(), "TKN", 2.0)

    def test_rejects_thin_liquidity(self, config):
        pool_filter = PoolFilter(config)
        assert not pool_filter.accept(make_pool(liquidity_usd=1_000.0), "TKN", 2.0)
        assert pool_filter.counts["low_liquidity"] == 1

    def test_rejects_dead_pools(self, config):
        assert not PoolFilter(config).accept(
            make_pool(volume_24h_usd=100.0), "TKN", 2.0
        )

    def test_rejects_freshly_deployed_pools(self, config):
        assert not PoolFilter(config).accept(make_pool(age_days=1.0), "TKN", 2.0)

    def test_rejects_aggregator_churned_pools(self, config):
        """Very high turnover means routed flow re-prices it continuously."""
        config.filters.max_pool_turnover = 5.0
        pool = make_pool(liquidity_usd=1_000_000.0, volume_24h_usd=50_000_000.0)
        assert not PoolFilter(config).accept(pool, "TKN", 2.0)

    def test_rejects_price_divergence_beyond_tolerance(self, config):
        """A 10x price gap is a different asset, not an opportunity."""
        pool_filter = PoolFilter(config)
        assert not pool_filter.accept(make_pool(price_usd=20.0), "TKN", 2.0)
        assert pool_filter.counts["price_divergence"] == 1

    def test_accepts_a_plausible_arbitrage_gap(self, config):
        assert PoolFilter(config).accept(make_pool(price_usd=2.04), "TKN", 2.0)

    def test_excludes_concentrated_pools_when_configured(self, config):
        config.filters.include_concentrated = False
        pool = make_pool(amm_model=AmmModel.CONCENTRATED, labels=("v3",))
        assert not PoolFilter(config).accept(pool, "TKN", 2.0)

    def test_counts_synthetic_depth_acceptances_separately(self, config):
        pool_filter = PoolFilter(config)
        pool = make_pool(
            amm_model=AmmModel.CONCENTRATED, reserve_source="synthetic"
        )
        assert pool_filter.accept(pool, "TKN", 2.0)
        assert pool_filter.counts["accepted_synthetic_depth"] == 1

    def test_rejects_internally_inconsistent_reserves(self, config):
        """Reserves that do not price the pool are unusable."""
        pool = make_pool(price_native=99.0, reserve_base=100.0, reserve_quote=200.0)
        pool_filter = PoolFilter(config)
        assert not pool_filter.accept(pool, "TKN", 2.0)
        assert pool_filter.counts["unreconciled_reserves"] == 1

    def test_summary_is_sorted_by_frequency(self, config):
        pool_filter = PoolFilter(config)
        for _ in range(3):
            pool_filter.accept(make_pool(liquidity_usd=1.0), "TKN", 2.0)
        pool_filter.accept(make_pool(volume_24h_usd=1.0), "TKN", 2.0)
        assert list(pool_filter.summary())[0] == "low_liquidity"


class TestRankPools:
    def test_ranks_by_depth(self):
        shallow = make_pool(liquidity_usd=1_000.0)
        deep = make_pool(liquidity_usd=9_000_000.0)
        assert rank_pools([shallow, deep], 2)[0] is deep

    def test_respects_the_limit(self):
        pools = [make_pool(liquidity_usd=float(i)) for i in range(1, 11)]
        assert len(rank_pools(pools, 3)) == 3

    def test_prefers_exact_reserves_on_a_tie(self):
        approximate = make_pool(
            liquidity_usd=1_000.0, amm_model=AmmModel.CONCENTRATED
        )
        exact = make_pool(liquidity_usd=1_000.0, amm_model=AmmModel.CPMM)
        assert rank_pools([approximate, exact], 2)[0] is exact


class TestQuoteNormalisation:
    @pytest.mark.parametrize(
        "wrapped,expected",
        [("WETH", "ETH"), ("WBNB", "BNB"), ("WSOL", "SOL"), ("WBTC", "BTC")],
    )
    def test_wrapped_natives_map_to_cex_tickers(self, wrapped, expected):
        assert normalise_quote_symbol(wrapped) == expected

    def test_unknown_symbols_are_passed_through_uppercased(self):
        assert normalise_quote_symbol("aero") == "AERO"

    def test_stablecoins_are_recognised(self):
        assert "USDC" in STABLE_SYMBOLS
        assert "USDT" in STABLE_SYMBOLS


class TestChainMapping:
    @pytest.mark.parametrize(
        "kucoin,dexscreener",
        [
            ("eth", "ethereum"),
            ("bsc", "bsc"),
            ("sol", "solana"),
            ("matic", "polygon"),
            ("avaxc", "avalanche"),
            ("seievm", "sei"),
            ("trx", "tron"),
        ],
    )
    def test_known_chains_map(self, kucoin, dexscreener):
        assert map_chain(kucoin) == dexscreener

    def test_unknown_chain_maps_to_none(self):
        assert map_chain("some-l3") is None

    def test_mapping_is_case_insensitive(self):
        assert map_chain("ETH") == "ethereum"

    def test_every_mapped_value_is_lowercase(self):
        assert all(value == value.lower() for value in CHAIN_ID_MAP.values())


class TestUniverse:
    def _currencies(self, **overrides) -> dict[str, CurrencyChains]:
        token = make_chain_token(**overrides)
        return {
            "TKN": CurrencyChains(
                currency="TKN", name="Token", tokens={"base": token}
            )
        }

    def test_accepts_a_listed_withdrawable_token(self):
        universe = build_universe(
            {"TKN-USDT": make_symbol()}, self._currencies(), Config()
        )
        assert "TKN" in universe.candidates
        assert universe.candidates["TKN"].lookups() == [("base", "0xbase")]

    def test_rejects_non_usdt_markets(self):
        symbols = {"TKN-BTC": make_symbol(symbol="TKN-BTC", quote="BTC")}
        universe = build_universe(symbols, self._currencies(), Config())
        assert not universe.candidates

    def test_rejects_disabled_markets(self):
        universe = build_universe(
            {"TKN-USDT": make_symbol(enabled=False)}, self._currencies(), Config()
        )
        assert universe.stats["rejected_disabled"] == 1

    def test_rejects_illiquid_markets(self):
        universe = build_universe(
            {"TKN-USDT": make_symbol(volume_24h_usd=100.0)},
            self._currencies(),
            Config(),
        )
        assert universe.stats["rejected_low_volume"] == 1

    def test_rejects_wide_cex_spreads(self):
        symbol = make_symbol(best_bid=1.0, best_ask=3.0)
        universe = build_universe(
            {"TKN-USDT": symbol}, self._currencies(), Config()
        )
        assert universe.stats["rejected_wide_spread"] == 1

    def test_rejects_tokens_that_cannot_be_withdrawn(self):
        """Inventory that cannot rotate cannot be arbitraged (Eq. 9)."""
        universe = build_universe(
            {"TKN-USDT": make_symbol()},
            self._currencies(withdrawal_enabled=False),
            Config(),
        )
        assert universe.stats["rejected_no_chain"] == 1

    def test_allows_non_withdrawable_when_filter_disabled(self):
        config = Config()
        config.filters.require_withdrawable = False
        universe = build_universe(
            {"TKN-USDT": make_symbol()},
            self._currencies(withdrawal_enabled=False),
            config,
        )
        assert "TKN" in universe.candidates

    def test_chain_allowlist_is_enforced(self):
        config = Config()
        config.filters.allowed_chains = ("solana",)
        universe = build_universe(
            {"TKN-USDT": make_symbol()}, self._currencies(), config
        )
        assert not universe.candidates

    def test_blocked_chains_are_dropped(self):
        config = Config()
        config.filters.blocked_chains = ("base",)
        universe = build_universe(
            {"TKN-USDT": make_symbol()}, self._currencies(), config
        )
        assert not universe.candidates

    def test_expensive_chains_are_dropped_by_gas_filter(self):
        config = Config()
        config.filters.max_gas_usd = 0.001
        universe = build_universe(
            {"TKN-USDT": make_symbol()}, self._currencies(), config
        )
        assert not universe.candidates

    def test_bridge_prices_are_collected(self):
        symbols = {"TKN-USDT": make_symbol(), "ETH-USDT": make_symbol(
            symbol="ETH-USDT", base="ETH", best_bid=2_999.0, best_ask=3_001.0
        )}
        universe = build_universe(symbols, self._currencies(), Config())
        assert universe.bridge_price_usd("ETH") == pytest.approx(3_000.0)
        assert universe.bridge_price_usd("USDC") == 1.0
        assert universe.bridge_price_usd("NOPE") == 0.0


class TestRouteBuilding:
    def _universe(self, extra_symbols: dict | None = None):
        symbols = {"TKN-USDT": make_symbol()}
        symbols.update(extra_symbols or {})
        currencies = {
            "TKN": CurrencyChains("TKN", "Token", {"base": make_chain_token()})
        }
        return build_universe(symbols, currencies, Config())

    def _candidate(self, universe):
        return universe.candidates["TKN"]

    def test_stable_quoted_pool_yields_a_two_point_route(self):
        universe = self._universe()
        routes, _ = build_routes(
            self._candidate(universe),
            [make_pool(quote_symbol="USDT")],
            universe,
            Config(),
        )
        assert len(routes) == 1
        assert routes[0].strategy is Strategy.TWO_POINT
        assert routes[0].bridge_symbol == ""
        assert not routes[0].needs_stable_conversion

    def test_usdc_quoted_pool_flags_a_stable_conversion(self):
        """The SEI deployment's USDC/USDT mismatch, per footnote 18."""
        universe = self._universe()
        routes, _ = build_routes(
            self._candidate(universe),
            [make_pool(quote_symbol="USDC")],
            universe,
            Config(),
        )
        assert routes[0].needs_stable_conversion

    def test_volatile_quoted_pool_yields_a_triangular_route(self):
        """The DFI-SOL construction: mimic the pair with two CEX markets."""
        universe = self._universe(
            {"ETH-USDT": make_symbol(symbol="ETH-USDT", base="ETH", last_price=3_000.0,
                                     best_bid=2_999.0, best_ask=3_001.0)}
        )
        routes, _ = build_routes(
            self._candidate(universe),
            [make_pool(quote_symbol="WETH")],
            universe,
            Config(),
        )
        assert len(routes) == 1
        assert routes[0].strategy is Strategy.TRIANGULAR
        assert routes[0].bridge_symbol == "ETH-USDT"
        assert routes[0].cex_symbols == ("TKN-USDT", "ETH-USDT")

    def test_triangular_route_is_dropped_when_the_bridge_is_unlisted(self):
        universe = self._universe()
        routes, counts = build_routes(
            self._candidate(universe),
            [make_pool(quote_symbol="OBSCURE")],
            universe,
            Config(),
        )
        assert routes == []
        assert counts["bridge_not_listed"] == 1

    def test_strategies_can_be_disabled(self):
        config = Config()
        config.strategy.enable_two_point = False
        universe = self._universe()
        routes, counts = build_routes(
            self._candidate(universe),
            [make_pool(quote_symbol="USDT")],
            universe,
            config,
        )
        assert routes == []
        assert counts["two_point_disabled"] == 1

    def test_concentrated_pools_carry_a_caveat_note(self):
        universe = self._universe()
        routes, _ = build_routes(
            self._candidate(universe),
            [make_pool(quote_symbol="USDT", amm_model=AmmModel.CONCENTRATED)],
            universe,
            Config(),
        )
        assert any("concentrated" in note for note in routes[0].notes)

    def test_route_carries_the_chain_token_and_gas(self):
        universe = self._universe()
        routes, _ = build_routes(
            self._candidate(universe),
            [make_pool(quote_symbol="USDT", chain_id="base")],
            universe,
            Config(),
        )
        assert routes[0].chain_token is not None
        assert routes[0].is_withdrawable
        assert routes[0].gas_usd == pytest.approx(0.023)  # measured 2026-09-23


class TestDeduplication:
    def test_same_pool_is_kept_once(self):
        route_a = make_route(pool=make_pool())
        route_b = make_route(pool=make_pool(), token_symbol="OTHER")
        assert len(deduplicate_routes([route_a, route_b], 10)) == 1

    def test_limit_is_applied_after_ranking_by_depth(self):
        routes = []
        for index in range(5):
            pool = make_pool(liquidity_usd=float(index) * 1_000_000)
            pool.pair_address = f"0xpair{index}"
            routes.append(make_route(pool=pool))
        kept = deduplicate_routes(routes, 2)
        assert len(kept) == 2
        assert kept[0].pool.liquidity_usd > kept[1].pool.liquidity_usd

    def test_route_id_is_unique_per_configuration(self):
        two_point = make_route(strategy=Strategy.TWO_POINT)
        triangular = make_route(
            strategy=Strategy.TRIANGULAR, bridge_symbol="ETH-USDT"
        )
        assert two_point.route_id != triangular.route_id
