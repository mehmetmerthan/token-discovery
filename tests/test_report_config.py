"""Tests for configuration handling and report aggregation."""

from __future__ import annotations

import csv
import json
import time

import pytest
import yaml

from arbsim.cli import apply_arguments, build_parser
from arbsim.config import Config
from arbsim.core.models import Strategy
from arbsim.report.aggregate import RunSummary, TokenSummary, _percentile, summarise
from arbsim.report.render import render_summary, render_table, write_outputs
from arbsim.sim.bot import RouteBot, TradeRecord
from arbsim.sim.engine import SimulationResult

from .factories import make_book, make_pool, make_route


class TestConfigDefaults:
    def test_capital_defaults_to_one_thousand(self):
        assert Config().capital.total_usd == pytest.approx(1_000.0)

    def test_max_trade_derives_from_the_fraction(self):
        config = Config()
        assert config.capital.resolved_max_trade_usd() == pytest.approx(300.0)

    def test_explicit_max_trade_wins(self):
        config = Config()
        config.capital.max_trade_usd = 42.0
        assert config.capital.resolved_max_trade_usd() == pytest.approx(42.0)

    def test_capital_is_dynamically_changeable(self):
        """The brief requires the capital base to be adjustable at runtime."""
        config = Config()
        for capital, expected in [(1_000.0, 300.0), (10_000.0, 3_000.0)]:
            config.capital.total_usd = capital
            assert config.capital.resolved_max_trade_usd() == pytest.approx(expected)


class TestConfigLoading:
    def test_missing_path_returns_defaults(self):
        assert Config.load(None).capital.total_usd == pytest.approx(1_000.0)

    def test_missing_file_raises(self):
        with pytest.raises(FileNotFoundError):
            Config.load("does-not-exist.yaml")

    def test_yaml_overlays_defaults(self, tmp_path):
        path = tmp_path / "config.yaml"
        path.write_text(
            yaml.safe_dump(
                {
                    "capital": {"total_usd": 5_000.0},
                    "strategy": {"spread_bps": 200.0},
                }
            ),
            encoding="utf-8",
        )
        config = Config.load(path)
        assert config.capital.total_usd == pytest.approx(5_000.0)
        assert config.strategy.spread_bps == pytest.approx(200.0)
        # Untouched keys keep their defaults.
        assert config.capital.min_trade_usd == pytest.approx(10.0)

    def test_unknown_section_is_rejected(self):
        with pytest.raises(ValueError, match="unknown config section"):
            Config().apply({"nonsense": {}})

    def test_unknown_key_is_rejected(self):
        """A typo in a config file must fail loudly, not be ignored."""
        with pytest.raises(ValueError, match="unknown config key"):
            Config().apply({"capital": {"totl_usd": 5.0}})

    def test_lists_are_coerced_to_tuples(self):
        config = Config().apply({"filters": {"allowed_chains": ["base", "solana"]}})
        assert config.filters.allowed_chains == ("base", "solana")

    def test_round_trips_to_json(self):
        assert json.loads(Config().to_json())["capital"]["total_usd"] == 1_000.0


