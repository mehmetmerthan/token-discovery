"""The second engine review of 2026-09-24.

Replayed as 55 fresh engines (eleven start hours by five seeds) on the
final 12-hour recording, instead of from its first hour only:

* a route's first trade drew its drift from every route's follow-ups or
  from an unconditional move, and booked AKE and MUBARAK as winners in 17
  and 22 engines where the recording lost -- no chain-priced taker cycle is
  now sent until the route has a follow-up of its own, and the pool is
  charged as adverse only;
* with one to seven own follow-ups the draw was a bootstrap of them,
  deterministic at one sample and optimistic on the reversal routes -- it
  is now the most adverse of them;
* on Ethereum a favourable follow-up was scaled up by 1.58;
* the ranking clamped a measured loss to zero and built its structural
  term from screen edges with no drift, so the two routes that lost every
  trade ranked first and were listed as having a structural edge;
* the per-cycle P&L was gross of transfers under the key report.json uses
  for net;
* dollars printed to four decimals with the sign after the $;
* every quiet taker-only screen was counted as "edge never demonstrated";
* the stale gas reading stood in for two failed refreshes, not three
  (tested in ``tests/test_chain_gas.py``).
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from pathlib import Path

import pytest

from arbsim.config import Config
from arbsim.report.aggregate import RouteSummary, RunSummary, TokenSummary, summarise
from arbsim.report.render import render_summary, usd
from arbsim.sim.checkpoint import Checkpointer
from arbsim.sim.drift import MIN_SAMPLES, ExecutionDrift, latency_for
from arbsim.sim.engine import SimulationEngine, SimulationResult

from .factories import make_book, make_pool, make_route
from .test_chain_confirmation import StubDex, StubRpc, chain_price
from .test_conditional_drift import MutableKuCoin
from .test_fix_book_report import _bot_with_trades, _result
from .test_fix_drift_impact import _book, _bot, _config, _pool


def _followed(latency: float, closes_bps: list[float], seed: int = 1) -> ExecutionDrift:
    """A drift record whose own follow-ups closed by ``closes_bps`` over 6 s."""
    drift = ExecutionDrift(latency_seconds=latency, seed=seed)
    t = 0.0
    for close in closes_bps:
        drift.observe(t, 2.0)
        drift.open_gap(t, 2.0, +1)
        drift.observe(t + 6.0, 2.0 * (1.0 + close / 10_000.0))
        t += 60.0
    return drift


# -- 1. no borrowed drift on a route's first trade -----------------------------


class TestFirstTradeWaitsForItsOwnFollowUp:
    def _marketable(self, bot, now):
        bot.route.pool.price_usd = 2.047
        bot.screen(_pool(2.047), top_bid=2.059, top_ask=2.07, bridge_price_usd=1.0, now=now)
        bot.route.pool.price_usd = 2.0
        return bot.evaluate(_pool(2.00), _book(), None, 1.0, now, price_source="chain")

    def test_the_first_gap_is_held_back_and_the_next_one_trades(self):
        bot = _bot(_config(model_drift=True))
        now = time.time()
        assert self._marketable(bot, now) == []
        assert bot.stats.declined_no_own_followup == 1
        assert bot.stats.taker_executions == 0
        # The held-back gap opened a sample; the next read closes it.
        bot.observe_chain(now + 6.0, _pool(2.0))
        assert bot.drift.conditional_count == 1
        traded = self._marketable(bot, now + 12.0)
        assert len(traded) == 1
        assert bot.drift.conditional_draws == 1
        assert bot.drift.pooled_draws == 0 and bot.drift.adverse_draws == 0

    def test_a_full_pool_of_other_routes_does_not_stand_in(self):
        """The replay's case: POP's follow-ups fill the pool, AKE has none."""
        pooled = deque((0.0, 6.0, "POP") for _ in range(4 * MIN_SAMPLES))
        bot = _bot(_config(model_drift=True), drift_pool=pooled)
        assert bot.drift.pooled_ready
        assert self._marketable(bot, time.time()) == []
        assert bot.stats.declined_no_own_followup == 1
        assert bot.drift.pooled_draws == 0

    def test_switched_off_the_pool_is_drawn_again(self):
        pooled = deque((0.0, 6.0, "POP") for _ in range(4 * MIN_SAMPLES))
        bot = _bot(_config(model_drift=True, require_own_followup=False), drift_pool=pooled)
        assert len(self._marketable(bot, time.time())) == 1
        assert bot.stats.declined_no_own_followup == 0
        assert bot.drift.pooled_draws == 1

    def test_without_drift_modelling_nothing_is_held_back(self):
        bot = _bot(_config(model_drift=False))
        assert len(self._marketable(bot, time.time())) == 1
        assert bot.stats.declined_no_own_followup == 0

    def test_a_feed_priced_cycle_is_not_held_back(self):
        """It can never collect a follow-up: holding it would stop it forever."""
        bot = _bot(_config(model_drift=True))
        now = time.time()
        bot.route.pool.price_usd = 2.047
        bot.screen(_pool(2.047), top_bid=2.059, top_ask=2.07, bridge_price_usd=1.0, now=now)
        bot.route.pool.price_usd = 2.0
        bot.evaluate(_pool(2.00), _book(), None, 1.0, now, price_source="feed")
        assert bot.stats.declined_no_own_followup == 0

    def test_the_default_config_holds_back(self):
        assert Config().execution.require_own_followup is True
        shipped = Path(__file__).resolve().parents[1] / "config.yaml"
        assert Config.load(str(shipped)).execution.require_own_followup is True

    def test_the_count_reaches_the_report(self):
        config = Config()
        bot = _bot(config)
        bot.stats.declined_no_own_followup = 4
        bot.drift.thin_draws = 3
        now = time.time()
        result = SimulationResult(bots={bot.route.route_id: bot}, started_at=now, ended_at=now + 60)
        summary = summarise(result, config)
        route = summary.tokens[0].routes[0]
        assert route.declined_no_own_followup == 4
        assert route.thin_drift_draws == 3
        row = route.as_dict()
        assert row["declined_no_own_followup"] == 4 and row["thin_drift_draws"] == 3
        text = render_summary(summary)
        assert "held back: no drift follow-up of its own       4" in text
        assert f"(the worst of fewer than {MIN_SAMPLES}: 3;" in text


# -- 2. a pooled draw is never a credit ----------------------------------------


class TestPooledDrawsAreAdverseOnly:
    def test_a_widening_elsewhere_is_charged_as_zero(self):
        """MUBARAK at +6 h, seed 4: credited +11.5 bps of POP's widening."""
        pooled = deque((-11.5, 6.0, "POP") for _ in range(MIN_SAMPLES))
        drift = ExecutionDrift(latency_seconds=2.0, seed=4, pooled=pooled, owner="MUBARAK")
        draws = [drift.draw_bps() for _ in range(50)]
        assert all(draw <= 0.0 for draw in draws)
        assert drift.pooled_draws == 50

    def test_an_adverse_pooled_move_is_still_charged(self):
        pooled = deque((90.0, 6.0, "AKE") for _ in range(MIN_SAMPLES))
        drift = ExecutionDrift(latency_seconds=2.0, seed=4, pooled=pooled, owner="MUBARAK")
        assert drift.draw_bps() == pytest.approx(-90.0)


