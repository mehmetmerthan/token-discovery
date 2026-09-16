"""Tests for the RPC reader and the feed-lag analysis.

These cover ``scripts/``, which is research code that reads from ``arbsim``
but is never imported by it. The decoding is worth pinning precisely: a
silent error in a price decoder would not crash anything, it would just
quietly produce a wrong answer to the one question the measurement exists
to settle.
"""

from __future__ import annotations

import asyncio

import json
import math

import pytest

from scripts.analyse_feed_lag import (
    MOVEMENT_THRESHOLD_BPS,
    PoolSeries,
    edge_section,
    load,
    percentile,
)
from arbsim.exchanges.evm_rpc import (
    TWO_POW_96,
    EvmRpcClient,
    RpcError,
    _is_rate_limited,
    decode_address,
    decode_int,
    decode_reserves,
    decode_slot0,
    decode_uint,
    price_from_reserves,
    price_from_sqrt_price_x96,
)
from scripts.measure_feed_lag import Target, edge_bps, load_targets, quote_price_usd


def word(value: int) -> str:
    return f"{value:064x}"


class TestWordDecoding:
    def test_decode_uint_reads_the_requested_word(self):
        data = "0x" + word(7) + word(11)
        assert decode_uint(data, 0) == 7
        assert decode_uint(data, 1) == 11

    def test_decode_uint_rejects_a_missing_word(self):
        with pytest.raises(ValueError, match="no word"):
            decode_uint("0x" + word(1), 5)

    def test_decode_address_takes_the_low_20_bytes(self):
        raw = "0x" + "0" * 24 + "833589fcd6edb6e08f4c7c32d4f71b54bda02913"
        assert decode_address(raw) == "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"

    def test_decode_int_handles_positive_values(self):
        assert decode_int("0x" + word(244897), 0, bits=24) == 244897

    def test_decode_int_handles_two_s_complement_negatives(self):
        """V3 ticks are int24 and are routinely negative."""
        encoded = (1 << 24) - 1000
        assert decode_int("0x" + word(encoded), 0, bits=24) == -1000

    def test_decode_int_boundary(self):
        assert decode_int("0x" + word(1 << 23), 0, bits=24) == -(1 << 23)
        assert decode_int("0x" + word((1 << 23) - 1), 0, bits=24) == (1 << 23) - 1


class TestReserveDecoding:
    def test_decodes_three_words(self):
        data = "0x" + word(16978592120231) + word(29434109688993518426122788) + word(1789204003)
        assert decode_reserves(data) == (
            16978592120231,
            29434109688993518426122788,
            1789204003,
        )

    def test_rejects_truncated_data(self):
        with pytest.raises(ValueError, match="getReserves returned"):
            decode_reserves("0x" + word(1) + word(2))

    def test_solidly_uint256_reserves_decode_identically(self):
        """Aerodrome returns uint256 where Uniswap V2 returns uint112.

        Both pad to the same 32-byte words, so one decoder serves both.
        """
        huge = (1 << 200) - 1
        assert decode_reserves("0x" + word(huge) + word(5) + word(0))[0] == huge


class TestSlot0Decoding:
    def test_decodes_sqrt_price_and_tick(self):
        sqrt_price = 16462187549044862076569303974880939
        data = "0x" + word(sqrt_price) + word(244897) + word(0) * 3
        assert decode_slot0(data) == (sqrt_price, 244897)

    def test_tolerates_pancakeswap_wider_fee_field(self):
        """PancakeSwap V3 widens feeProtocol; the leading fields are unmoved."""
        data = "0x" + word(999) + word(5) + word(0) * 4
        assert decode_slot0(data) == (999, 5)

    def test_rejects_truncated_data(self):
        with pytest.raises(ValueError, match="slot0 returned"):
            decode_slot0("0x" + word(1))