class TestCliArguments:
    def _parse(self, argv):
        return build_parser().parse_args(argv)

    def test_capital_override(self):
        config = apply_arguments(Config(), self._parse(["--capital", "25000"]))
        assert config.capital.total_usd == pytest.approx(25_000.0)

    def test_duration_and_interval_override(self):
        args = self._parse(["--duration", "60", "--interval", "2"])
        config = apply_arguments(Config(), args)
        assert config.runtime.duration_seconds == pytest.approx(60.0)
        assert config.runtime.poll_interval_seconds == pytest.approx(2.0)

    def test_fixed_spread_disables_auto_spread(self):
        config = apply_arguments(Config(), self._parse(["--spread", "120"]))
        assert config.strategy.spread_bps == pytest.approx(120.0)
        assert not config.strategy.auto_spread

    def test_chain_allowlist_is_parsed(self):
        config = apply_arguments(
            Config(), self._parse(["--chains", "base, solana ,bsc"])
        )
        assert config.filters.allowed_chains == ("base", "solana", "bsc")

    @pytest.mark.parametrize(
        "flag,two_point,triangular",
        [("two-point", True, False), ("triangular", False, True), ("both", True, True)],
    )
    def test_strategy_selection(self, flag, two_point, triangular):
        config = apply_arguments(Config(), self._parse(["--strategy", flag]))
        assert config.strategy.enable_two_point is two_point
        assert config.strategy.enable_triangular is triangular

    def test_no_concentrated_flag(self):
        config = apply_arguments(Config(), self._parse(["--no-concentrated"]))
        assert not config.filters.include_concentrated

    def test_shipped_config_does_not_pin_the_confirmation_cap(self):
        """A pinned value here silently shrinks coverage as the cap rises."""
        config = Config.load("config.yaml")
        assert config.rpc.max_confirmations_per_tick == 0

    def test_the_default_is_taker_only(self):
        """Five datasets, two failed repairs. The default has to reflect that."""
        assert Config().strategy.taker_only is True
        assert Config.load("config.yaml").strategy.taker_only is True

    def test_enable_maker_turns_the_book_back_on(self):
        config = apply_arguments(Config(), self._parse(["--enable-maker"]))
        assert config.strategy.taker_only is False

    def test_taker_only_flag_is_still_accepted(self):
        """Redundant now, but scripts and habits should not break."""
        config = apply_arguments(Config(), self._parse(["--taker-only"]))
        assert config.strategy.taker_only is True

    def test_shipped_config_rejects_taxed_tokens(self):
        assert Config.load("config.yaml").filters.reject_transfer_tax_tokens is True

    def test_shipped_config_enables_checkpointing(self):
        """A multi-day run must not depend on reaching its own last second."""
        config = Config.load("config.yaml")
        assert config.runtime.checkpoint_interval_seconds > 0
        assert config.runtime.max_edge_samples > 0

    def test_pool_filter_flags(self):
        args = self._parse(
            ["--min-pool-volume", "5000", "--max-turnover", "5", "--min-pool-age", "3"]
        )
        config = apply_arguments(Config(), args)
        assert config.filters.min_pool_volume_24h_usd == pytest.approx(5_000.0)
        assert config.filters.max_pool_turnover == pytest.approx(5.0)
        assert config.filters.min_pool_age_days == pytest.approx(3.0)

    def test_evm_only_restricts_to_confirmable_chains(self):
        """Every route should be verifiable rather than counted and skipped."""
        from arbsim.exchanges.evm_rpc import PUBLIC_ENDPOINTS

        config = apply_arguments(Config(), self._parse(["--evm-only"]))
        assert set(config.filters.allowed_chains) == set(PUBLIC_ENDPOINTS)
        assert "solana" not in config.filters.allowed_chains

    def test_explicit_chains_win_over_evm_only(self):
        config = apply_arguments(
            Config(), self._parse(["--evm-only", "--chains", "base"])
        )
        assert config.filters.allowed_chains == ("base",)

    def test_max_evaluations_flag(self):
        """The tier-2 cap bound on every cycle at 127 routes."""
        config = apply_arguments(Config(), self._parse(["--max-evaluations", "48"]))
        assert config.runtime.max_evaluations_per_tick == 48

    def test_checkpoint_interval_flag(self):
        """Interim reports are what make a multi-day run interruptible."""
        config = apply_arguments(
            Config(), self._parse(["--checkpoint-interval", "900"])
        )
        assert config.runtime.checkpoint_interval_seconds == 900.0

    def test_checkpoint_interval_can_be_switched_off(self):
        config = apply_arguments(Config(), self._parse(["--checkpoint-interval", "0"]))
        assert config.runtime.checkpoint_interval_seconds == 0.0

    def test_engine_honours_the_configured_evaluation_cap(self):
        from arbsim.sim.engine import SimulationEngine

        config = Config()
        config.runtime.max_evaluations_per_tick = 7
        engine = SimulationEngine(
            routes=[make_route()], kucoin=None, dexscreener=None, config=config
        )
        assert engine.max_book_fetches_per_tick == 7

    def test_explicit_engine_override_still_wins(self):
        from arbsim.sim.engine import SimulationEngine

        config = Config()
        config.runtime.max_evaluations_per_tick = 7
        engine = SimulationEngine(
            routes=[make_route()], kucoin=None, dexscreener=None,
            config=config, max_book_fetches_per_tick=3,
        )
        assert engine.max_book_fetches_per_tick == 3

    def test_no_chain_confirm_disables_rpc(self):
        config = apply_arguments(Config(), self._parse(["--no-chain-confirm"]))
        assert not config.rpc.enabled

    def test_allow_unconfirmed_permits_feed_priced_routes(self):
        config = apply_arguments(Config(), self._parse(["--allow-unconfirmed"]))
        assert not config.rpc.require_confirmation

    def test_chain_confirmation_is_on_by_default(self):
        config = apply_arguments(Config(), self._parse([]))
        assert config.rpc.enabled
        assert config.rpc.require_confirmation

    def test_no_cache_flag_zeroes_the_ttl(self):
        config = apply_arguments(Config(), self._parse(["--no-cache"]))
        assert config.runtime.cache_ttl_seconds == 0.0

    def test_default_command_is_run(self):
        assert self._parse([]).command == "run"