# -- 3. a few own follow-ups: the worst of them --------------------------------


class TestThinOwnSamples:
    def test_below_min_samples_the_most_adverse_is_charged(self):
        """MUBARAK's first samples understate its later reversals."""
        drift = _followed(2.0, [98.7, 20.0, 150.0])
        draws = [drift.draw_bps() for _ in range(40)]
        assert all(d == pytest.approx(-150.0, rel=1e-3) for d in draws)
        assert drift.conditional_draws == 40
        assert drift.thin_draws == 40

    def test_one_sample_is_charged_whole(self):
        drift = _followed(2.0, [98.7])
        assert drift.draw_bps() == pytest.approx(-98.7, rel=1e-3)
        assert drift.thin_draws == 1

    def test_all_widening_charges_the_least_favourable(self):
        drift = _followed(6.0, [-30.0, -5.0])
        assert drift.draw_bps() == pytest.approx(5.0, rel=1e-2)

    def test_at_min_samples_the_route_bootstraps(self):
        closes = [float(10 * i) for i in range(MIN_SAMPLES)]
        drift = _followed(6.0, closes)
        draws = {round(-drift.draw_bps(), 3) for _ in range(400)}
        assert len(draws) > 3
        assert drift.thin_draws == 0
        assert drift.conditional_draws == 400


# -- 4. a favourable move is never scaled up ------------------------------------


class TestFavourableScaling:
    def test_ethereum_credits_no_more_than_the_widening_seen(self):
        """probe_eth_scaling.py: +63.25 bps from a 40 bps widening over 6 s."""
        lat = latency_for("ethereum")
        assert lat > 6.0
        drift = _followed(lat, [-40.0])
        assert drift.draw_bps() == pytest.approx(40.0, rel=1e-3)

    def test_ethereum_still_scales_an_adverse_move_up(self):
        drift = _followed(latency_for("ethereum"), [40.0])
        assert drift.draw_bps() == pytest.approx(-40.0 * (15.0 / 6.0) ** 0.5, rel=1e-3)

    def test_bsc_still_scales_a_widening_down(self):
        drift = _followed(latency_for("bsc"), [-40.0])
        assert drift.draw_bps() == pytest.approx(40.0 * (2.0 / 6.0) ** 0.5, rel=1e-3)


