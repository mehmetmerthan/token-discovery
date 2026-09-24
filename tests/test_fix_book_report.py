"""Fixes for the 2026-09-24 engine audit: report net of transfers, ROI on the
capital actually deployed, every guard printed, exchange depth measured from
the touch of the side walked, and a book memory that recognises a moved
order and keeps subtracting what it took from a level that grew.

Each test here failed on the audited build; the audit's reproduction tests
asserted the faulty behaviour these assert against.
"""

from __future__ import annotations

import json
import time

import pytest

from arbsim.config import Config
from arbsim.core.orderbook import Level, OrderBook
from arbsim.report.aggregate import _route_capacity, _summarise_route, summarise
from arbsim.report.render import render_summary, write_outputs
from arbsim.sim.bookmemory import BookMemory
from arbsim.sim.bot import RouteBot, TradeRecord
from arbsim.sim.engine import SimulationResult
from arbsim.sim.quoting import cex_depth_cap_usd, cex_depth_caps_usd

from .factories import make_book, make_chain_token, make_pool, make_route


def _trade(route, side: str = "bid", profit: float = 1.5, now: float | None = None) -> TradeRecord:
    return TradeRecord(
        route_id=route.route_id,
        token=route.token_symbol,
        strategy=route.strategy.value,
        style="taker",
        side=side,
        timestamp=now if now is not None else time.time(),
        notional_usd=300.0,
        profit_usd=profit,
        realised_spread_bps=profit / 300.0 * 10_000,
        spread_bps=120.0,
        dex_drift_bps=0.0,
        cex_drift_bps=0.0,
        aborted_reason="",
        costs={},
        legs=[],
    )


def _result(bots: dict, duration: float = 3_600.0) -> SimulationResult:
    now = time.time()
    return SimulationResult(bots=bots, started_at=now - duration, ended_at=now, config=Config())


def _bot_with_trades(token: str, profits: list[float], travel: float = 0.0, pair: str = "0xpair") -> RouteBot:
    pool = make_pool()
    pool.pair_address = pair
    route = make_route(pool=pool, token_symbol=token, cex_symbol=f"{token}-USDT")
    bot = RouteBot(route, Config())
    bot.last_book = make_book(mid=2.0, symbol=f"{token}-USDT")
    bot.stats.ticks = 100
    bot.spread_samples = [float(index) for index in range(100)]
    for profit in profits:
        bot.trades.append(_trade(route, profit=profit))
        bot.realised_profit_usd += profit
    bot.stats.travel_cost_usd = travel
    bot.realised_profit_usd -= travel
    return bot


# --- 1. the report is net of inventory transfers -----------------------------


def _audit_a_bot() -> tuple[RouteBot, Config]:
    """The audit's case: one trade that empties two buckets and pays to refill."""
    config = Config()
    config.capital.max_participation_rate = 0.0
    config.execution.model_drift = False
    config.rotation.patience_seconds = 0.0
    config.rotation.min_net_earnings_multiple = 0.0
    pool = make_pool(price_native=2.0, price_usd=2.0, reserve_base=50_000_000.0)
    route = make_route(pool=pool)
    route.quote_chain_token = make_chain_token(symbol="USDC", address="0xquote", withdrawal_fee=1.0)
    return RouteBot(route, config), config