def make_result(
    trades_per_route: int = 2,
    profit_each: float = 1.5,
    tokens: tuple[str, ...] = ("AAA", "BBB"),
    duration: float = 3_600.0,
) -> SimulationResult:
    """Build a finished simulation without running the engine."""
    config = Config()
    bots = {}
    now = time.time()
    for token in tokens:
        route = make_route(token_symbol=token, cex_symbol=f"{token}-USDT")
        bot = RouteBot(route, config)
        bot.last_book = make_book(mid=2.0)
        bot.stats.ticks = 100
        bot.spread_samples = [float(index) for index in range(100)]
        for index in range(trades_per_route):
            bot.trades.append(
                TradeRecord(
                    route_id=route.route_id,
                    token=token,
                    strategy=route.strategy.value,
                    style="maker",
                    side="bid",
                    timestamp=now + index,
                    notional_usd=300.0,
                    profit_usd=profit_each,
                    realised_spread_bps=profit_each / 300.0 * 10_000,
                    spread_bps=120.0,
                    dex_drift_bps=0.0,
                    cex_drift_bps=0.0,
                    aborted_reason="",
                    costs={},
                    legs=[],
                )
            )
            bot.realised_profit_usd += profit_each
        bots[route.route_id] = bot
    return SimulationResult(
        bots=bots, started_at=now, ended_at=now + duration, config=config
    )


class TestAggregation:
    def test_rolls_routes_up_by_token(self):
        summary = summarise(make_result(), Config())
        assert {token.token for token in summary.tokens} == {"AAA", "BBB"}

    def test_totals_are_summed(self):
        summary = summarise(make_result(trades_per_route=3, profit_each=2.0), Config())
        assert summary.total_trades == 6
        assert summary.total_profit_usd == pytest.approx(12.0)

    def test_win_rate_counts_only_positive_trades(self):
        result = make_result(trades_per_route=2, profit_each=1.0)
        first = next(iter(result.bots.values()))
        first.trades[0].profit_usd = -1.0
        summary = summarise(result, Config())
        token = next(t for t in summary.tokens if t.trades == 2)
        assert token.win_rate == pytest.approx(0.5)

    def test_roi_is_relative_to_the_capital_base(self):
        config = Config()
        config.capital.total_usd = 1_000.0
        summary = summarise(make_result(trades_per_route=2, profit_each=5.0), config)
        assert summary.tokens[0].roi == pytest.approx(10.0 / 1_000.0)

    def test_monthly_roi_extrapolates_the_window(self):
        summary = summarise(
            make_result(profit_each=5.0, duration=3_600.0), Config()
        )
        token = summary.tokens[0]
        # One hour of 10 USD on 1,000 capital, scaled to 30 days.
        assert token.monthly_roi == pytest.approx(0.01 * 30 * 24, rel=1e-6)

    def test_hourly_profit_uses_the_run_duration(self):
        summary = summarise(
            make_result(profit_each=5.0, duration=1_800.0), Config()
        )
        assert summary.tokens[0].realised_usd_per_hour == pytest.approx(20.0)

    def test_zero_duration_does_not_divide_by_zero(self):
        result = make_result(duration=0.0)
        summary = summarise(result, Config())
        assert summary.tokens[0].realised_usd_per_hour >= 0.0

    def test_edge_statistics_are_computed(self):
        summary = summarise(make_result(), Config())
        best = summary.tokens[0].best_route
        assert best.edge_max_bps == pytest.approx(99.0)
        assert best.edge_p90_bps == pytest.approx(89.1, abs=0.5)
        assert 0.0 <= best.opportunity_rate <= 1.0

    def test_ranking_is_by_score_then_profit(self):
        result = make_result(tokens=("LOW", "HIGH"))
        for route_id, bot in result.bots.items():
            if "HIGH" in route_id:
                bot.realised_profit_usd = 100.0
                for trade in bot.trades:
                    trade.profit_usd = 50.0
        ranked = summarise(result, Config()).ranked()
        assert ranked[0].token == "HIGH"

    def test_ranked_respects_a_limit(self):
        summary = summarise(make_result(tokens=("A", "B", "C")), Config())
        assert len(summary.ranked(limit=2)) == 2

    def test_untraded_token_scores_on_structure_alone(self):
        summary = summarise(make_result(trades_per_route=0), Config())
        token = summary.tokens[0]
        assert token.trades == 0
        assert token.realised_usd_per_hour == 0.0
        # Structural viability is still assessed.
        assert isinstance(token.is_viable, bool)

    def test_headroom_is_edge_minus_breakeven(self):
        summary = summarise(make_result(), Config())
        best = summary.tokens[0].best_route
        assert best.headroom_bps == pytest.approx(
            best.edge_p90_bps - best.breakeven_bps
        )

    def test_strategy_label_reflects_the_routes(self):
        summary = summarise(make_result(tokens=("AAA",)), Config())
        assert summary.tokens[0].strategies == "two_point"

    def test_mixed_strategies_are_labelled_both(self):
        config = Config()
        bots = {}
        now = time.time()
        for strategy in (Strategy.TWO_POINT, Strategy.TRIANGULAR):
            pool = make_pool()
            pool.pair_address = f"0x{strategy.value}"
            route = make_route(strategy=strategy, pool=pool, token_symbol="AAA")
            bots[route.route_id] = RouteBot(route, config)
        result = SimulationResult(bots=bots, started_at=now, ended_at=now + 10)
        assert summarise(result, config).tokens[0].strategies == "both"

    def test_as_dict_is_json_serialisable(self):
        summary = summarise(make_result(), Config())
        encoded = json.dumps(summary.as_dict(), default=str)
        assert "tokens" in json.loads(encoded)


