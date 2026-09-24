"""The two engine-audit fix branches, joined: what neither could finish alone.

Each branch left work in files the other owned:

* counters the drift/impact branch added (sent under the floor, our swap
  reconciled or aged out, pooled and adverse drift draws, gas source and
  readings) and engine counters that never reached the report (transfer
  status changes, follow-up confirmations) had no report line, and the
  data-quality section still printed a "coin flip" count that is always 0;
* with one book memory per market, summing each route's book-level counts
  counted a market once per route on it;
* the bot built its memories without the relocation window from the
  config, and sized both sides of a quote by the thinner side of the book;
* a timing flake in the participation budget test (fixed in place, in
  ``tests/test_chain_confirmation.py``).
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from arbsim.cli import _confirmation_stats
from arbsim.config import Config
from arbsim.core.orderbook import Level, OrderBook
from arbsim.report.aggregate import RouteSummary, RunSummary, TokenSummary, summarise
from arbsim.report.render import render_summary
from arbsim.sim.bookmemory import BookMemory
from arbsim.sim.bot import RouteBot
from arbsim.sim.engine import SimulationEngine, SimulationResult
from arbsim.sim.portfolio import Inventory, compute_quote_sizes
from arbsim.sim.quoting import cex_depth_caps_usd

from .factories import make_pool, make_route
from .test_chain_confirmation import StubDex
from .test_conditional_drift import MutableKuCoin


def _config() -> Config:
    config = Config()
    config.capital.total_usd = 10_000.0
    config.capital.max_participation_rate = 0.0
    config.rotation.enabled = False
    config.execution.model_drift = False
    config.execution.model_own_impact = False
    return config


def _bot(config: Config, pair: str = "0xpair", **kwargs) -> RouteBot:
    pool = make_pool(price_native=2.0, price_usd=2.0, reserve_base=50_000_000.0)
    pool.pair_address = pair
    return RouteBot(make_route(pool=pool), config, **kwargs)


def _summary_with(config: Config, **fields) -> RunSummary:
    route = RouteSummary(route=make_route(), ticks=10, **fields)
    token = TokenSummary(token="TKN", routes=[route], duration_hours=1.0, config=config)
    return RunSummary(tokens=[token], config=config, duration_seconds=3600.0, tick_count=600)


# -- 1. every guard counter has a report line ------------------------------


class TestEveryCounterIsPrinted:
    def test_the_bots_new_counters_reach_the_summary(self):
        config = _config()
        bot = _bot(config)
        bot.stats.sent_below_floor = 3
        bot.stats.own_impact_reconciled = 5
        bot.stats.own_impact_expired = 7
        bot.drift.pooled_draws = 11
        bot.drift.adverse_draws = 13
        bot.gas_source = "chain"
        now = time.time()
        result = SimulationResult(bots={bot.route.route_id: bot}, started_at=now, ended_at=now + 60)
        route = summarise(result, config).tokens[0].routes[0]
        assert route.sent_below_floor == 3
        assert route.own_impact_reconciled == 5
        assert route.own_impact_expired == 7
        assert route.pooled_drift_draws == 11
        assert route.adverse_drift_draws == 13
        assert route.gas_source == "chain"
        row = route.as_dict()
        for key in (
            "own_impact_reconciled", "own_impact_expired", "pooled_drift_draws",
            "adverse_drift_draws", "gas_source", "book_market",
        ):
            assert key in row
        assert "symmetric_drift_draws" not in row

    def test_the_data_quality_section_prints_them(self):
        config = _config()
        text = render_summary(
            _summary_with(
                config,
                sent_below_floor=3,
                own_impact_reconciled=5,
                own_impact_expired=7,
                conditional_drift_draws=2,
                pooled_drift_draws=11,
                adverse_drift_draws=13,
            )
        )
        assert "sent, landed under the profit floor            3" in text
        assert "our swap dropped: price moved past it          5" in text
        assert "(aged out after decaying: 7)" in text
        assert "drift drawn from other routes' follow-ups     11" in text
        assert "drift charged adverse, no follow-ups yet      13" in text

    def test_own_samples_and_priced_cycles_are_printed(self):
        """Review of 2026-09-24: the follow-up line was labelled as the
        drift model's samples (2, where POP alone had 11), no route's own
        sample count was printed, and the impact line counted cycles that
        were never sent as trades."""
        config = _config()
        config.rpc.enabled = True
        summary = _summary_with(
            config, trades=1, conditional_drift_samples=11, conditional_drift_draws=4,
            impacted_trades=7, impacted_cycles=11,
        )
        summary.confirmation = {"enabled": True, "followup_confirmations": 2}
        text = render_summary(summary)
        assert "(drift samples, all routes: 11;" in text
        assert "the drift model's samples" not in text
        assert "OWN-N" in text
        assert "trades priced with our own swap in pool        7" in text
        assert "(cycles priced so, sent or not: 11)" in text
        assert "(route had none of its own; adverse only)" in text

    def test_the_coin_flip_line_is_gone(self):
        """It counted draws of a model that no longer exists: always 0."""
        text = render_summary(_summary_with(_config(), conditional_drift_draws=2))
        assert "coin flip" not in text
        assert "COND/FLIP" not in text

    def test_the_realism_table_splits_drift_draws_three_ways(self):
        config = _config()
        summary = _summary_with(
            config, trades=1, conditional_drift_draws=2, pooled_drift_draws=3,
            adverse_drift_draws=4,
        )
        text = render_summary(summary)
        assert "COND/POOL/ADV" in text
        assert "2/3/4" in text

    def test_gas_source_is_a_column_and_a_csv_field(self, tmp_path):
        from arbsim.report.render import write_outputs

        config = _config()
        summary = _summary_with(config, gas_source="chain")
        text = render_summary(summary)
        assert "GASFROM" in text
        result = SimulationResult(bots={}, started_at=0.0, ended_at=1.0)
        written = write_outputs(summary, result, tmp_path)
        routes_csv = written["routes"].read_text(encoding="utf-8")
        assert "gas_source" in routes_csv.splitlines()[0]
        assert "drift_own_samples" in routes_csv.splitlines()[0]
        assert ",chain," in routes_csv.splitlines()[1]


class TestEngineCountersReachTheReport:
    def _engine(self):
        return SimpleNamespace(
            confirmed_count=4,
            unconfirmed_skips=1,
            significant_divergences=0,
            unsupported_chain_routes=set(),
            unreadable_pool_routes=set(),
            confirmation_divergences=[0.0001],
            failed_ticks=0,
            followup_confirmations=17,
            transfer_status_changes=2,
            gas_read_failures=1,
            gas_readings={
                "base": {
                    "gas_usd": 0.0231234567, "gas_price_gwei": 0.0123,
                    "native_usd": 2500.0, "source": "chain", "at": 1.0,
                },
                "bsc": {
                    "gas_usd": 0.006, "gas_price_gwei": None,
                    "native_usd": None, "source": "table", "at": 1.0,
                },
            },
        )

    def test_confirmation_stats_carry_them(self):
        """cli._confirmation_stats dropped transfer_status_changes and
        followup_confirmations, so the report could never print them."""
        config = _config()
        rpc = SimpleNamespace(request_count=9, failure_count=0)
        stats = _confirmation_stats(config, self._engine(), rpc)
        assert stats["followup_confirmations"] == 17
        assert stats["transfer_status_changes"] == 2
        assert stats["gas_read_failures"] == 1
        assert stats["gas_readings"]["base"]["source"] == "chain"
        assert stats["gas_readings"]["base"]["gas_usd"] == pytest.approx(0.023123, abs=1e-6)
        assert stats["gas_readings"]["bsc"]["gas_price_gwei"] is None

    def test_the_chain_section_prints_them(self):
        config = _config()
        config.rpc.enabled = True
        rpc = SimpleNamespace(request_count=9, failure_count=0)
        summary = _summary_with(config, gas_source="chain")
        summary.confirmation = _confirmation_stats(config, self._engine(), rpc)
        text = render_summary(summary)
        assert "follow-up reads of an open gap             17" in text
        assert "exchange transfer status changes            2" in text
        assert "gas reads failed                            1" in text
        assert "routes by gas source                 chain 1, chain-stale 0, table 0, config 0" in text
        assert "base         $  0.0231  from chain" in text
        assert "bsc          $  0.0060  from table" in text

    def test_transfer_changes_print_with_the_chain_reader_off(self):
        """Transfer status comes from the exchange, not the chain."""
        summary = _summary_with(_config())
        summary.confirmation = {"enabled": False, "transfer_status_changes": 4}
        text = render_summary(summary)
        assert "CHAIN CONFIRMATION: DISABLED" in text
        assert "exchange transfer status changes            4" in text


# -- 2. book-memory counts, each market once -------------------------------


class TestBookLevelsCountedPerMarket:
    def test_two_routes_sharing_a_memory_count_it_once(self):
        config = _config()
        memories: dict[str, BookMemory] = {}
        a = _bot(config, pair="0xpoolA", book_memories=memories)
        b = _bot(config, pair="0xpoolB", book_memories=memories)
        assert a.book_memory is b.book_memory
        memory = a.book_memory
        memory.gone, memory.refilled, memory.held_unchanged, memory.relocated = 6, 2, 3, 4
        memory.relocation_hops = 9
        now = time.time()
        result = SimulationResult(
            bots={a.route.route_id: a, b.route.route_id: b}, started_at=now, ended_at=now + 60
        )
        summary = summarise(result, config)
        assert summary.book_level_totals() == {
            "gone": 6, "refilled": 2, "held": 3, "relocated": 4, "moves": 9,
        }
        assert summary.book_markets == {
            "TKN-USDT": {"gone": 6, "refilled": 2, "held": 3, "relocated": 4, "moves": 9}
        }
        text = render_summary(summary)
        assert "levels we took: gone / refilled / held         6 / 2 / 3" in text
        assert "(moved: 4 of them found again at the same size, still taken, over 9 moves" in text
        assert summary.as_dict()["book_levels"]["gone"] == 6

    def test_a_bridge_market_is_counted_too(self):
        """Bridge fills are remembered in the bridge market's memory, which
        no route reported."""
        config = _config()
        bot = _bot(config)
        bot.book_memory.gone = 1
        bot.memory_for("ETH-USDT").gone = 5
        now = time.time()
        result = SimulationResult(bots={bot.route.route_id: bot}, started_at=now, ended_at=now + 1)
        summary = summarise(result, config)
        assert summary.book_level_totals()["gone"] == 6
        assert set(summary.book_markets) == {"ETH-USDT", "TKN-USDT"}

    def test_private_memories_on_one_market_are_both_counted(self):
        config = _config()
        a = _bot(config, pair="0xpoolA")
        b = _bot(config, pair="0xpoolB")
        a.book_memory.gone = 2
        b.book_memory.gone = 3
        now = time.time()
        result = SimulationResult(
            bots={a.route.route_id: a, b.route.route_id: b}, started_at=now, ended_at=now + 1
        )
        assert summarise(result, config).book_level_totals()["gone"] == 5

    def test_a_summary_without_markets_dedupes_the_routes(self):
        """A report rebuilt from a saved run has only the route rows."""
        config = _config()
        routes = [
            RouteSummary(route=make_route(), book_market="TKN-USDT", book_levels_gone=6),
            RouteSummary(route=make_route(), book_market="TKN-USDT", book_levels_gone=6),
            RouteSummary(route=make_route(), book_market="OTH-USDT", book_levels_gone=1),
        ]
        token = TokenSummary(token="TKN", routes=routes, duration_hours=1.0, config=config)
        summary = RunSummary(tokens=[token], config=config, duration_seconds=1.0, tick_count=1)
        assert summary.book_level_totals()["gone"] == 7


# -- 3. the bot: relocation window from config, depth caps per side --------


class TestRelocationWindowReachesTheMemory:
    def test_a_bot_builds_its_memories_with_the_configured_window(self):
        config = _config()
        config.execution.book_memory_relocation_seconds = 45.0
        config.execution.book_memory_seconds = 90.0
        bot = _bot(config)
        assert bot.book_memory.relocation_seconds == 45.0
        assert bot.book_memory.ttl_seconds == 90.0
        assert bot.memory_for("ETH-USDT").relocation_seconds == 45.0

    def test_the_engines_shared_memories_use_it(self):
        config = Config()
        config.execution.book_memory_relocation_seconds = 0.0
        pool_a = make_pool(chain_id="base")
        pool_a.pair_address = "0xpoolA"
        pool_b = make_pool(chain_id="base")
        pool_b.pair_address = "0xpoolB"
        engine = SimulationEngine(
            routes=[make_route(pool=pool_a), make_route(pool=pool_b)],
            kucoin=MutableKuCoin({}, {}),
            dexscreener=StubDex(),
            config=config,
        )
        first, second = engine.bots.values()
        assert first.book_memory is second.book_memory
        assert engine.book_memories["TKN-USDT"].relocation_seconds == 0.0


def _lopsided_book() -> OrderBook:
    """Deep bids, a $2.07 wisp of an ask inside 50 bps of its touch."""
    return OrderBook(
        symbol="TKN-USDT",
        bids=(Level(2.059, 125.0), Level(1.90, 100_000.0)),
        asks=(Level(2.07, 1.0), Level(2.50, 1_000.0)),
        timestamp_ms=1,
    )


def _deep_inventory() -> Inventory:
    return Inventory(
        cex_settlement_usd=1e6, dex_token_usd=1e6, cex_token_usd=1e6,
        dex_quote_usd=1e6,
    )


class TestDepthCapPerSide:
    def test_a_pair_caps_each_side_by_the_side_it_walks(self):
        config = _config()
        inventory = _deep_inventory()
        sizes = compute_quote_sizes(make_route(), inventory, config, 1e9, (30.0, 400.0))
        assert sizes.bid_usd == pytest.approx(30.0)
        assert sizes.bid_constraint == "cex_depth"
        assert sizes.ask_usd == pytest.approx(min(400.0, config.capital.resolved_max_trade_usd()))

    def test_one_figure_still_caps_both(self):
        config = _config()
        inventory = _deep_inventory()
        sizes = compute_quote_sizes(make_route(), inventory, config, 1e9, 30.0)
        assert sizes.bid_usd == pytest.approx(30.0)
        assert sizes.ask_usd == pytest.approx(30.0)

    def test_a_sell_is_not_capped_by_a_thin_ask_side(self):
        """Selling at the exchange walks its bids ($257 at the touch); the
        $2 ask side is irrelevant to it, and one figure for both sides
        sized the sell at $2, under the minimum trade, so it never ran."""
        book = _lopsided_book()
        bid_cap, ask_cap = cex_depth_caps_usd(book, _config().strategy.max_cex_slippage)
        assert bid_cap == pytest.approx(2.07)
        assert ask_cap == pytest.approx(2.059 * 125.0)
        config = _config()
        bot = _bot(config)
        pool = make_pool(price_native=2.0, price_usd=2.0, reserve_base=50_000_000.0).to_pool()
        records = bot.evaluate(pool, book, None, 1.0, time.time())
        assert len(records) == 1
        assert records[0].notional_usd > 100.0
        assert records[0].notional_usd <= 2.059 * 125.0 + 1e-6