class TestPriceFromReserves:
    def test_matches_the_live_aero_usdc_pool(self):
        """USDC(6)/AERO(18) reserves observed on Base, checked end to end."""
        price = price_from_reserves(
            16978592120231, 29434109688993518426122788, 6, 18
        )
        # token1 (AERO) per token0 (USDC); AERO is then 1/price dollars.
        assert price == pytest.approx(1.7336, rel=1e-3)
        assert 1.0 / price == pytest.approx(0.5768, rel=1e-3)

    def test_equal_decimals_is_a_plain_ratio(self):
        assert price_from_reserves(100, 400, 18, 18) == pytest.approx(4.0)

    def test_decimal_scaling_is_applied(self):
        """Raw integers mean nothing without their decimals."""
        naive = 400 / 100
        scaled = price_from_reserves(100 * 10**6, 400 * 10**18, 6, 18)
        assert scaled == pytest.approx(naive)

    @pytest.mark.parametrize("reserves", [(0, 1), (1, 0), (-1, 1)])
    def test_rejects_non_positive_reserves(self, reserves):
        with pytest.raises(ValueError, match="non-positive"):
            price_from_reserves(reserves[0], reserves[1], 18, 18)


class TestPriceFromSqrtPrice:
    def test_matches_the_live_vvv_usdc_pool(self):
        """USDC(6)/VVV(18) slot0 observed on Base."""
        price = price_from_sqrt_price_x96(
            16462187549044862076569303974880939, 6, 18
        )
        assert price == pytest.approx(0.043173, rel=1e-4)
        assert 1.0 / price == pytest.approx(23.16, rel=1e-3)

    def test_unit_sqrt_price_is_parity(self):
        assert price_from_sqrt_price_x96(TWO_POW_96, 18, 18) == pytest.approx(1.0)

    def test_doubling_sqrt_price_quadruples_price(self):
        base = price_from_sqrt_price_x96(TWO_POW_96, 18, 18)
        doubled = price_from_sqrt_price_x96(2 * TWO_POW_96, 18, 18)
        assert doubled == pytest.approx(4 * base)

    def test_decimal_difference_is_undone(self):
        raw = price_from_sqrt_price_x96(TWO_POW_96, 18, 18)
        scaled = price_from_sqrt_price_x96(TWO_POW_96, 6, 18)
        assert scaled == pytest.approx(raw * 10**-12)

    def test_rejects_non_positive_input(self):
        with pytest.raises(ValueError, match="non-positive"):
            price_from_sqrt_price_x96(0, 18, 18)

    def test_extreme_values_do_not_overflow(self):
        """uint160 is the maximum a pool can hold; it must still evaluate."""
        assert math.isfinite(price_from_sqrt_price_x96((1 << 160) - 1, 18, 6))


class TestDecoderAgreement:
    def test_v2_and_v3_decoders_agree_on_the_same_price(self):
        """The two code paths are independent; they must not disagree.

        Constructing reserves and a sqrtPriceX96 that describe the same pool
        state and checking both decoders land on the same number is what
        caught the decimal handling during development.
        """
        target = 4389.41  # AERO per WETH, as observed on Base
        reserves_price = price_from_reserves(
            10**18, int(target * 10**18), 18, 18
        )
        sqrt_price = int(math.sqrt(target) * TWO_POW_96)
        slot0_price = price_from_sqrt_price_x96(sqrt_price, 18, 18)
        assert reserves_price == pytest.approx(slot0_price, rel=1e-6)


class TestRateLimitDetection:
    @pytest.mark.parametrize(
        "message",
        ["over rate limit", "Rate limit exceeded", "too many requests"],
    )
    def test_detects_rate_limit_messages(self, message):
        assert _is_rate_limited({"error": {"code": -32016, "message": message}})

    def test_detects_rate_limit_inside_a_batch(self):
        body = [{"id": 0, "result": "0x1"}, {"id": 1, "error": {"message": "over rate limit"}}]
        assert _is_rate_limited(body)

    def test_ordinary_errors_are_not_rate_limits(self):
        assert not _is_rate_limited({"error": {"message": "execution reverted"}})

    def test_successful_response_is_not_rate_limited(self):
        assert not _is_rate_limited({"id": 0, "result": "0x1"})