class TestSustainableRate:
    """The metric that separates "showed a gap" from "worth trading"."""

    def _token(self, cex_volume=100_000.0, pool_volume=200_000.0, participation=0.10):
        config = Config()
        config.capital.max_participation_rate = participation
        result = make_result(tokens=("AAA",), duration=3_600.0)
        for bot in result.bots.values():
            bot.route.cex_volume_24h_usd = cex_volume
            bot.route.pool.volume_24h_usd = pool_volume
        token = summarise(result, config).tokens[0]
        return token

    def test_participation_caps_the_projection(self):
        """A wide gap on a thin market is not a business."""
        thin = self._token(cex_volume=10_000.0)
        thick = self._token(cex_volume=10_000_000.0)
        assert thin.sustainable_usd_per_hour < thick.sustainable_usd_per_hour

    def test_the_slower_venue_binds(self):
        thin_cex = self._token(cex_volume=10_000.0, pool_volume=10_000_000.0)
        thin_pool = self._token(cex_volume=10_000_000.0, pool_volume=10_000.0)
        assert thin_cex.sustainable_usd_per_hour == pytest.approx(
            thin_pool.sustainable_usd_per_hour
        )

    def test_never_exceeds_the_unconstrained_projection(self):
        """It is a ceiling on the old number, never a larger claim."""
        token = self._token()
        assert token.sustainable_usd_per_hour <= token.projected_usd_per_hour + 1e-9

    def test_no_headroom_means_nothing_sustainable(self):
        token = self._token()
        for route in token.routes:
            route.edge_p90_bps = 1.0
            route.breakeven_bps = 100.0
        assert token.sustainable_usd_per_hour == 0.0

    def test_it_appears_in_the_report_and_the_json(self):
        token = self._token()
        assert "sustainable_usd_per_hour" in token.as_dict()
        text = render_summary(summarise(make_result(), Config()))
        assert "SUST$/HR" in text
        assert "cannot be extrapolated" in text


class TestPercentile:
    def test_empty_is_zero(self):
        assert _percentile([], 0.9) == 0.0

    def test_single_value(self):
        assert _percentile([5.0], 0.9) == pytest.approx(5.0)

    def test_interpolates(self):
        assert _percentile([0.0, 10.0], 0.5) == pytest.approx(5.0)

    def test_matches_known_quantile(self):
        values = [float(index) for index in range(101)]
        assert _percentile(values, 0.9) == pytest.approx(90.0)