# -- 5. the ranking and the verdict see drift and losses ------------------------


def _token(name: str, trades: int, profit: float, closing: float, config: Config) -> TokenSummary:
    route = RouteSummary(
        route=make_route(token_symbol=name, cex_symbol=f"{name}-USDT"),
        ticks=7_194,
        trades=trades,
        profit_usd=profit,
        gross_profit_usd=profit,
        winning_trades=trades if profit > 0 else 0,
        losing_trades=trades if profit <= 0 else 0,
        edge_p90_bps=100.0,
        breakeven_bps=80.7,
        edge_mean_bps=30.0,
        opportunity_rate=0.218,
        capacity_usd=300.0,
        chain_confirmed_cycles=100,
        typical_closing_bps=closing,
    )
    return TokenSummary(token=name, routes=[route], duration_hours=12.0, capital_usd=1_000.0, config=config)


class TestRankingSeesDriftAndLosses:
    def test_the_reviewers_case_ranks_the_winner_first(self):
        """AKE: -$5.50 on 6 trades, all lost, 19.3 bps headroom, ~100 bps close.
        POP: +$4.63. AKE used to rank first on $75.42/hr 'sustainable'."""
        config = Config()
        ake = _token("AKE", 6, -5.50, 100.0, config)
        pop = _token("POP", 26, 4.63, 0.0, config)
        assert ake.headroom_bps == pytest.approx(19.3)
        assert ake.net_headroom_bps < 0
        assert ake.sustainable_usd_per_hour == 0.0
        assert ake.score() <= 0.0
        assert pop.score() > 0.0
        summary = RunSummary(tokens=[ake, pop], config=config, duration_seconds=43_200.0, tick_count=7_194)
        assert [t.token for t in summary.ranked()] == ["POP", "AKE"]
        assert not ake.is_viable
        text = render_summary(summary)
        assert "NETHEAD" in text

    def test_a_measured_loss_counts_against_the_score(self):
        config = Config()
        loser = _token("LOS", 6, -5.50, 0.0, config)  # structurally viable, lost money
        flat = _token("FLT", 0, 0.0, 0.0, config)
        assert loser.is_viable and flat.is_viable
        assert loser.score() < flat.score()

    def test_favourable_follow_ups_add_no_headroom(self):
        config = Config()
        widening = _token("WID", 0, 0.0, -50.0, config)
        assert widening.net_headroom_bps == pytest.approx(widening.headroom_bps)

    def test_a_losing_token_is_not_listed_as_a_structural_edge(self):
        config = Config()
        loser = _token("LOS", 6, -5.50, 0.0, config)
        winner = _token("WIN", 6, 5.50, 0.0, config)
        summary = RunSummary(tokens=[loser, winner], config=config, duration_seconds=43_200.0, tick_count=7_194)
        verdict = render_summary(summary).split("VERDICT")[1]
        edge_line = next(line for line in verdict.splitlines() if "structural edge" in line)
        assert "WIN" in edge_line and "LOS" not in edge_line
        lost_line = next(line for line in verdict.splitlines() if "lost money on the trades" in line)
        assert "LOS" in lost_line

    def test_csvs_carry_the_drift_charge(self, tmp_path):
        from arbsim.report.render import write_outputs

        bot = _bot_with_trades("BBB", [1.5], travel=0.0)
        summary = summarise(_result({bot.route.route_id: bot}), Config())
        write_outputs(summary, _result({bot.route.route_id: bot}), tmp_path)
        routes = (tmp_path / "routes.csv").read_text(encoding="utf-8").splitlines()[0]
        tokens = (tmp_path / "tokens.csv").read_text(encoding="utf-8").splitlines()[0]
        assert "typical_closing_bps" in routes and "net_headroom_bps" in routes
        assert "net_headroom_bps" in tokens and "sustainable_usd_per_hour" in tokens


# -- 6. per-cycle P&L: gross and net named apart --------------------------------