class TestRpcClientConfiguration:
    def test_unknown_chain_raises(self):
        client = EvmRpcClient()
        with pytest.raises(RpcError, match="no endpoints"):
            client._endpoints_for("nonexistent")

    def test_known_chains_have_multiple_endpoints(self):
        """Rotation is the mitigation for public-endpoint rate limits."""
        client = EvmRpcClient()
        for chain in ("base", "bsc"):
            assert len(client._endpoints_for(chain)) >= 2

    def test_use_without_context_manager_is_an_error(self):
        import asyncio

        client = EvmRpcClient()
        with pytest.raises(RuntimeError, match="async context manager"):
            asyncio.run(client.call("base", "0x0", "0x0"))


class TestEdgeCalculation:
    def test_cex_above_dex_means_sell_on_cex(self):
        edge = edge_bps(dex_price_usd=100.0, cex_bid=101.0, cex_ask=101.1)
        assert edge == pytest.approx(100.0, rel=1e-3)

    def test_cex_below_dex_means_buy_on_cex(self):
        edge = edge_bps(dex_price_usd=100.0, cex_bid=98.9, cex_ask=99.0)
        assert edge == pytest.approx(100.0, rel=1e-3)

    def test_aligned_prices_give_a_negative_edge(self):
        """With a spread and no gap, a taker round trip loses."""
        assert edge_bps(100.0, 99.95, 100.05) < 0

    @pytest.mark.parametrize(
        "args", [(0.0, 1.0, 1.0), (100.0, 0.0, 1.0), (100.0, 1.0, 0.0)]
    )
    def test_missing_inputs_give_nan(self, args):
        assert math.isnan(edge_bps(*args))


class TestQuotePricing:
    def _target(self, quote_symbol: str) -> Target:
        return Target(
            token="TKN", cex_symbol="TKN-USDT", chain="base", dex="uniswap",
            pool_address="0x1", pair_label="TKN/X", reserve_source="reported",
            labels=(), liquidity_usd=1.0, quote_symbol=quote_symbol,
        )

    def test_stablecoins_are_par(self):
        assert quote_price_usd(self._target("USDC"), {}) == 1.0
        assert quote_price_usd(self._target("USDT"), {}) == 1.0

    def test_wrapped_native_resolves_through_its_cex_market(self):
        tickers = {"ETH-USDT": {"buy": "2999", "sell": "3001"}}
        assert quote_price_usd(self._target("WETH"), tickers) == pytest.approx(3000.0)

    def test_unlisted_quote_asset_gives_zero(self):
        assert quote_price_usd(self._target("OBSCURE"), {}) == 0.0

    def test_zero_prices_give_zero(self):
        tickers = {"ETH-USDT": {"buy": "0", "sell": "0"}}
        assert quote_price_usd(self._target("WETH"), tickers) == 0.0


class TestLoadTargets:
    def _report(self, tmp_path, chain="base"):
        payload = {
            "tokens": [
                {
                    "token": "TKN",
                    "all_routes": [
                        {
                            "cex_symbol": "TKN-USDT",
                            "pool": {
                                "chain": chain,
                                "dex": "uniswap",
                                "pair": "TKN/USDC",
                                "pair_address": "0xABC",
                                "reserve_source": "reported",
                                "labels": [],
                                "liquidity_usd": 1_000_000.0,
                            },
                        }
                    ],
                }
            ]
        }
        path = tmp_path / "report.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_reads_pools_from_a_report(self, tmp_path):
        targets = load_targets(self._report(tmp_path), ("base",), set())
        assert len(targets) == 1
        assert targets[0].pool_address == "0xABC"
        assert targets[0].token == "TKN"

    def test_filters_by_chain(self, tmp_path):
        assert load_targets(self._report(tmp_path, "solana"), ("base",), set()) == []

    def test_filters_by_token(self, tmp_path):
        assert load_targets(self._report(tmp_path), ("base",), {"OTHER"}) == []
        assert len(load_targets(self._report(tmp_path), ("base",), {"TKN"})) == 1

    def test_deduplicates_repeated_pools(self, tmp_path):
        payload = json.loads(self._report(tmp_path).read_text(encoding="utf-8"))
        payload["tokens"][0]["all_routes"] *= 3
        path = tmp_path / "dup.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        assert len(load_targets(path, ("base",), set())) == 1