class TestNetOfTransfers:
    def test_run_total_is_trades_less_transfers(self):
        bot, config = _audit_a_bot()
        now = time.time()
        book = OrderBook(
            symbol="TKN-USDT",
            bids=(Level(2.059, 125.0), Level(1.90, 100_000.0)),
            asks=(Level(2.07, 1_000.0), Level(2.10, 1_000.0)),
            timestamp_ms=1,
            sequence=0,
        )
        records = bot.evaluate(bot.route.pool.to_pool(), book, None, 1.0, now)
        assert len(records) == 1
        gross = records[0].profit_usd
        travel = bot.stats.travel_cost_usd
        assert travel > 0

        result = SimulationResult(
            bots={bot.route.route_id: bot}, started_at=now - 3600, ended_at=now, config=config
        )
        summary = summarise(result, config)
        assert summary.total_gross_profit_usd == pytest.approx(gross)
        assert summary.total_travel_cost_usd == pytest.approx(travel)
        assert summary.total_profit_usd == pytest.approx(gross - travel)
        # The report and the engine now agree on what the run earned.
        assert summary.total_profit_usd == pytest.approx(result.total_profit_usd)
        assert summary.tokens[0].profit_usd == pytest.approx(gross - travel)
        assert summary.tokens[0].best_route.gross_profit_usd == pytest.approx(gross)

        text = render_summary(summary)
        header = text.split("DISCOVERY FUNNEL")[0]
        assert f"trade profit (gross)  ${gross:,.2f}" in header
        assert f"inventory transfers   -${travel:,.2f}" in header
        assert f"simulated net profit  ${gross - travel:,.2f}" in header

    def test_report_json_carries_gross_transfers_and_net(self, tmp_path):
        bots = {}
        for token, travel in (("AAA", 0.0), ("BBB", 2.0)):
            bot = _bot_with_trades(token, [1.5, 1.5], travel=travel)
            bots[bot.route.route_id] = bot
        result = _result(bots)
        written = write_outputs(summarise(result, Config()), result, tmp_path)
        payload = json.loads(written["report"].read_text(encoding="utf-8"))
        assert payload["gross_profit_usd"] == pytest.approx(6.0)
        assert payload["travel_cost_usd"] == pytest.approx(2.0)
        assert payload["net_profit_usd"] == pytest.approx(4.0)
        assert payload["total_profit_usd"] == pytest.approx(4.0)
        by_token = {row["token"]: row for row in payload["tokens"]}
        assert by_token["BBB"]["gross_profit_usd"] == pytest.approx(3.0)
        assert by_token["BBB"]["travel_cost_usd"] == pytest.approx(2.0)
        assert by_token["BBB"]["net_profit_usd"] == pytest.approx(1.0)
        route_row = by_token["BBB"]["all_routes"][0]
        assert route_row["gross_profit_usd"] == pytest.approx(3.0)
        assert route_row["net_profit_usd"] == pytest.approx(1.0)
        assert route_row["travel_cost_usd"] == pytest.approx(2.0)

    def test_score_and_ranking_use_net(self):
        clean = _bot_with_trades("AAA", [1.5, 1.5], travel=0.0)
        taxed = _bot_with_trades("BBB", [1.5, 1.5], travel=2.5)
        summary = summarise(_result({b.route.route_id: b for b in (clean, taxed)}), Config())
        tokens = {token.token: token for token in summary.tokens}
        assert tokens["BBB"].realised_usd_per_hour == pytest.approx(0.5)
        assert tokens["AAA"].score() > tokens["BBB"].score()
        assert [token.token for token in summary.ranked()] == ["AAA", "BBB"]

    def test_verdict_does_not_call_a_net_loser_profitable(self):
        winner = _bot_with_trades("AAA", [1.5, 1.5], travel=0.0)
        loser = _bot_with_trades("MOG", [0.11], travel=2.50)
        summary = summarise(_result({b.route.route_id: b for b in (winner, loser)}), Config())
        text = render_summary(summary)
        verdict = text.split("VERDICT")[1]
        profitable_line = next(
            line for line in verdict.splitlines() if "turned a simulated profit" in line
        )
        assert "AAA" in profitable_line and "MOG" not in profitable_line
        eaten_line = next(
            line for line in verdict.splitlines() if "not after the transfers" in line
        )
        assert "MOG" in eaten_line

    def test_trade_table_shows_gross_transfers_and_net(self):
        bot = _bot_with_trades("BBB", [1.5, 1.5], travel=2.0)
        summary = summarise(_result({bot.route.route_id: bot}), Config())
        text = render_summary(summary)
        table = text.split("TOKENS THAT ACTUALLY TRADED")[1].split("REALISM")[0]
        header, _, row = table.strip().splitlines()[1:4]
        assert "GROSS$" in header and "TRAVEL$" in header and "NET$" in header
        assert "3.00" in row and "2.00" in row and "1.00" in row
        assert "3.000" not in row