class TestTickIsNetOfTransfers:
    def test_the_cycle_carries_its_transfers_and_the_running_net(self):
        """probe_tick_pnl.py: ticks summed $4.39 as 'profit_usd', net was $3.39."""
        config = Config()
        config.runtime.duration_seconds = 0.35
        config.runtime.poll_interval_seconds = 0.1
        config.rotation.patience_seconds = 0.0
        config.rotation.min_net_earnings_multiple = 0.0
        config.gas.read_from_chain = False
        pool = make_pool(price_native=2.0, price_usd=2.0, reserve_base=5_000_000.0, chain_id="base",
                         base_address="0xbase", quote_address="0xquote")
        pool.pair_address = "0xPOOL"
        route = make_route(pool=pool)
        route.quote_chain_token = route.chain_token
        kucoin = MutableKuCoin({"TKN-USDT": {"buy": "2.059", "sell": "2.061"}},
                               {"TKN-USDT": make_book(mid=2.06, size_per_level=50_000.0)})
        engine = SimulationEngine(routes=[route], kucoin=kucoin, dexscreener=StubDex(), config=config,
                                  rpc=StubRpc({"base:0xpool": chain_price("0xPOOL", 2.0)}))
        bot = engine.bots[route.route_id]
        bot.inventory.dex_token_usd = 10.0
        bot.inventory.cex_token_usd = 600.0
        result = asyncio.run(engine.run())
        assert bot.stats.travel_cost_usd > 0
        trades = sum(tick.trade_profit_usd for tick in result.ticks)
        transfers = sum(tick.transfer_cost_usd for tick in result.ticks)
        assert trades == pytest.approx(sum(t.profit_usd for t in result.trades))
        assert transfers == pytest.approx(bot.stats.travel_cost_usd)
        assert sum(tick.net_profit_usd for tick in result.ticks) == pytest.approx(result.total_profit_usd)
        assert result.ticks[-1].running_net_usd == pytest.approx(result.total_profit_usd)

    def test_ticks_jsonl_names_gross_and_net(self, tmp_path):
        from arbsim.sim.engine import TickReport

        report = TickReport(
            index=0, timestamp=1.0, duration_seconds=1.0, routes_screened=1,
            routes_evaluated=1, trades=1, trade_profit_usd=4.39, pools_refreshed=1,
            books_fetched=1, transfer_cost_usd=1.0, running_net_usd=3.39,
        )
        with Checkpointer(tmp_path) as checkpointer:
            checkpointer.record_tick(report)
        row = json.loads(checkpointer.ticks_path.read_text(encoding="utf-8"))
        assert row["trade_profit_usd"] == pytest.approx(4.39)
        assert row["transfer_cost_usd"] == pytest.approx(1.0)
        assert row["net_profit_usd"] == pytest.approx(3.39)
        assert row["running_net_usd"] == pytest.approx(3.39)
        assert "profit_usd" not in row


# -- 7. dollars as the reader reads them ------------------------------------------


class TestDollarFormat:
    @pytest.mark.parametrize(
        "value, text",
        [(-0.8516, "-$0.85"), (5.1964, "$5.20"), (0.0, "$0.00"), (-0.004, "$0.00"),
         (1234.5, "$1,234.50"), (-6.048, "-$6.05")],
    )
    def test_two_decimals_sign_before_the_dollar(self, value, text):
        assert usd(value) == text

    def test_the_header_prints_them_so(self):
        bot = _bot_with_trades("BBB", [2.60, 2.5964], travel=6.048)
        text = render_summary(summarise(_result({bot.route.route_id: bot}), Config()))
        header = text.split("DISCOVERY FUNNEL")[0]
        assert "trade profit (gross)  $5.20" in header
        assert "inventory transfers   -$6.05" in header
        assert "simulated net profit  -$0.85" in header
        assert "$-" not in header


# -- 8. a quiet taker-only cycle is not a refused edge --------------------------


class TestQuietTakerCycles:
    def test_screen_and_evaluate_count_no_gap(self):
        config = _config(model_drift=True)
        assert config.strategy.taker_only
        bot = _bot(config)
        now = time.time()
        signal = bot.screen(_pool(2.0), top_bid=1.999, top_ask=2.001, bridge_price_usd=1.0, now=now)
        assert signal.reason == "no gap"
        out = bot.evaluate(_pool(2.0), _book(bid=1.99, ask=2.01), None, 1.0, now, price_source="chain")
        assert out == []
        assert bot.stats.no_gap_cycles == 2
        assert bot.stats.declined_unproven_edge == 0

    def test_the_report_labels_them_apart(self):
        config = Config()
        route = RouteSummary(route=make_route(), ticks=10, no_gap_cycles=35_216, declined_unproven_edge=3)
        token = TokenSummary(token="TKN", routes=[route], duration_hours=1.0, config=config)
        text = render_summary(RunSummary(tokens=[token], config=config, duration_seconds=3600.0, tick_count=600))
        assert "taker-only cycles with no gap to take     35,216" in text
        assert "maker quote refused: edge never shown          3" in text
        assert "DATA QUALITY (cycles discarded, never traded)" not in text