def make_series(feed: list[float], rpc: list[float], **overrides) -> PoolSeries:
    series = PoolSeries(
        token=overrides.get("token", "TKN"),
        chain="base",
        dex="uniswap",
        pair="TKN/USDC",
        kind="v2",
        reserve_source=overrides.get("reserve_source", "reported"),
        liquidity_usd=1_000_000.0,
    )
    for index, (feed_price, rpc_price) in enumerate(zip(feed, rpc)):
        series.samples.append(
            {
                "t": float(index),
                "feed_price_native": feed_price,
                "rpc_price_native": rpc_price,
                "divergence_bps": (rpc_price / feed_price - 1.0) * 10_000.0,
                "edge_feed_bps": overrides.get("edge_feed", 0.0),
                "edge_rpc_bps": overrides.get("edge_rpc", 0.0),
            }
        )
    return series


class TestQuantisationFloor:
    def test_floor_reflects_the_last_printed_digit(self):
        """0.5768 can only be expressed to ~0.87 bp, before any staleness."""
        series = make_series([0.5768] * 5, [0.5768] * 5)
        assert series.quantisation_floor_bps() == pytest.approx(0.867, rel=1e-2)

    def test_small_prices_carry_a_coarser_relative_floor(self):
        """Four digits on 1.323e-09 is far less precise in relative terms."""
        series = make_series([1.323e-09] * 5, [1.323e-09] * 5)
        assert series.quantisation_floor_bps() == pytest.approx(3.78, rel=1e-2)

    def test_large_prices_carry_a_finer_floor(self):
        series = make_series([77351.6] * 5, [77351.6] * 5)
        assert series.quantisation_floor_bps() < 0.05

    def test_a_round_number_does_not_inflate_the_floor(self):
        """A feed reporting 1.6000 arrives as 1.6 once parsed as a float.

        Taken alone that implies a 312 bp floor, which would hide any real
        disagreement behind it. The finest precision seen in the window is
        the honest bound.
        """
        prices = [1.6, 1.6012, 1.5998, 1.6, 1.6003]
        floor = make_series(prices, prices).quantisation_floor_bps()
        assert floor == pytest.approx(0.31, rel=0.1)

    def test_floor_uses_the_finest_precision_not_the_typical_one(self):
        coarse_only = make_series([2.0] * 5, [2.0] * 5)
        with_one_precise = make_series([2.0, 2.0, 2.0001], [2.0, 2.0, 2.0001])
        assert with_one_precise.quantisation_floor_bps() < (
            coarse_only.quantisation_floor_bps()
        )

    def test_no_usable_prices_gives_a_zero_floor(self):
        series = PoolSeries(
            token="T", chain="base", dex="d", pair="p", kind="v2",
            reserve_source="reported", liquidity_usd=1.0,
        )
        series.samples = [{"feed_price_native": 0.0, "rpc_price_native": 0.0}]
        assert series.quantisation_floor_bps() == 0.0