class TestScoring:
    def test_unviable_and_unprofitable_scores_zero(self):
        token = TokenSummary(token="X", duration_hours=1.0, capital_usd=1_000.0)
        assert token.score() == 0.0

    def test_profit_raises_the_score(self):
        low = summarise(make_result(profit_each=1.0), Config()).tokens[0]
        high = summarise(make_result(profit_each=10.0), Config()).tokens[0]
        assert high.score() > low.score()

    def test_capacity_weights_the_score(self):
        """A wide gap on trivial depth must not outrank a tradeable one."""
        config = Config()
        thin = summarise(make_result(profit_each=5.0), config).tokens[0]
        thin.routes[0].capacity_usd = 1.0
        deep = summarise(make_result(profit_each=5.0), config).tokens[0]
        deep.routes[0].capacity_usd = 1_000.0
        assert deep.score() > thin.score()


class TestRendering:
    def test_table_renders_headers_and_rows(self):
        output = render_table([["a", "1"], ["bb", "22"]], ["X", "Y"])
        assert "X" in output and "bb" in output

    def test_empty_table_is_handled(self):
        assert render_table([], ["X"]) == "(no rows)"

    def test_summary_contains_the_key_sections(self):
        text = render_summary(summarise(make_result(), Config()))
        assert "TOKEN SUITABILITY REPORT" in text
        assert "TOP TOKENS BY SUITABILITY" in text
        assert "VERDICT" in text

    def test_summary_explains_an_empty_result(self):
        result = make_result(trades_per_route=0)
        text = render_summary(summarise(result, Config()))
        assert "No simulated fills" in text

    def test_monthly_projection_is_withheld_for_a_short_run(self):
        """Scaling seven minutes to a month says nothing about the strategy."""
        text = render_summary(summarise(make_result(duration=420.0), Config()))
        assert "MONTHLY%" not in text
        assert "withheld" in text

    def test_monthly_projection_is_shown_for_a_long_run(self):
        summary = summarise(make_result(duration=12 * 3600.0), Config())
        assert "MONTHLY%" in render_summary(summary)

    def _confirmation_summary(self, **overrides):
        summary = summarise(make_result(), Config())
        stats = {
            "enabled": True, "require_confirmation": True, "confirmed": 100,
            "skipped_unconfirmed": 55, "median_divergence_bps": 1.2,
            "p90_divergence_bps": 4.5, "significant_divergences": 3,
            "rpc_requests": 800, "rpc_failures": 0,
            "routes_on_unsupported_chains": 0,
            "routes_with_unreadable_pools": 0,
        }
        stats.update(overrides)
        summary.confirmation = stats
        return summary

    def test_chain_confirmation_section_renders(self):
        text = render_summary(self._confirmation_summary())
        assert "CHAIN CONFIRMATION" in text
        assert "100" in text

    def test_unreadable_pools_are_reported(self):
        """Uniswap V4's singleton and Curve's interface are a real gap."""
        text = render_summary(
            self._confirmation_summary(routes_with_unreadable_pools=55)
        )
        assert "could not be read" in text
        assert "singleton" in text

    def test_unsupported_chains_are_reported_separately(self):
        text = render_summary(
            self._confirmation_summary(routes_on_unsupported_chains=21)
        )
        assert "no reader" in text
        assert "could not be read" not in text

    def test_disabled_confirmation_is_called_out(self):
        text = render_summary(self._confirmation_summary(enabled=False))
        assert "DISABLED" in text
        assert "upper bounds" in text

    def test_absent_confirmation_stats_render_nothing(self):
        text = render_summary(summarise(make_result(), Config()))
        assert "CHAIN CONFIRMATION" not in text

    def test_data_quality_section_reports_rejections(self):
        """Discarded cycles must be visible, not silently dropped."""
        result = make_result()
        summary = summarise(result, Config())
        summary.tokens[0].routes[0].rejected_reference_mismatch = 7
        summary.tokens[0].routes[0].rejected_implausible_edge = 3
        summary.tokens[0].routes[0].rejected_stale_repeat = 11
        text = render_summary(summary)
        assert "DATA QUALITY" in text
        assert "7" in text and "3" in text and "11" in text

    def test_participation_limits_are_reported(self):
        """The cap is now the binding constraint, so it must be visible."""
        summary = summarise(make_result(), Config())
        summary.tokens[0].routes[0].declined_participation = 9
        summary.tokens[0].routes[0].trimmed_to_participation = 4
        text = render_summary(summary)
        assert "no market flow left" in text
        assert "sized down to available flow" in text

    def test_data_quality_section_is_omitted_when_clean(self):
        text = render_summary(summarise(make_result(), Config()))
        assert "DATA QUALITY" not in text

    def test_summary_survives_zero_tokens(self):
        summary = RunSummary(
            tokens=[], config=Config(), duration_seconds=10.0, tick_count=1
        )
        assert "VERDICT" in render_summary(summary)