# --- 2. ROI on every route's capital -----------------------------------------


class TestRoiCapital:
    def test_two_routes_hold_two_routes_of_capital(self):
        config = Config()
        bots = {}
        for pair in ("0xA", "0xB"):
            bot = _bot_with_trades("TKN", [5.0], pair=pair)
            bots[bot.route.route_id] = bot
        assert len(bots) == 2
        token = summarise(_result(bots), config).tokens[0]
        assert len(token.routes) == 2
        assert token.capital_usd == pytest.approx(2 * config.capital.total_usd)
        assert token.roi == pytest.approx(10.0 / 2_000.0)

    def test_one_route_is_unchanged(self):
        bot = _bot_with_trades("TKN", [5.0, 5.0])
        token = summarise(_result({bot.route.route_id: bot}), Config()).tokens[0]
        assert token.capital_usd == pytest.approx(1_000.0)
        assert token.roi == pytest.approx(10.0 / 1_000.0)


# --- 3. every guard has a report line ----------------------------------------


class TestGuardCounters:
    def test_below_floor_and_aborted_are_printed(self):
        bot = _bot_with_trades("AAA", [1.5])
        bot.stats.declined_below_floor = 5
        bot.stats.aborted_cycles = 2
        summary = summarise(_result({bot.route.route_id: bot}), Config())
        route = summary.tokens[0].routes[0]
        assert route.as_dict()["declined_below_floor"] == 5
        text = render_summary(summary)
        line = next(l for l in text.splitlines() if "under the profit floor, not booked" in l)
        assert line.split()[-1] == "5"
        line = next(l for l in text.splitlines() if "aborted during execution" in l)
        assert line.split()[-1] == "2"

    def test_sent_below_floor_is_printed_when_the_bot_counts_it(self):
        bot = _bot_with_trades("AAA", [1.5])
        bot.stats.sent_below_floor = 3
        summary = summarise(_result({bot.route.route_id: bot}), Config())
        assert summary.tokens[0].routes[0].as_dict()["sent_below_floor"] == 3
        line = next(
            l for l in render_summary(summary).splitlines()
            if "sent, landed under the profit floor" in l
        )
        assert line.split()[-1] == "3"

    def test_failed_cycles_are_printed(self):
        bot = _bot_with_trades("AAA", [1.5])
        summary = summarise(_result({bot.route.route_id: bot}), Config())
        summary.confirmation = {"enabled": True, "failed_cycles": 4}
        line = next(
            l for l in render_summary(summary).splitlines() if "whole cycles failed" in l
        )
        assert line.split()[-1] == "4"


# --- 4. exchange depth from the touch of the side walked ---------------------


def _wide_book() -> OrderBook:
    """Best bid 150 bps above a 2.00 pool with $1,015 behind it; spread 147 bps."""
    return OrderBook(
        symbol="TKN-USDT",
        bids=(Level(2.030, 500.0), Level(1.90, 100_000.0)),
        asks=(Level(2.060, 500.0), Level(2.10, 1_000.0)),
        timestamp_ms=1,
        sequence=0,
    )


def _depth_bot() -> RouteBot:
    config = Config()
    config.capital.max_participation_rate = 0.0
    config.execution.model_drift = False
    config.rotation.enabled = False
    pool = make_pool(price_native=2.0, price_usd=2.0, reserve_base=50_000_000.0)
    return RouteBot(make_route(pool=pool), config)