class TestMovementDetection:
    def test_flat_series_shows_no_movement(self):
        assert make_series([1.0] * 10, [1.0] * 10).movement_count() == 0

    def test_moves_above_the_threshold_are_counted(self):
        prices = [1.000001, 1.010001, 1.020001, 1.030001]
        assert make_series(prices, prices).movement_count() == 3

    def test_moves_below_the_threshold_are_ignored(self):
        step = 1.000001 * (1 + MOVEMENT_THRESHOLD_BPS / 2 / 10_000)
        assert make_series([1.000001, step], [1.000001, step]).movement_count() == 0

    def test_threshold_never_drops_below_what_the_feed_can_express(self):
        """A coarsely quoted price hides moves finer than its own rounding."""
        coarse = make_series([1.01] * 5, [1.01] * 5)
        assert coarse.movement_threshold_bps() > MOVEMENT_THRESHOLD_BPS
        fine = make_series([1.000001] * 5, [1.000001] * 5)
        assert fine.movement_threshold_bps() == MOVEMENT_THRESHOLD_BPS


class TestLagEstimation:
    @staticmethod
    def _ramp(count: int = 40) -> list[float]:
        """A steadily rising series with fine enough precision to carry signal."""
        return [1.0037**index for index in range(count)]

    def test_a_flat_series_is_indeterminate_not_zero_lag(self):
        """The failure mode to avoid: reporting 'no lag' from no data."""
        _, determinate, _ = make_series([1.0] * 30, [1.0] * 30).estimate_lag_samples()
        assert determinate is False

    def test_too_few_samples_is_indeterminate(self):
        prices = [1.0, 1.05, 1.10]
        assert make_series(prices, prices).estimate_lag_samples()[1] is False

    def test_detects_an_injected_lag(self):
        """A feed that repeats the chain three samples late is measurable."""
        chain = self._ramp()
        feed = [chain[0]] * 3 + chain[:-3]
        lag, determinate, clipped = make_series(feed, chain).estimate_lag_samples()
        assert determinate is True
        assert lag == 3
        assert clipped is False

    def test_synchronised_series_reports_zero_lag(self):
        chain = self._ramp()
        lag, _, _ = make_series(chain, chain).estimate_lag_samples()
        assert lag == 0

    def test_lag_just_beyond_the_search_window_is_flagged_as_clipped(self):
        """A lag pinned at the search limit may be an underestimate."""
        chain = self._ramp(60)
        feed = [chain[0]] * 12 + chain[:-12]
        lag, determinate, clipped = make_series(feed, chain).estimate_lag_samples(
            max_lag=10
        )
        assert determinate is True
        assert lag == 10
        assert clipped is True

    def test_a_lag_far_outside_the_window_is_reported_as_a_lower_bound(self):
        """A lag beyond the search range is pinned and flagged, not invented.

        Reporting the window's edge with ``clipped`` set says "at least this
        much", which is honest. Reporting it bare would understate the lag
        without saying so.
        """
        chain = self._ramp(60)
        feed = [chain[0]] * 40 + chain[:-40]
        lag, determinate, clipped = make_series(feed, chain).estimate_lag_samples(
            max_lag=5
        )
        assert determinate is True
        assert lag == 5
        assert clipped is True