class TestFileOutputs:
    def test_all_files_are_written(self, tmp_path):
        result = make_result()
        summary = summarise(result, Config())
        written = write_outputs(summary, result, tmp_path)
        assert set(written) == {"report", "tokens", "routes", "trades", "text"}
        for path in written.values():
            assert path.exists() and path.stat().st_size > 0

    def test_report_json_is_valid(self, tmp_path):
        result = make_result()
        written = write_outputs(summarise(result, Config()), result, tmp_path)
        payload = json.loads(written["report"].read_text(encoding="utf-8"))
        assert payload["total_trades"] == 4
        assert payload["capital_usd"] == 1_000.0

    def test_tokens_csv_is_ranked(self, tmp_path):
        result = make_result(tokens=("LOW", "HIGH"))
        for route_id, bot in result.bots.items():
            if "HIGH" in route_id:
                for trade in bot.trades:
                    trade.profit_usd = 99.0
                bot.realised_profit_usd = 198.0
        written = write_outputs(summarise(result, Config()), result, tmp_path)
        with written["tokens"].open(encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        assert rows[0]["token"] == "HIGH"
        assert rows[0]["rank"] == "1"

    def test_trades_csv_has_one_row_per_trade(self, tmp_path):
        result = make_result(trades_per_route=3)
        written = write_outputs(summarise(result, Config()), result, tmp_path)
        with written["trades"].open(encoding="utf-8") as handle:
            assert len(list(csv.DictReader(handle))) == 6

    def test_routes_csv_carries_pool_detail(self, tmp_path):
        result = make_result()
        written = write_outputs(summarise(result, Config()), result, tmp_path)
        with written["routes"].open(encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        assert rows[0]["chain"] == "base"
        assert rows[0]["reserve_source"] == "reported"

    def test_routes_csv_carries_turnover(self, tmp_path):
        """Volume/TVL is the contestedness proxy the thesis turns on."""
        result = make_result()
        written = write_outputs(summarise(result, Config()), result, tmp_path)
        with written["routes"].open(encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        assert "turnover" in rows[0]
        assert float(rows[0]["turnover"]) == pytest.approx(0.25)

    def test_output_directory_is_created(self, tmp_path):
        target = tmp_path / "nested" / "out"
        result = make_result()
        write_outputs(summarise(result, Config()), result, target)
        assert target.exists()


class TestDuplicateConfigKeys:
    """YAML keeps the last duplicate silently; a config must not lie.

    Hand-editing left two ``taker_only`` entries in the strategy section,
    one true and one false. The loader took the false and quietly reverted a
    change that every test and comment said was in force.
    """

    def test_a_duplicate_key_is_refused(self, tmp_path):
        path = tmp_path / "config.yaml"
        path.write_text(
            "strategy:\n  taker_only: true\n  taker_only: false\n", encoding="utf-8"
        )
        with pytest.raises(ValueError, match="duplicate config key"):
            Config.load(path)

    def test_the_error_names_the_key_and_line(self, tmp_path):
        path = tmp_path / "config.yaml"
        path.write_text(
            "capital:\n  total_usd: 1000\n  total_usd: 2000\n", encoding="utf-8"
        )
        with pytest.raises(ValueError, match=r"'total_usd' at line 3"):
            Config.load(path)

    def test_a_duplicate_section_is_refused(self, tmp_path):
        path = tmp_path / "config.yaml"
        path.write_text(
            "capital:\n  total_usd: 1000\ncapital:\n  total_usd: 2000\n",
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="duplicate config key"):
            Config.load(path)

    def test_the_same_key_in_different_sections_is_fine(self, tmp_path):
        path = tmp_path / "config.yaml"
        path.write_text(
            "capital:\n  total_usd: 5000\nfilters:\n  max_routes: 10\n",
            encoding="utf-8",
        )
        config = Config.load(path)
        assert config.capital.total_usd == pytest.approx(5_000.0)
        assert config.filters.max_routes == 10

    def test_the_shipped_config_has_no_duplicates(self):
        """The regression itself: config.yaml must load without complaint."""
        assert Config.load("config.yaml").strategy.taker_only is True