class TestDepthFromTheTouch:
    def test_each_side_is_measured_from_its_own_touch(self):
        bid_cap, ask_cap = cex_depth_caps_usd(_wide_book(), 0.005)
        # Our bid walks the asks: 500 at 2.060; 2.10 is 194 bps past the touch.
        assert bid_cap == pytest.approx(500 * 2.060)
        # Our ask walks the bids: 500 at 2.030; 1.90 is 640 bps below it.
        assert ask_cap == pytest.approx(500 * 2.030)
        assert cex_depth_cap_usd(_wide_book(), 0.005) == pytest.approx(500 * 2.030)

    def test_a_wide_book_is_traded(self):
        """The audit: a 147 bps book sized to $0 and never traded."""
        bot = _depth_bot()
        pool = make_pool(price_native=2.0, price_usd=2.0, reserve_base=50_000_000.0).to_pool()
        records = bot.evaluate(pool, _wide_book(), None, 1.0, time.time())
        assert len(records) == 1
        assert records[0].side == "buy_dex_sell_cex"
        assert records[0].profit_usd > 1.0

    def test_route_capacity_is_the_side_walked(self):
        book = OrderBook(
            symbol="TKN-USDT",
            bids=(Level(2.00, 10_000.0),),  # $20,000 for a route that sells
            asks=(Level(2.03, 10.0),),       # $20.30 for one that buys
            timestamp_ms=1,
            sequence=0,
        )
        config = Config()
        seller = _bot_with_trades("TKN", [])
        seller.last_book = book
        seller.trades.append(_trade(seller.route, side="ask"))
        buyer = _bot_with_trades("TKN", [])
        buyer.last_book = book
        buyer.trades.append(_trade(buyer.route, side="bid"))
        nominal = config.capital.resolved_max_trade_usd()
        assert _route_capacity(seller, config, nominal) == pytest.approx(nominal)
        assert _route_capacity(buyer, config, nominal) == pytest.approx(20.30)
        summary = _summarise_route(seller, config)
        assert summary.cex_depth_ask_usd == pytest.approx(20_000.0)
        assert summary.cex_depth_bid_usd == pytest.approx(20.30)
        # Taker trades record their direction rather than a quote side.
        taker = _bot_with_trades("TKN", [])
        taker.last_book = book
        taker.trades.append(_trade(taker.route, side="buy_cex_sell_dex"))
        assert _route_capacity(taker, config, nominal) == pytest.approx(20.30)
        taker.trades[0] = _trade(taker.route, side="buy_dex_sell_cex")
        assert _route_capacity(taker, config, nominal) == pytest.approx(nominal)

    def test_an_untraded_route_is_sized_by_the_side_it_screened(self):
        """Review of 2026-09-24: after the drift merge the fallback read
        ``gap_direction``, which evaluation resets, so a route that screened
        a sell-side gap five times and never traded was sized by the asks
        ($300) where the bids it would walk hold $20.30."""
        bot = _depth_bot()
        pool = make_pool(price_native=2.0, price_usd=2.0, reserve_base=50_000_000.0).to_pool()
        now = time.time()
        for step in range(5):
            bot.screen(pool, top_bid=2.03, top_ask=2.06, bridge_price_usd=1.0, now=now + 6 * step)
        bot.last_book = OrderBook(
            symbol="TKN-USDT",
            bids=(Level(2.03, 10.0), Level(1.50, 100_000.0)),
            asks=(Level(2.06, 10_000.0),),
            timestamp_ms=1,
            sequence=0,
        )
        config = bot.config
        nominal = config.capital.resolved_max_trade_usd()
        assert not bot.trades and bot.gap_direction == 0
        assert bot.screen_direction == 1
        assert _route_capacity(bot, config, nominal) == pytest.approx(2.03 * 10.0)
        for step in range(5, 8):
            bot.screen(pool, top_bid=1.94, top_ask=1.97, bridge_price_usd=1.0, now=now + 6 * step)
        assert bot.screen_direction == -1
        assert _route_capacity(bot, config, nominal) == pytest.approx(nominal)