class TestEdgeSurvival:
    def test_counts_gaps_that_survive_chain_pricing(self):
        series = {"a": make_series([1.0] * 6, [1.0] * 6, edge_feed=80.0, edge_rpc=70.0)}
        _, totals = edge_section(series, threshold=40.0)
        assert totals["detected"] == 6
        assert totals["survived"] == 6
        assert totals["losses"][0] == pytest.approx(10.0)

    def test_counts_gaps_that_vanish(self):
        series = {"a": make_series([1.0] * 6, [1.0] * 6, edge_feed=80.0, edge_rpc=5.0)}
        _, totals = edge_section(series, threshold=40.0)
        assert totals["detected"] == 6
        assert totals["survived"] == 0

    def test_ignores_samples_below_the_threshold(self):
        series = {"a": make_series([1.0] * 6, [1.0] * 6, edge_feed=10.0, edge_rpc=10.0)}
        _, totals = edge_section(series, threshold=40.0)
        assert totals["detected"] == 0

    def test_non_finite_edges_are_skipped(self):
        series = {"a": make_series([1.0] * 4, [1.0] * 4, edge_feed=float("nan"))}
        _, totals = edge_section(series, threshold=40.0)
        assert totals["detected"] == 0

    def test_episodes_collapse_a_persistent_gap_into_one_opportunity(self):
        """Eighty samples of one open gap are one opportunity, not eighty."""
        series = {"a": make_series([1.0] * 80, [1.0] * 80, edge_feed=80.0, edge_rpc=75.0)}
        _, totals = edge_section(series, threshold=40.0)
        assert totals["detected"] == 80
        assert totals["episodes"] == 1
        assert totals["episodes_surviving"] == 1

    def test_separate_gaps_count_as_separate_episodes(self):
        pool = make_series([1.0] * 7, [1.0] * 7)
        for index, edge in enumerate([80, 80, 5, 5, 80, 80, 80]):
            pool.samples[index]["edge_feed_bps"] = float(edge)
            pool.samples[index]["edge_rpc_bps"] = float(edge)
        _, totals = edge_section({"a": pool}, threshold=40.0)
        assert totals["episodes"] == 2
        assert totals["episodes_surviving"] == 2

    def test_an_episode_that_vanishes_on_chain_does_not_survive(self):
        series = {"a": make_series([1.0] * 20, [1.0] * 20, edge_feed=80.0, edge_rpc=5.0)}
        _, totals = edge_section(series, threshold=40.0)
        assert totals["episodes"] == 1
        assert totals["episodes_surviving"] == 0

    def test_episode_survival_uses_the_mean_across_the_episode(self):
        """One good sample should not rescue an otherwise dead gap."""
        pool = make_series([1.0] * 4, [1.0] * 4)
        for index, rpc_edge in enumerate([90.0, 5.0, 5.0, 5.0]):
            pool.samples[index]["edge_feed_bps"] = 80.0
            pool.samples[index]["edge_rpc_bps"] = rpc_edge
        _, totals = edge_section({"a": pool}, threshold=40.0)
        assert totals["episodes_surviving"] == 0

    def test_one_persistent_gap_does_not_outvote_every_other_pool(self):
        """Sample counts are not independent observations.

        A single pool holding a gap for minutes contributes hundreds of
        samples. Weighted by sample it looks like overwhelming survival;
        counted by pool it is one pool out of three.
        """
        series = {
            "persistent": make_series(
                [1.0] * 200, [1.0] * 200, edge_feed=80.0, edge_rpc=78.0
            ),
            "vanished_a": make_series(
                [1.0] * 3, [1.0] * 3, edge_feed=80.0, edge_rpc=5.0
            ),
            "vanished_b": make_series(
                [1.0] * 3, [1.0] * 3, edge_feed=80.0, edge_rpc=5.0
            ),
        }
        _, totals = edge_section(series, threshold=40.0)
        # Sample-weighted survival looks excellent...
        assert totals["survived"] / totals["detected"] > 0.95
        # ...but only one pool in three actually kept its edge.
        assert totals["pools_with_gaps"] == 3
        assert totals["pools_surviving"] == 1

    def test_a_pool_keeping_most_gaps_counts_as_surviving(self):
        series = {
            "mostly": make_series(
                [1.0] * 10, [1.0] * 10, edge_feed=80.0, edge_rpc=75.0
            )
        }
        _, totals = edge_section(series, threshold=40.0)
        assert totals["pools_surviving"] == 1


class TestLoadJsonl:
    def test_groups_samples_by_pool(self, tmp_path):
        path = tmp_path / "m.jsonl"
        rows = [
            {"chain": "base", "pool": "0xA", "token": "T", "dex": "d", "pair": "p",
             "kind": "v2", "reserve_source": "reported", "liquidity_usd": 1.0,
             "feed_price_native": 1.0, "rpc_price_native": 1.0, "divergence_bps": 0.0},
            {"chain": "base", "pool": "0xa", "token": "T", "dex": "d", "pair": "p",
             "kind": "v2", "reserve_source": "reported", "liquidity_usd": 1.0,
             "feed_price_native": 1.0, "rpc_price_native": 1.0, "divergence_bps": 0.0},
        ]
        path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
        series = load(path)
        assert len(series) == 1
        assert len(next(iter(series.values())).samples) == 2

    def test_blank_lines_are_skipped(self, tmp_path):
        path = tmp_path / "m.jsonl"
        path.write_text("\n\n", encoding="utf-8")
        assert load(path) == {}


class TestPercentile:
    def test_known_quantile(self):
        assert percentile([float(i) for i in range(101)], 0.9) == pytest.approx(90.0)

    def test_empty_and_single(self):
        assert percentile([], 0.5) == 0.0
        assert percentile([4.0], 0.9) == 4.0


class TestBatchedCallAndFallback:
    """Batching cut the probe from 15 requests per token to one.

    Not every node implements it. Base's public endpoint answers a batch
    with a single object rather than an array, which is a property of the
    endpoint and not of the contract -- so it must never read as "this
    token could not be checked". Two runs lost their first minute to
    exactly that confusion.
    """

    class _Node:
        """Answers batches, or refuses to, on demand."""

        def __init__(self, supports_batch: bool, reverts=()):
            self.supports_batch = supports_batch
            self.reverts = set(reverts)
            self.posts = 0

        async def post(self, chain, payload):
            self.posts += 1
            if isinstance(payload, list) and not self.supports_batch:
                return {"jsonrpc": "2.0", "error": {"message": "batch not supported"}}
            if isinstance(payload, list):
                out = []
                for item in payload:
                    data = item["params"][0]["data"]
                    if data in self.reverts:
                        out.append({"id": item["id"], "error": {"message": "reverted"}})
                    else:
                        out.append({"id": item["id"], "result": "0x" + "1".rjust(64, "0")})
                return out
            data = payload["params"][0]["data"]
            if data in self.reverts:
                return {"error": {"message": "reverted"}}
            return {"result": "0x" + "1".rjust(64, "0")}

    def _client(self, node):
        from arbsim.exchanges.evm_rpc import EvmRpcClient

        client = EvmRpcClient()
        client._post = node.post
        return client

    def test_a_batch_returns_one_result_per_selector(self):
        node = self._Node(supports_batch=True)
        client = self._client(node)
        out = asyncio.run(client.call_batch("bsc", "0xtoken", ["0xaa", "0xbb", "0xcc"]))
        assert len(out) == 3
        assert all(value is not None for value in out)
        assert node.posts == 1, "the whole point is one request"

    def test_a_reverting_call_inside_a_batch_is_none_not_a_failure(self):
        node = self._Node(supports_batch=True, reverts={"0xbb"})
        out = asyncio.run(
            self._client(node).call_batch("bsc", "0xtoken", ["0xaa", "0xbb"])
        )
        assert out[0] is not None
        assert out[1] is None

    def test_a_node_without_batching_falls_back_to_single_calls(self):
        node = self._Node(supports_batch=False)
        client = self._client(node)
        out = asyncio.run(client.call_batch("base", "0xtoken", ["0xaa", "0xbb"]))
        assert out == ["0x" + "1".rjust(64, "0")] * 2
        assert "base" in client._no_batch

    def test_the_fallback_is_remembered_per_chain(self):
        """One probe, not one per token, should pay for the discovery."""
        node = self._Node(supports_batch=False)
        client = self._client(node)
        asyncio.run(client.call_batch("base", "0xa", ["0xaa"]))
        posts_after_first = node.posts
        asyncio.run(client.call_batch("base", "0xb", ["0xaa"]))
        # Second token goes straight to single calls: one post, no batch probe.
        assert node.posts == posts_after_first + 1

    def test_a_revert_still_reads_as_absent_in_the_fallback(self):
        node = self._Node(supports_batch=False, reverts={"0xbb"})
        out = asyncio.run(
            self._client(node).call_batch("base", "0xtoken", ["0xaa", "0xbb"])
        )
        assert out[1] is None