# --- 5. book memory: moved orders and growth after the window ----------------


def _bid_book(top_price: float = 2.059, top_size: float = 125.0, sequence: int = 0, extra=()) -> OrderBook:
    return OrderBook(
        symbol="TKN-USDT",
        bids=tuple(sorted((Level(top_price, top_size), *extra, Level(1.90, 100_000.0)),
                          key=lambda level: -level.price)),
        asks=(Level(2.07, 1_000.0), Level(2.10, 1_000.0)),
        timestamp_ms=1,
        sequence=sequence,
    )


def _memory_bot(ttl: float = 120.0) -> RouteBot:
    config = Config()
    config.capital.total_usd = 10_000.0
    config.capital.max_participation_rate = 0.0
    config.execution.model_book_memory = True
    config.execution.book_memory_seconds = ttl
    config.execution.model_own_impact = False
    config.execution.model_drift = False
    config.rotation.enabled = False
    pool = make_pool(price_native=2.0, price_usd=2.0, reserve_base=50_000_000.0)
    return RouteBot(make_route(pool=pool), config)


def _pool(price: float):
    return make_pool(price_native=price, price_usd=price, reserve_base=50_000_000.0).to_pool()


class TestMovedOrder:
    def test_an_order_moved_one_tick_is_not_eaten_again(self):
        """The audit's case C: $257.38 taken, then taken again one tick lower."""
        bot = _memory_bot()
        now = time.time()
        one = bot.evaluate(_pool(2.0), _bid_book(2.059, 125.0), None, 1.0, now)
        two = bot.evaluate(_pool(2.01), _bid_book(2.058, 125.0), None, 1.0, now + 6.0)
        assert len(one) == 1
        assert two == []
        assert bot.book_memory.gone == 1
        assert bot.book_memory.relocated == 1
        text = render_summary(summarise(
            SimulationResult(bots={bot.route.route_id: bot}, started_at=now - 60,
                             ended_at=now + 6, config=bot.config),
            bot.config,
        ))
        assert "(moved: 1 of them found again at the same size, still taken, over 1 moves" in text

    def test_an_order_walked_down_the_book_is_followed(self):
        """The re-scan: one POP ask walked down a tick every ten seconds."""
        memory = BookMemory(ttl_seconds=120.0, relocation_seconds=300.0)
        book = _bid_book(2.059, 125.0)
        memory.record("TKN-USDT", "bids", book.sell_base(125.0), now=0.0, book=book)
        for step in range(1, 9):
            price = round(2.059 - 0.001 * step, 6)
            effective = memory.effective(_bid_book(price, 125.0), now=10.0 * step)
            assert effective.best_bid == pytest.approx(1.90)
        # One level taken, one level moved: eight hops are counted apart.
        assert memory.gone == 1
        assert memory.relocated == 1
        assert memory.relocation_hops == 8

    def test_a_same_size_grid_reads_as_one_level_not_a_hundred(self):
        """Review of 2026-09-24: one 100-token level taken from a maker's
        same-size grid re-quoted for 600 s read 'gone 100, moved 100'."""
        def grid(top):
            return OrderBook(
                symbol="TKN-USDT",
                bids=tuple(Level(round(top - 0.001 * i, 6), 100.0) for i in range(5)),
                asks=(Level(2.2, 1_000.0),),
                timestamp_ms=1,
                sequence=0,
            )
        memory = BookMemory(ttl_seconds=120.0, relocation_seconds=300.0)
        book = grid(2.050)
        memory.record("TKN-USDT", "bids", book.sell_base(100.0), now=0.0, book=book)
        top = 2.050
        for step in range(1, 101):
            top = round(top + (0.006 if (step // 10) % 2 == 0 else -0.006), 6)
            effective = memory.effective(grid(top), now=6.0 * step)
        assert memory.gone == 1 and memory.relocated == 1
        assert memory.relocation_hops == 100
        assert sum(level.size for level in effective.bids) == pytest.approx(400.0)

    def test_an_order_that_blinks_out_and_returns_in_place_is_the_same_order(self):
        """Review of 2026-09-24, case 1: 125 @ 2.059 taken, one snapshot
        without it, then 125 @ 2.059 again. The analysers' signature rule
        refuses it; the engine skipped the entry's own price and ate it."""
        memory = BookMemory(ttl_seconds=120.0, relocation_seconds=300.0)
        book = _bid_book(2.059, 125.0)
        memory.record("TKN-USDT", "bids", book.sell_base(125.0), now=0.0, book=book)
        gone = OrderBook("TKN-USDT", (Level(1.90, 100_000.0),), book.asks, 1, 0)
        memory.effective(gone, now=6.0)
        back = memory.effective(_bid_book(2.059, 125.0), now=12.0)
        assert back.best_bid == pytest.approx(1.90)
        assert memory.gone == 1 and memory.relocated == 1

    def test_an_order_that_moves_onto_a_price_just_vacated_is_found(self):
        """Case 2: 40 @ 2.058 leaves and our 125 moves there in the same
        interval. The price was in the previous snapshot, but not at that
        size, so the level is new."""
        memory = BookMemory(ttl_seconds=120.0, relocation_seconds=300.0)
        book = _bid_book(2.059, 125.0, extra=(Level(2.058, 40.0),))
        memory.record("TKN-USDT", "bids", book.sell_base(125.0), now=0.0, book=book)
        moved = memory.effective(_bid_book(2.058, 125.0), now=6.0)
        assert moved.best_bid == pytest.approx(1.90)
        assert memory.relocated == 1

    def test_a_partial_take_follows_the_order(self):
        memory = BookMemory()
        book = _bid_book(2.059, 125.0)
        memory.record("TKN-USDT", "bids", book.sell_base(100.0), now=0.0, book=book)
        effective = memory.effective(_bid_book(2.058, 125.0), now=6.0)
        assert effective.bids[0].price == pytest.approx(2.058)
        assert effective.bids[0].size == pytest.approx(25.0)

    def test_the_match_is_one_to_one(self):
        """Two new levels of the same size: one is our order, one is new."""
        memory = BookMemory()
        book = _bid_book(2.059, 125.0)
        memory.record("TKN-USDT", "bids", book.sell_base(125.0), now=0.0, book=book)
        effective = memory.effective(
            _bid_book(2.058, 125.0, extra=(Level(2.057, 125.0),)), now=6.0
        )
        assert memory.relocated == 1
        crossing = [level for level in effective.bids if level.price > 2.0]
        assert len(crossing) == 1
        assert crossing[0].size == pytest.approx(125.0)

    def test_a_level_already_standing_is_someone_elses(self):
        memory = BookMemory()
        book = _bid_book(2.059, 125.0, extra=(Level(2.050, 125.0),))
        memory.record("TKN-USDT", "bids", book.sell_base(125.0), now=0.0, book=book)
        effective = memory.effective(_bid_book(2.050, 125.0), now=6.0)
        assert memory.relocated == 0
        assert effective.bids[0].price == pytest.approx(2.050)
        assert effective.bids[0].size == pytest.approx(125.0)

    def test_a_different_size_is_new_liquidity(self):
        memory = BookMemory()
        book = _bid_book(2.059, 125.0)
        memory.record("TKN-USDT", "bids", book.sell_base(125.0), now=0.0, book=book)
        effective = memory.effective(_bid_book(2.058, 125.5), now=6.0)
        assert memory.relocated == 0
        assert effective.bids[0].size == pytest.approx(125.5)

    def test_after_the_window_a_reappearance_is_new_liquidity(self):
        memory = BookMemory(relocation_seconds=300.0)
        book = _bid_book(2.059, 125.0)
        memory.record("TKN-USDT", "bids", book.sell_base(125.0), now=0.0, book=book)
        gone = OrderBook("TKN-USDT", (Level(1.90, 100_000.0),), book.asks, 1, 0)
        memory.effective(gone, now=6.0)
        effective = memory.effective(_bid_book(2.058, 125.0), now=6.0 + 301.0)
        assert memory.relocated == 0
        assert effective.bids[0].size == pytest.approx(125.0)

    def test_inside_the_window_a_later_reappearance_is_the_same_order(self):
        memory = BookMemory(relocation_seconds=300.0)
        book = _bid_book(2.059, 125.0)
        memory.record("TKN-USDT", "bids", book.sell_base(125.0), now=0.0, book=book)
        gone = OrderBook("TKN-USDT", (Level(1.90, 100_000.0),), book.asks, 1, 0)
        memory.effective(gone, now=6.0)
        effective = memory.effective(_bid_book(2.058, 125.0), now=200.0)
        assert memory.relocated == 1
        assert effective.best_bid == pytest.approx(1.90)

    def test_zero_window_restores_the_price_keyed_memory(self):
        memory = BookMemory(relocation_seconds=0.0)
        book = _bid_book(2.059, 125.0)
        memory.record("TKN-USDT", "bids", book.sell_base(125.0), now=0.0, book=book)
        effective = memory.effective(_bid_book(2.058, 125.0), now=6.0)
        assert effective.bids[0].size == pytest.approx(125.0)

    def test_the_config_key_defaults_to_the_analysers_window(self):
        assert Config().execution.book_memory_relocation_seconds == pytest.approx(300.0)
        assert Config.load("config.yaml").execution.book_memory_relocation_seconds == (
            pytest.approx(300.0)
        )
        assert BookMemory().relocation_seconds == pytest.approx(300.0)

    def test_the_sequence_refusal_still_stands(self):
        bot = _memory_bot()
        now = time.time()
        one = bot.evaluate(_pool(2.0), _bid_book(sequence=5), None, 1.0, now)
        two = bot.evaluate(_pool(2.01), _bid_book(sequence=5), None, 1.0, now + 6.0)
        assert len(one) == 1 and two == []
        assert bot.stats.declined_book_unchanged == 1


class TestGrowthAfterTheWindow:
    def test_one_token_of_growth_frees_one_token(self):
        """The audit's case D: 126 at 2.059 after the window freed all 125."""
        bot = _memory_bot(ttl=3.0)
        bot.book_memory.ttl_seconds = 3.0
        now = time.time()
        one = bot.evaluate(_pool(2.0), _bid_book(2.059, 125.0), None, 1.0, now)
        assert len(one) == 1
        held = bot.evaluate(_pool(2.0102), _bid_book(2.059, 125.0), None, 1.0, now + 10.0)
        assert held == []
        two = bot.evaluate(_pool(2.0102), _bid_book(2.059, 126.0), None, 1.0, now + 16.0)
        assert bot.book_memory.refilled == 1
        # Only the one new token at 2.059 ($2.06) is there to take, which is
        # under the profit floor, so nothing is booked on it.
        assert all(record.notional_usd < 126.0 * 2.059 * 0.5 for record in two)
        effective = bot.book_memory.effective(_bid_book(2.059, 126.0), now + 17.0)
        assert effective.bids[0].price == pytest.approx(2.059)
        assert effective.bids[0].size == pytest.approx(1.0)

    def test_the_level_is_counted_refilled_once(self):
        memory = BookMemory(ttl_seconds=10.0)
        book = _bid_book(2.059, 125.0)
        memory.record("TKN-USDT", "bids", book.sell_base(100.0), now=0.0, book=book)
        for moment in (11.0, 20.0, 30.0):
            effective = memory.effective(_bid_book(2.059, 500.0), now=moment)
            assert effective.bids[0].size == pytest.approx(400.0)
        assert memory.refilled == 1
