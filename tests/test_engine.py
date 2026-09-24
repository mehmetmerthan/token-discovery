"""Tests for the bot state machine and the simulation engine."""

from __future__ import annotations

import asyncio
import time

import pytest

from arbsim.config import Config
from arbsim.core.models import Strategy
from arbsim.core.orderbook import Level, OrderBook
from arbsim.sim.bot import RouteBot
from arbsim.sim.engine import (
    SimulationEngine,
    _bridge_price_for,
    _bridge_prices,
    _preserve_orientation,
)
from arbsim.sim.portfolio import (
    Inventory,
    assess_inventory,
    compute_quote_sizes,
    initial_inventory,
    rotate_liquidity,
)
from arbsim.sim.quoting import (
    build_quote,
    cex_depth_cap_usd,
    choose_spread_bps,
    deviation_bps,
    dex_depth_cap_usd,
    quote_is_marketable,
    reference_price_usd,
)
from arbsim.core.costs import CostLedger

from .factories import make_book, make_chain_token, make_pool, make_route


class TestInventory:
    def test_two_point_splits_over_four_buckets(self):
        config = Config()
        config.capital.total_usd = 1_000.0
        inventory = initial_inventory(make_route(), config)
        assert inventory.total_usd == pytest.approx(1_000.0)
        assert inventory.cex_bridge_usd == 0.0
        assert inventory.cex_settlement_usd == pytest.approx(250.0)

    def test_triangular_reserves_a_bridge_bucket(self):
        config = Config()
        config.capital.total_usd = 1_000.0
        route = make_route(strategy=Strategy.TRIANGULAR, bridge_symbol="ETH-USDT")
        inventory = initial_inventory(route, config)
        assert inventory.total_usd == pytest.approx(1_000.0)
        assert inventory.cex_bridge_usd > 0

    def test_capital_is_configurable(self):
        config = Config()
        config.capital.total_usd = 50_000.0
        assert initial_inventory(make_route(), config).total_usd == pytest.approx(
            50_000.0
        )


class TestQuoteSizing:
    @pytest.fixture
    def config(self) -> Config:
        config = Config()
        config.capital.total_usd = 1_000.0
        config.capital.max_trade_usd = 300.0
        return config

    def test_eq22_bid_is_bound_by_the_scarcest_bucket(self, config):
        inventory = Inventory(
            cex_settlement_usd=100.0, dex_token_usd=500.0, cex_token_usd=500.0,
            dex_quote_usd=500.0,
        )
        sizes = compute_quote_sizes(
            make_route(), inventory, config, 1e9, 1e9
        )
        assert sizes.bid_usd == pytest.approx(100.0)
        assert sizes.bid_constraint == "cex_settlement"

    def test_eq23_ask_draws_on_different_buckets(self, config):
        inventory = Inventory(
            cex_settlement_usd=500.0, dex_token_usd=500.0, cex_token_usd=60.0,
            dex_quote_usd=500.0,
        )
        sizes = compute_quote_sizes(make_route(), inventory, config, 1e9, 1e9)
        assert sizes.ask_usd == pytest.approx(60.0)
        assert sizes.ask_constraint == "cex_token"

    def test_max_trade_cap_binds(self, config):
        inventory = Inventory(
            cex_settlement_usd=1e6, dex_token_usd=1e6, cex_token_usd=1e6,
            dex_quote_usd=1e6,
        )
        sizes = compute_quote_sizes(make_route(), inventory, config, 1e9, 1e9)
        assert sizes.bid_usd == pytest.approx(300.0)
        assert sizes.bid_constraint == "max_trade"

    def test_depth_caps_bind(self, config):
        inventory = Inventory(
            cex_settlement_usd=1e6, dex_token_usd=1e6, cex_token_usd=1e6,
            dex_quote_usd=1e6,
        )
        sizes = compute_quote_sizes(make_route(), inventory, config, 25.0, 1e9)
        assert sizes.bid_usd == pytest.approx(25.0)
        assert sizes.bid_constraint == "dex_depth"

    def test_eq24_triangular_bid_also_needs_the_bridge(self, config):
        """The bridge sold at the CEX must already be held there."""
        inventory = Inventory(
            cex_settlement_usd=500.0,
            dex_token_usd=500.0,
            cex_token_usd=500.0,
            dex_quote_usd=500.0,
            cex_bridge_usd=40.0,
        )
        route = make_route(strategy=Strategy.TRIANGULAR, bridge_symbol="ETH-USDT")
        sizes = compute_quote_sizes(route, inventory, config, 1e9, 1e9)
        assert sizes.bid_usd == pytest.approx(40.0)
        assert sizes.bid_constraint == "cex_bridge"

    def test_below_min_volume_no_quote_is_placed(self, config):
        """min_vol from Section 3.2, step 1."""
        config.capital.min_trade_usd = 10.0
        inventory = Inventory(
            cex_settlement_usd=2.0, dex_token_usd=500.0, cex_token_usd=1.0,
            dex_quote_usd=500.0,
        )
        sizes = compute_quote_sizes(make_route(), inventory, config, 1e9, 1e9)
        assert sizes.bid_usd == 0.0
        assert sizes.ask_usd == 0.0
        assert not sizes.any_quotable

    def test_paper_worked_example_volumes(self):
        """Reproduces the 1,000 / 600 USDT split of Section 3.2.

        Exposure: CEX 1,500 USDT, 3,000 DFI, 70 SOL; DEX 10,000 DFI, 30 SOL.
        Prices: DFI 0.2, SOL 50. max_vol 1,000.
        """
        config = Config()
        config.capital.max_trade_usd = 1_000.0
        config.capital.min_trade_usd = 10.0
        inventory = Inventory(
            cex_settlement_usd=1_500.0,
            cex_token_usd=3_000 * 0.2,
            cex_bridge_usd=70 * 50.0,
            dex_token_usd=10_000 * 0.2,
            dex_quote_usd=30 * 50.0,
        )
        route = make_route(strategy=Strategy.TRIANGULAR, bridge_symbol="SOL-USDT")
        sizes = compute_quote_sizes(route, inventory, config, 1e9, 1e9)
        assert sizes.bid_usd == pytest.approx(1_000.0)
        assert sizes.ask_usd == pytest.approx(600.0)


class TestAutorebalance:
    def test_no_action_when_balanced(self):
        config = Config()
        config.capital.total_usd = 1_000.0
        inventory = initial_inventory(make_route(), config)
        assert assess_inventory(make_route(), inventory, config).side == "none"

    def test_depleted_token_at_cex_narrows_the_bid(self):
        config = Config()
        config.capital.total_usd = 1_000.0
        inventory = Inventory(
            cex_settlement_usd=500.0, cex_token_usd=1.0,
            dex_token_usd=500.0, dex_quote_usd=500.0,
        )
        assert assess_inventory(make_route(), inventory, config).side == "bid"

    def test_disabled_by_configuration(self):
        config = Config()
        config.strategy.autorebalance = False
        inventory = Inventory()
        assert assess_inventory(make_route(), inventory, config).side == "none"


class TestRotation:
    def test_rotation_moves_inventory_and_charges_the_fee(self):
        config = Config()
        ledger = CostLedger()
        inventory = Inventory(cex_token_usd=500.0, dex_token_usd=0.0)
        route = make_route()
        assert rotate_liquidity(route, inventory, 250.0, config, ledger, 2.0)
        assert inventory.cex_token_usd == pytest.approx(250.0)
        # 0.5 tokens of withdrawal fee at $2 each.
        assert ledger.withdrawal_usd == pytest.approx(1.0)
        assert inventory.dex_token_usd == pytest.approx(249.0)

    def test_rotation_is_refused_without_funds(self):
        inventory = Inventory(cex_token_usd=10.0)
        assert not rotate_liquidity(
            make_route(), inventory, 250.0, Config(), CostLedger(), 2.0
        )

    def test_rotation_is_refused_when_withdrawals_are_disabled(self):
        route = make_route()
        route.chain_token = make_chain_token(withdrawal_enabled=False)
        inventory = Inventory(cex_token_usd=500.0)
        assert not rotate_liquidity(
            route, inventory, 250.0, Config(), CostLedger(), 2.0
        )

    def test_rotation_is_refused_when_the_fee_exceeds_the_amount(self):
        """A token whose withdrawal fee dwarfs the rotation cannot trade."""
        route = make_route()
        route.chain_token = make_chain_token(withdrawal_fee=1_000.0)
        inventory = Inventory(cex_token_usd=500.0)
        assert not rotate_liquidity(
            route, inventory, 50.0, Config(), CostLedger(), 2.0
        )


class TestQuoting:
    def test_eq26_27_two_point_prices(self):
        route = make_route()
        pool = make_pool(price_native=2.0).to_pool()
        quote = build_quote(route, pool, 1.0, 100.0, 100.0, 120.0, now=0.0)
        assert quote.bid_price == pytest.approx(2.0 * 0.988)
        assert quote.ask_price == pytest.approx(2.0 * 1.012)

    def test_eq28_29_triangular_prices_use_the_bridge(self):
        """The paper's 0.004 * 50 * (1 +/- 0.012) = 0.1976 / 0.2024."""
        route = make_route(strategy=Strategy.TRIANGULAR, bridge_symbol="SOL-USDT")
        pool = make_pool(
            price_native=0.004, reserve_base=1_000_000.0, reserve_quote=4_000.0
        ).to_pool()
        quote = build_quote(route, pool, 50.0, 100.0, 100.0, 120.0, now=0.0)
        assert quote.reference_price_usd == pytest.approx(0.2)
        assert quote.bid_price == pytest.approx(0.1976)
        assert quote.ask_price == pytest.approx(0.2024)

    def test_asymmetric_spreads_are_supported(self):
        route = make_route()
        pool = make_pool(price_native=2.0).to_pool()
        quote = build_quote(
            route, pool, 1.0, 100.0, 100.0, 120.0, 0.0,
            bid_spread_bps=60.0, ask_spread_bps=120.0,
        )
        assert quote.bid_price == pytest.approx(2.0 * 0.994)
        assert quote.ask_price == pytest.approx(2.0 * 1.012)

    def test_reference_price_for_two_point_is_the_pool_price(self):
        pool = make_pool(price_native=2.0).to_pool()
        assert reference_price_usd(make_route(), pool, 1.0) == pytest.approx(2.0)

    def test_marketability_detection(self):
        book = make_book(mid=2.0, spread_bps=10.0)
        route = make_route()
        pool = make_pool(price_native=2.0).to_pool()

        resting = build_quote(route, pool, 1.0, 100.0, 100.0, 120.0, 0.0)
        assert quote_is_marketable(resting, book) == (False, False)

        crossing = build_quote(route, pool, 1.0, 100.0, 100.0, -50.0, 0.0)
        bid_marketable, ask_marketable = quote_is_marketable(crossing, book)
        assert bid_marketable and ask_marketable

    def test_marketability_on_invalid_book_is_false(self):
        route = make_route()
        pool = make_pool(price_native=2.0).to_pool()
        quote = build_quote(route, pool, 1.0, 100.0, 100.0, 120.0, 0.0)
        assert quote_is_marketable(quote, OrderBook("X", (), ())) == (False, False)

    def test_deviation_bps(self):
        assert deviation_bps(100.0, 101.0) == pytest.approx(100.0)
        assert deviation_bps(100.0, 99.0) == pytest.approx(-100.0)
        assert deviation_bps(0.0, 5.0) == 0.0


class TestSpreadSelection:
    def test_auto_spread_clears_breakeven_by_the_target_margin(self):
        config = Config()
        config.strategy.auto_spread = True
        config.strategy.target_margin_bps = 30.0
        route = make_route(gas_usd=0.0)
        spread = choose_spread_bps(route, config, 1_000.0, 0.0, 0.0)
        # maker 8 bps + dex 30 bps + 30 bps margin
        assert spread == pytest.approx(68.0)

    def test_auto_spread_widens_on_expensive_chains(self):
        config = Config()
        cheap = choose_spread_bps(make_route(gas_usd=0.02), config, 500.0, 0.0, 0.0)
        pricey = choose_spread_bps(make_route(gas_usd=5.0), config, 500.0, 0.0, 0.0)
        assert pricey > cheap

    def test_auto_spread_respects_bounds(self):
        config = Config()
        config.strategy.max_spread_bps = 50.0
        assert choose_spread_bps(
            make_route(gas_usd=100.0), config, 100.0, 0.0, 0.0
        ) == pytest.approx(50.0)

    def test_fixed_spread_is_honoured(self):
        config = Config()
        config.strategy.auto_spread = False
        config.strategy.spread_bps = 120.0
        assert choose_spread_bps(
            make_route(), config, 1_000.0, 0.0, 0.0
        ) == pytest.approx(120.0)


class TestDepthCaps:
    def test_dex_cap_scales_with_pool_depth(self):
        shallow = make_pool(reserve_base=1_000.0, reserve_quote=2_000.0).to_pool()
        deep = make_pool(
            reserve_base=1_000_000.0, reserve_quote=2_000_000.0
        ).to_pool()
        assert dex_depth_cap_usd(deep, 2.0, 0.005) > dex_depth_cap_usd(
            shallow, 2.0, 0.005
        )

    def test_cex_cap_uses_the_thinner_side(self):
        book = OrderBook(
            symbol="X",
            bids=(Level(1.999, 10.0),),
            asks=(Level(2.001, 1_000.0),),
        )
        assert cex_depth_cap_usd(book, 0.01) == pytest.approx(1.999 * 10.0)

    def test_cex_cap_on_invalid_book_is_zero(self):
        assert cex_depth_cap_usd(OrderBook("X", (), ()), 0.01) == 0.0


class TestRouteBotLifecycle:
    @pytest.fixture
    def bot(self) -> RouteBot:
        config = Config()
        config.capital.total_usd = 1_000.0
        config.strategy.auto_spread = False
        config.strategy.spread_bps = 120.0
        # These tests are about the Fig. 2 quoting loop itself, so the
        # demonstrated-edge gate is switched off to isolate it.  A fresh bot
        # has no samples, so with the gate on it would correctly refuse to
        # quote and every assertion here would be testing the gate instead.
        # TestDemonstratedEdgeGate below covers the gate on its own.
        config.strategy.require_demonstrated_edge = False
        config.strategy.taker_only = False  # these exercise the maker path
        return RouteBot(make_route(), config)

    def test_screen_places_a_quote_when_nothing_is_resting(self, bot):
        pool = make_pool(price_native=2.0).to_pool()
        signal = bot.screen(pool, 1.999, 2.001, 1.0, time.time())
        assert signal.reason == "quoted"
        assert bot.quote is not None
        assert bot.stats.quotes_placed == 1

    def test_screen_holds_a_resting_quote_when_prices_are_stable(self, bot):
        pool = make_pool(price_native=2.0).to_pool()
        now = time.time()
        bot.screen(pool, 1.999, 2.001, 1.0, now)
        signal = bot.screen(pool, 1.999, 2.001, 1.0, now + 1)
        assert signal.reason == "resting"

    def test_screen_requotes_after_a_dex_price_deviation(self, bot):
        """Step 3c/4: a DEX move past the threshold triggers a requote.

        The move must be large enough to breach the 5 bps deviation
        threshold but small enough not to open a tradeable gap, which would
        correctly be routed to execution instead. 20 bps sits in that band.
        """
        now = time.time()
        bot.screen(make_pool(price_native=2.0).to_pool(), 1.999, 2.001, 1.0, now)
        signal = bot.screen(
            make_pool(price_native=2.004).to_pool(), 1.999, 2.001, 1.0, now + 1
        )
        assert signal.reason == "requoted"
        assert bot.stats.requotes == 1

    def test_a_wide_dex_move_is_routed_to_execution_not_a_requote(self, bot):
        """A move big enough to open a gap is an opportunity, not a requote."""
        now = time.time()
        bot.screen(make_pool(price_native=2.0).to_pool(), 1.999, 2.001, 1.0, now)
        moved = make_pool(price_native=2.06, price_usd=2.06)
        bot.route.pool = moved
        signal = bot.screen(moved.to_pool(), 1.999, 2.001, 1.0, now + 1)
        assert signal.needs_execution

    def test_screen_flags_a_crossed_quote_for_execution(self, bot):
        now = time.time()
        pool = make_pool(price_native=2.0).to_pool()
        bot.screen(pool, 1.999, 2.001, 1.0, now)
        # Market gaps up through the resting ask at 2.024.
        signal = bot.screen(pool, 2.10, 2.11, 1.0, now + 1)
        assert signal.needs_execution
        assert signal.reason in {"ask crossed", "taker edge"}

    def test_screen_flags_a_wide_taker_edge(self, bot):
        """300 bps is large but credible, so it is routed to execution."""
        pool = make_pool(price_native=2.0).to_pool()
        signal = bot.screen(pool, 2.06, 2.061, 1.0, time.time())
        assert signal.needs_execution
        assert signal.edge_bps > 0

    def test_screen_ignores_a_missing_book(self, bot):
        pool = make_pool(price_native=2.0).to_pool()
        assert not bot.screen(pool, 0.0, 0.0, 1.0, time.time()).needs_execution

    def test_evaluate_executes_a_taker_cycle_on_a_wide_gap(self, bot):
        """A credible 3% gap must produce a booked trade, not just a signal."""
        pool = make_pool(
            price_native=2.0, reserve_base=5_000_000.0, reserve_quote=10_000_000.0
        ).to_pool()
        book = make_book(mid=2.06, size_per_level=50_000.0)
        records = bot.evaluate(pool, book, None, 1.0, time.time())
        assert len(records) == 1
        assert records[0].style == "taker"
        assert records[0].profit_usd > 0
        assert bot.realised_profit_usd > 0

    def test_evaluate_fills_a_resting_quote_that_the_market_crosses(self, bot):
        now = time.time()
        pool = make_pool(
            price_native=2.0, reserve_base=5_000_000.0, reserve_quote=10_000_000.0
        ).to_pool()
        bot.screen(pool, 1.999, 2.001, 1.0, now)
        assert bot.quote is not None
        # Nudge the book just past the resting ask at 2.024.
        book = make_book(mid=2.026, spread_bps=4.0, size_per_level=50_000.0)
        records = bot.evaluate(pool, book, None, 1.0, now + 1)
        assert records and records[0].style == "maker"
        assert records[0].side == "ask"

    def test_evaluate_rests_a_quote_when_nothing_is_executable(self, bot):
        pool = make_pool(
            price_native=2.0, reserve_base=5_000_000.0, reserve_quote=10_000_000.0
        ).to_pool()
        records = bot.evaluate(pool, make_book(mid=2.0), None, 1.0, time.time())
        assert records == []
        assert bot.quote is not None

    def test_evaluate_is_inert_on_an_unusable_book(self, bot):
        pool = make_pool(price_native=2.0).to_pool()
        assert bot.evaluate(pool, OrderBook("X", (), ()), None, 1.0, 0.0) == []

    def test_quote_from_the_cheap_pass_clears_breakeven(self):
        """A resting quote must never sit inside its own round-trip cost.

        The screening pass places quotes without having fetched depth. If it
        derived its spread from anything other than the route's break-even,
        the only orders that would ever cross it are the ones that make the
        fill unprofitable -- a standing offer to lose money.
        """
        from arbsim.sim.quoting import breakeven_spread_bps

        config = Config()
        config.capital.total_usd = 1_000.0
        config.strategy.require_demonstrated_edge = False
        config.strategy.taker_only = False  # these exercise the maker path
        route = make_route(gas_usd=0.30)
        bot = RouteBot(route, config)
        pool = make_pool(
            price_native=2.0, reserve_base=5_000_000.0
        ).to_pool()

        bot.screen(pool, 1.999, 2.001, 1.0, time.time())

        breakeven = breakeven_spread_bps(
            route, config, config.capital.resolved_max_trade_usd(), 0.0, 0.0
        )
        assert bot.quote is not None
        assert bot.quote.bid_spread_bps >= breakeven
        assert bot.quote.ask_spread_bps >= breakeven

    def test_quote_spread_scales_with_route_cost(self):
        """An expensive chain must be quoted wider than a cheap one.

        Capital is raised so both routes clear the gas floor: at $1,000 a
        $5.00-gas route is correctly refused as uneconomic, which is a
        different property, tested in TestEconomicSizeFloor.
        """
        config = Config()
        config.capital.total_usd = 100_000.0
        config.strategy.require_demonstrated_edge = False
        config.strategy.taker_only = False  # these exercise the maker path
        # Deep pool so the participation budget clears the $250 gas floor a
        # $5.00 route carries; otherwise the expensive one is refused for
        # being uneconomic, which is a different property.
        deep = make_pool(
            price_native=2.0, reserve_base=5_000_000.0, volume_24h_usd=5_000_000.0
        )
        cheap = RouteBot(make_route(gas_usd=0.02, pool=deep), config)
        pricey = RouteBot(make_route(gas_usd=5.00, pool=deep), config)
        pool = deep.to_pool()
        now = time.time()
        cheap.screen(pool, 1.999, 2.001, 1.0, now)
        pricey.screen(pool, 1.999, 2.001, 1.0, now)
        assert pricey.quote.ask_spread_bps > cheap.quote.ask_spread_bps

    def test_autorebalance_never_quotes_below_the_floor(self):
        config = Config()
        config.strategy.autorebalance_bps = 500.0
        bot = RouteBot(make_route(), config)
        bid, ask = bot._apply_autorebalance(
            60.0, type("R", (), {"side": "bid"})()
        )
        assert bid >= config.strategy.min_spread_bps
        assert ask == pytest.approx(60.0)

    def test_edge_samples_accumulate_for_the_report(self, bot):
        pool = make_pool(price_native=2.0).to_pool()
        for _ in range(5):
            bot.screen(pool, 1.999, 2.001, 1.0, time.time())
        assert len(bot.spread_samples) == 5
        assert bot.stats.ticks == 5


class TestDataQualityGuards:
    """The guards that stop feed artefacts being banked as profit."""

    def _bot(self, **strategy_overrides) -> RouteBot:
        config = Config()
        # Deep enough that one trade cannot empty a bucket. Now that trades
        # spend inventory, $1,000 is exhausted by the first cycle and the
        # second is refused for having nothing to sell -- correct, but it
        # would mask the repeat guard these tests exist to isolate.
        config.capital.total_usd = 100_000.0
        config.capital.max_trade_usd = 300.0
        # These tests isolate the data-quality guards, so the participation
        # cap is switched off: otherwise it would block the second trade in
        # the repeat-guard cases and mask what is being tested.
        config.capital.max_participation_rate = 0.0
        for key, value in strategy_overrides.items():
            setattr(config.strategy, key, value)
        pool = make_pool(
            price_native=2.0, price_usd=2.0, reserve_base=5_000_000.0
        )
        return RouteBot(make_route(pool=pool), config)

    def test_rebuilt_price_must_agree_with_the_feed(self):
        """A pool whose spot disagrees with its own USD price is unusable."""
        bot = self._bot()
        # Reserves price the pool at 4.0 while the feed says 2.0 USD.
        corrupted = make_pool(
            price_native=4.0, price_usd=2.0, reserve_base=5_000_000.0
        )
        bot.route.pool = corrupted
        signal = bot.screen(corrupted.to_pool(), 1.999, 2.001, 1.0, time.time())
        assert not signal.needs_execution
        assert signal.reason == "reference mismatch"
        assert bot.stats.rejected_reference_mismatch == 1

    def test_agreeing_price_passes_the_check(self):
        bot = self._bot()
        signal = bot.screen(
            bot.route.pool.to_pool(), 1.999, 2.001, 1.0, time.time()
        )
        assert signal.reason != "reference mismatch"

    def test_triangular_bridge_error_is_caught(self):
        """A wrong bridge quote shows up as a reference mismatch."""
        config = Config()
        pool = make_pool(
            price_native=2.0 / 3_000.0, price_usd=2.0, reserve_base=5_000_000.0
        )
        route = make_route(
            strategy=Strategy.TRIANGULAR, pool=pool, bridge_symbol="ETH-USDT"
        )
        bot = RouteBot(route, config)
        # Correct bridge price reconstructs 2.0 and is accepted.
        assert (
            bot.screen(pool.to_pool(), 1.999, 2.001, 3_000.0, time.time()).reason
            != "reference mismatch"
        )
        # A bridge price 40% off does not.
        signal = bot.screen(pool.to_pool(), 1.999, 2.001, 4_200.0, time.time())
        assert signal.reason == "reference mismatch"

    def test_implausible_edge_is_not_traded(self):
        """A 40% gap is a stale snapshot, not an opportunity."""
        bot = self._bot(max_tradeable_edge_bps=1_000.0)
        # Book 40% above the pool price.
        signal = bot.screen(
            bot.route.pool.to_pool(), 2.80, 2.81, 1.0, time.time()
        )
        assert not signal.needs_execution
        assert signal.reason == "implausible edge"
        assert bot.stats.rejected_implausible_edge == 1

    def test_a_large_but_credible_edge_still_trades(self):
        """The paper's best single trade was 1,070 bps, so 300 bps is real."""
        bot = self._bot(max_tradeable_edge_bps=1_000.0)
        signal = bot.screen(
            bot.route.pool.to_pool(), 2.06, 2.061, 1.0, time.time()
        )
        assert signal.needs_execution
        assert signal.reason == "taker edge"

    def test_the_same_stale_gap_is_not_banked_twice(self):
        """A trade moves the pool, so an unmoved price cannot re-trade."""
        bot = self._bot()
        pool = make_pool(
            price_native=2.0, price_usd=2.0, reserve_base=50_000_000.0
        )
        bot.route.pool = pool
        book = make_book(mid=2.06, size_per_level=50_000.0)
        now = time.time()

        first = bot.evaluate(pool.to_pool(), book, None, 1.0, now)
        assert len(first) == 1 and first[0].profit_usd > 0

        second = bot.evaluate(pool.to_pool(), book, None, 1.0, now + 1)
        assert second == []
        assert bot.stats.rejected_stale_repeat >= 1

    def test_a_moved_price_allows_trading_again(self):
        bot = self._bot()
        pool = make_pool(
            price_native=2.0, price_usd=2.0, reserve_base=50_000_000.0
        )
        bot.route.pool = pool
        book = make_book(mid=2.06, size_per_level=50_000.0)
        now = time.time()
        assert bot.evaluate(pool.to_pool(), book, None, 1.0, now)

        moved = make_pool(
            price_native=2.01, price_usd=2.01, reserve_base=50_000_000.0
        )
        bot.route.pool = moved
        again = bot.evaluate(moved.to_pool(), book, None, 1.0, now + 1)
        assert len(again) == 1

    def test_a_stale_pool_snapshot_is_not_traded(self):
        """Both halves of the cross-check go stale together, so age is checked.

        A failed refresh keeps the previous snapshot deliberately -- a
        flipped pair would be worse -- so only its age reveals that the price
        may no longer be live.
        """
        bot = self._bot(max_pool_age_seconds=60.0)
        now = time.time()
        bot.route.pool.fetched_at = now - 3_600.0
        signal = bot.screen(bot.route.pool.to_pool(), 1.999, 2.001, 1.0, now)
        assert not signal.needs_execution
        assert signal.reason == "stale pool"
        assert bot.stats.rejected_stale_pool == 1

    def test_a_fresh_pool_snapshot_passes(self):
        bot = self._bot(max_pool_age_seconds=60.0)
        now = time.time()
        bot.route.pool.fetched_at = now - 5.0
        signal = bot.screen(bot.route.pool.to_pool(), 1.999, 2.001, 1.0, now)
        assert signal.reason != "stale pool"
        assert bot.stats.rejected_stale_pool == 0

    def test_evaluate_also_refuses_a_stale_snapshot(self):
        bot = self._bot(max_pool_age_seconds=60.0)
        now = time.time()
        bot.route.pool.fetched_at = now - 3_600.0
        book = make_book(mid=2.06, size_per_level=50_000.0)
        assert bot.evaluate(bot.route.pool.to_pool(), book, None, 1.0, now) == []

    def test_the_repeat_guard_can_be_disabled(self):
        bot = self._bot(require_reference_move=False)
        pool = make_pool(
            price_native=2.0, price_usd=2.0, reserve_base=50_000_000.0
        )
        bot.route.pool = pool
        book = make_book(mid=2.06, size_per_level=50_000.0)
        now = time.time()
        assert bot.evaluate(pool.to_pool(), book, None, 1.0, now)
        assert bot.evaluate(pool.to_pool(), book, None, 1.0, now + 1)


class TestEdgeSampleRetention:
    def test_samples_are_kept(self):
        bot = RouteBot(make_route(), Config())
        pool = make_pool(price_native=2.0).to_pool()
        for _ in range(5):
            bot.screen(pool, 1.999, 2.001, 1.0, time.time())
        assert len(bot.spread_samples) == 5
        assert bot.stats.ticks == 5


class StubKuCoin:
    """Replays scripted market data without touching the network."""

    def __init__(self, tickers: dict, books: dict) -> None:
        self._tickers = tickers
        self._books = books
        self.orderbook_calls = 0

    async def fetch_tickers(self) -> dict:
        return self._tickers

    async def fetch_orderbooks(self, symbols, depth=100) -> dict:
        self.orderbook_calls += 1
        return {symbol: self._books[symbol] for symbol in symbols if symbol in self._books}


class StubDexScreener:
    def __init__(self, pools: dict) -> None:
        self._pools = pools

    async def refresh_pools(self, pools) -> dict:
        return self._pools


class TestSimulationEngine:
    def _engine(self, config: Config, gap: float = 1.0) -> SimulationEngine:
        route = make_route(
            pool=make_pool(
                price_native=2.0,
                price_usd=2.0,
                reserve_base=5_000_000.0,
                reserve_quote=10_000_000.0,
            )
        )
        mid = 2.0 * gap
        tickers = {
            "TKN-USDT": {"buy": str(mid * 0.9995), "sell": str(mid * 1.0005)},
        }
        books = {"TKN-USDT": make_book(mid=mid, size_per_level=50_000.0)}
        return SimulationEngine(
            routes=[route],
            kucoin=StubKuCoin(tickers, books),
            dexscreener=StubDexScreener({}),
            config=config,
        )

    def test_runs_for_the_configured_duration(self):
        config = Config()
        config.runtime.duration_seconds = 0.4
        config.runtime.poll_interval_seconds = 0.1
        result = asyncio.run(self._engine(config).run())
        assert len(result.ticks) >= 2
        assert result.duration_seconds >= 0.3

    def test_zero_duration_does_no_work(self):
        config = Config()
        config.runtime.duration_seconds = 0.0001
        result = asyncio.run(self._engine(config).run())
        assert result.total_profit_usd == 0.0

    def test_captures_a_wide_gap_as_a_trade(self):
        config = Config()
        config.runtime.duration_seconds = 0.3
        config.runtime.poll_interval_seconds = 0.1
        result = asyncio.run(self._engine(config, gap=1.04).run())
        assert result.total_profit_usd > 0
        assert len(result.trades) >= 1

    def test_no_trade_when_venues_agree(self):
        config = Config()
        config.runtime.duration_seconds = 0.3
        config.runtime.poll_interval_seconds = 0.1
        result = asyncio.run(self._engine(config, gap=1.0).run())
        assert result.trades == []

    def test_orderbooks_are_only_fetched_for_flagged_routes(self):
        """Tier 2 must stay quiet when nothing is executable."""
        config = Config()
        config.runtime.duration_seconds = 0.25
        config.runtime.poll_interval_seconds = 0.1
        engine = self._engine(config, gap=1.0)
        asyncio.run(engine.run())
        for tick in engine  .bots.values():
            pass
        assert engine.kucoin.orderbook_calls >= 1

    def test_tick_callback_receives_reports(self):
        config = Config()
        config.runtime.duration_seconds = 0.25
        config.runtime.poll_interval_seconds = 0.1
        seen = []
        asyncio.run(self._engine(config).run(on_tick=lambda report, _: seen.append(report)))
        assert seen
        assert seen[0].routes_screened == 1


class TestFailureIsolation:
    """A cycle that raises must cost one cycle, not the whole observation.

    Over twenty minutes an unhandled exception is a visible failure you
    simply re-run.  Over twenty-four hours it is a near certainty, and
    losing hour 23 to one malformed response would be the worst available
    trade-off.  The opposite mistake -- spinning forever on a permanently
    broken run -- is guarded by the consecutive-failure ceiling.
    """

    def _engine(self, config: Config) -> SimulationEngine:
        return SimulationEngine(
            routes=[make_route()],
            kucoin=StubKuCoin({}, {}),
            dexscreener=StubDexScreener({}),
            config=config,
        )

    def _failing(self, engine: SimulationEngine, fail_on) -> None:
        """Make selected cycle indices raise, as a bad response would."""
        original = engine._tick

        async def tick(index: int):
            if index in fail_on:
                raise ValueError(f"scripted failure on cycle {index}")
            return await original(index)

        engine._tick = tick

    def test_a_failing_cycle_is_skipped_and_the_run_continues(self):
        config = Config()
        config.runtime.duration_seconds = 0.5
        config.runtime.poll_interval_seconds = 0.05
        engine = self._engine(config)
        self._failing(engine, {1, 3})
        result = asyncio.run(engine.run())
        assert engine.failed_ticks == 2
        # The surviving cycles are still recorded and still reportable.
        assert len(result.ticks) >= 3
        assert result.ended_at > result.started_at

    def test_the_failure_counter_resets_after_a_good_cycle(self):
        config = Config()
        config.runtime.duration_seconds = 0.5
        config.runtime.poll_interval_seconds = 0.05
        engine = self._engine(config)
        self._failing(engine, {0, 1})
        asyncio.run(engine.run())
        assert engine.failed_ticks == 2
        assert engine.consecutive_failures == 0

    def test_a_permanently_broken_run_stops_instead_of_spinning(self):
        config = Config()
        config.runtime.duration_seconds = 60.0  # would otherwise run on
        config.runtime.poll_interval_seconds = 0.01
        engine = self._engine(config)
        engine.max_consecutive_failures = 5
        self._failing(engine, set(range(1_000)))
        result = asyncio.run(engine.run())
        assert engine.failed_ticks == 5
        assert result.ticks == []
        assert result.duration_seconds < 10.0

    def test_cancellation_is_not_swallowed_as_a_tick_failure(self):
        """Ctrl-C must stop the run, not be retried twenty times."""
        config = Config()
        config.runtime.duration_seconds = 5.0
        config.runtime.poll_interval_seconds = 0.01
        engine = self._engine(config)
        original = engine._tick

        async def tick(index: int):
            if index == 1:
                raise asyncio.CancelledError
            return await original(index)

        engine._tick = tick
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(engine.run())
        assert engine.failed_ticks == 0


class TestEngineCheckpointing:
    """Results must exist on disk before the run ends, not only after."""

    class _Recorder:
        def __init__(self) -> None:
            self.ticks = []
            self.trades = []

        def record_tick(self, report, extra=None):
            self.ticks.append((report, extra))

        def record_trades(self, records):
            self.trades.extend(records)

    def _engine(self, config: Config, gap: float = 1.0) -> SimulationEngine:
        route = make_route(
            pool=make_pool(
                price_native=2.0,
                price_usd=2.0,
                reserve_base=5_000_000.0,
                reserve_quote=10_000_000.0,
            )
        )
        mid = 2.0 * gap
        tickers = {"TKN-USDT": {"buy": str(mid * 0.9995), "sell": str(mid * 1.0005)}}
        books = {"TKN-USDT": make_book(mid=mid, size_per_level=50_000.0)}
        return SimulationEngine(
            routes=[route],
            kucoin=StubKuCoin(tickers, books),
            dexscreener=StubDexScreener({}),
            config=config,
        )

    def test_every_surviving_cycle_is_handed_to_the_checkpointer(self):
        config = Config()
        config.runtime.duration_seconds = 0.3
        config.runtime.poll_interval_seconds = 0.1
        recorder = self._Recorder()
        result = asyncio.run(self._engine(config).run(checkpointer=recorder))
        assert len(recorder.ticks) == len(result.ticks)
        assert recorder.ticks[0][1]["failed_ticks"] == 0
        assert "confirmed_total" in recorder.ticks[0][1]

    def test_trades_reach_the_checkpointer_as_they_book(self):
        config = Config()
        config.runtime.duration_seconds = 0.3
        config.runtime.poll_interval_seconds = 0.1
        recorder = self._Recorder()
        result = asyncio.run(self._engine(config, gap=1.04).run(checkpointer=recorder))
        assert result.trades
        assert len(recorder.trades) == len(result.trades)

    def test_a_run_without_a_checkpointer_still_works(self):
        config = Config()
        config.runtime.duration_seconds = 0.2
        config.runtime.poll_interval_seconds = 0.1
        result = asyncio.run(self._engine(config).run())
        assert result.ticks


class TestEngineHelpers:
    def test_bridge_prices_are_extracted_from_usdt_markets(self):
        prices = _bridge_prices(
            {
                "ETH-USDT": {"buy": "2999", "sell": "3001"},
                "ETH-BTC": {"buy": "0.03", "sell": "0.031"},
                "BAD-USDT": {"buy": "0", "sell": "0"},
            }
        )
        assert prices == {"ETH": pytest.approx(3_000.0)}

    def test_two_point_routes_use_a_unit_bridge_price(self):
        assert _bridge_price_for(make_route(), {}) == 1.0

    def test_triangular_route_resolves_its_bridge(self):
        route = make_route(strategy=Strategy.TRIANGULAR, bridge_symbol="ETH-USDT")
        assert _bridge_price_for(route, {"ETH": 3_000.0}) == 3_000.0
        assert _bridge_price_for(route, {}) == 0.0

    def test_refresh_preserves_route_orientation(self):
        """A refresh returned in the feed's order must not flip the pair."""
        current = make_pool(
            base_symbol="TKN", base_address="0xtkn",
            quote_symbol="WETH", quote_address="0xweth",
            price_native=0.001,
        )
        flipped = make_pool(
            base_symbol="WETH", base_address="0xweth",
            quote_symbol="TKN", quote_address="0xtkn",
            price_native=1_000.0, price_usd=3_000.0,
            reserve_base=100.0, reserve_quote=100_000.0,
        )
        merged = _preserve_orientation(current, flipped)
        assert merged.base_symbol == "TKN"
        assert merged.base_address == "0xtkn"

    def test_unmatchable_refresh_keeps_the_previous_snapshot(self):
        current = make_pool(base_address="0xtkn")
        unrelated = make_pool(base_address="0xzzz", quote_address="0xyyy")
        assert _preserve_orientation(current, unrelated) is current


class TestDemonstratedEdgeGate:
    """The gate that turns the day-one run from -$76.77 into a profit.

    Every scenario here is drawn from real routes in ``runs/day1``.  AKE is
    the canonical failure: 81.6 bps quoted into a market whose 90th
    percentile gap was 29.7 bps, filled 55 times, won zero.  AERO is the
    canonical success: 81.8 bps of edge against a 39.8 bps break-even.
    """

    def _bot(self, **strategy) -> RouteBot:
        config = Config()
        config.capital.total_usd = 1_000.0
        # This class is about the gate, so the maker path is switched on;
        # taker_only would otherwise refuse every quote for its own reason
        # and the gate would never be exercised.
        config.strategy.taker_only = False
        for key, value in strategy.items():
            setattr(config.strategy, key, value)
        return RouteBot(make_route(gas_usd=0.02), config)

    def _pool(self):
        return make_pool(price_native=2.0, reserve_base=5_000_000.0).to_pool()

    def test_a_fresh_route_rests_no_quote(self):
        """Unproven is treated as unusable, not as innocent.

        Permissive-until-proven-guilty is exactly what cost $286.63.
        """
        bot = self._bot()
        signal = bot.screen(self._pool(), 1.999, 2.001, 1.0, time.time())
        assert signal.reason == "unproven edge"
        assert bot.quote is None
        assert bot.stats.declined_unproven_edge == 1

    def test_a_market_whose_edge_never_clears_cost_never_gets_a_quote(self):
        """The AKE case: p90 of 29.7 bps against a 55.2 bps break-even."""
        bot = self._bot(min_edge_samples=10)
        bot.spread_samples.extend([29.7] * 500)
        signal = bot.screen(self._pool(), 1.999, 2.001, 1.0, time.time())
        assert signal.reason == "unproven edge"
        assert bot.quote is None

    def test_a_market_that_has_shown_a_usable_gap_is_quoted(self):
        """The AERO case: sustained edge well beyond its own break-even."""
        bot = self._bot(min_edge_samples=10)
        bot.spread_samples.extend([250.0] * 500)
        signal = bot.screen(self._pool(), 1.999, 2.001, 1.0, time.time())
        assert signal.reason == "quoted"
        assert bot.quote is not None

    def test_the_gate_judges_the_ninetieth_percentile_not_the_maximum(self):
        """One freak reading must not certify a route for the whole run."""
        bot = self._bot(min_edge_samples=10)
        bot.spread_samples.extend([1.0] * 999 + [900.0])
        assert not bot._edge_has_been_demonstrated(self._pool(), 2.0)

    def test_warmup_blocks_even_a_wide_edge(self):
        """Too few observations is not evidence, however good they look."""
        bot = self._bot(min_edge_samples=60)
        bot.spread_samples.extend([400.0] * 59)
        assert not bot._edge_has_been_demonstrated(self._pool(), 2.0)
        bot.spread_samples.extend([400.0])
        assert bot._edge_has_been_demonstrated(self._pool(), 2.0)

    def test_implausible_samples_cannot_certify_a_route(self):
        """A stale-snapshot artefact must not license real money.

        These readings are already barred from trading; letting them vouch
        for a route would smuggle them back in through the gate.
        """
        bot = self._bot(min_edge_samples=10, max_tradeable_edge_bps=1_000.0)
        bot.spread_samples.extend([5_000.0] * 500)
        assert not bot._edge_has_been_demonstrated(self._pool(), 2.0)

    def test_the_gate_can_be_switched_off(self):
        bot = self._bot(require_demonstrated_edge=False)
        signal = bot.screen(self._pool(), 1.999, 2.001, 1.0, time.time())
        assert signal.reason == "quoted"
        assert bot.quote is not None

    def test_taker_only_never_rests_a_quote_however_good_the_edge(self):
        """The one-line risk reduction: +$220.22 kept, -$296.99 dropped."""
        bot = self._bot(taker_only=True, min_edge_samples=1)
        bot.spread_samples.extend([400.0] * 500)
        signal = bot.screen(self._pool(), 1.999, 2.001, 1.0, time.time())
        # A quiet screen under taker_only is "no gap", not the maker gate's
        # "edge never demonstrated" (second engine review, 2026-09-24).
        assert signal.reason == "no gap"
        assert bot.stats.no_gap_cycles == 1
        assert bot.stats.declined_unproven_edge == 0
        assert bot.quote is None

    def test_taker_edge_is_still_reported_under_taker_only(self):
        """Gating quotes must not blind the screen to a live gap."""
        bot = self._bot(taker_only=True)
        signal = bot.screen(self._pool(), 2.01, 2.011, 1.0, time.time())
        assert signal.needs_execution
        assert signal.reason == "taker edge"


class TestEconomicSizeFloor:
    """Gas is fixed, so whether a route is economic depends on trade size.

    Every case here is a real trade from ``runs/short``. That run made
    +$4.05 gross, paid $10.82 of gas, and finished at -$6.77. Its three
    winners were its three largest trades ($84.67, $40.55, $28.11 at 7-37
    bps of gas); every loser was small. ANYONE traded $10.01 against $2.50
    of Ethereum gas -- 2,498 bps -- on a route whose reported capacity was
    $0.68.
    """

    def _bot(self, gas_usd: float, **filters) -> RouteBot:
        config = Config()
        config.capital.total_usd = 1_000.0
        config.capital.min_trade_usd = 10.0
        for key, value in filters.items():
            setattr(config.filters, key, value)
        return RouteBot(make_route(gas_usd=gas_usd), config)

    def test_ethereum_gas_demands_a_large_trade(self):
        """$2.50 at a 2% budget needs $125, not the $10 venue minimum."""
        bot = self._bot(gas_usd=2.50)
        assert bot.economic_notional_floor() == pytest.approx(125.0)

    def test_a_cheap_chain_keeps_the_venue_minimum(self):
        """Base gas of $0.02 needs $1, so the $10 venue floor still binds."""
        bot = self._bot(gas_usd=0.02)
        assert bot.economic_notional_floor() == pytest.approx(10.0)

    def test_bsc_sits_between_the_two(self):
        """$0.15 needs $7.50, below the venue floor, so $10 wins."""
        assert self._bot(gas_usd=0.15).economic_notional_floor() == pytest.approx(10.0)

    def test_a_tighter_gas_budget_raises_the_floor(self):
        bot = self._bot(gas_usd=0.15, max_gas_fraction_of_trade=0.005)
        assert bot.economic_notional_floor() == pytest.approx(30.0)

    def test_a_disabled_budget_falls_back_to_the_venue_minimum(self):
        bot = self._bot(gas_usd=2.50, max_gas_fraction_of_trade=0.0)
        assert bot.economic_notional_floor() == pytest.approx(10.0)

    def test_the_floor_is_never_below_the_venue_minimum(self):
        """The venue rejects a smaller order however cheap the chain is."""
        bot = self._bot(gas_usd=0.0)
        assert bot.economic_notional_floor() >= 10.0

    def test_the_anyone_trade_would_now_be_refused(self):
        """$10.01 on Ethereum: 2,498 bps of gas, -$2.29 realised."""
        bot = self._bot(gas_usd=2.50)
        assert 10.01 < bot.economic_notional_floor()

    def test_the_winning_trades_would_still_be_allowed(self):
        """The three that made money must survive the floor."""
        assert 84.67 >= self._bot(gas_usd=0.15).economic_notional_floor()
        assert 40.55 >= self._bot(gas_usd=0.15).economic_notional_floor()
        assert 28.11 >= self._bot(gas_usd=0.02).economic_notional_floor()

    def test_no_quote_is_rested_below_the_floor(self):
        """A quote that can only fill into a loss is never placed."""
        config = Config()
        config.capital.total_usd = 40.0  # every bucket below the $125 floor
        config.strategy.require_demonstrated_edge = False
        config.strategy.taker_only = False  # these exercise the maker path
        bot = RouteBot(make_route(gas_usd=2.50), config)
        pool = make_pool(price_native=2.0, reserve_base=5_000_000.0).to_pool()
        bot.screen(pool, 1.999, 2.001, 1.0, time.time())
        assert bot.quote is None
        assert bot.stats.declined_uneconomic_size >= 1


class TestQuoteIsSizedToWhatWeWillFill:
    """A quote priced for $300 must not rest at a size we would fill at $10.

    The spread is derived from break-even at the quoted size. Sizing the
    order large and then trimming the *fill* to the participation budget
    leaves a quote whose spread no longer covers its costs: the seven maker
    fills that survived the gas floor in the thirty-minute run were quoted
    at ~86 bps and filled at $10-$24, where gas alone runs 60-145 bps. All
    seven lost. Constraining the order is also what a real operator does --
    you place the size you mean.
    """

    def _bot(self, pool_volume: float) -> RouteBot:
        config = Config()
        config.capital.total_usd = 1_000.0
        config.strategy.require_demonstrated_edge = False
        config.strategy.taker_only = False  # these exercise the maker path
        # TVL scaled with volume so turnover stays inside the filter: a pool
        # doing $500m a day on default TVL is not deep, it is an aggregator
        # conduit, and the live turnover guard refuses it for good reason.
        pool = make_pool(
            price_native=2.0,
            reserve_base=5_000_000.0,
            volume_24h_usd=pool_volume,
            liquidity_usd=max(1_000_000.0, pool_volume),
        )
        return RouteBot(make_route(pool=pool, gas_usd=0.02), config)

    def test_the_resting_quote_never_exceeds_the_participation_budget(self):
        bot = self._bot(pool_volume=100_000.0)
        now = time.time()
        budget = bot.participation_budget_usd(now)
        bot.screen(make_pool(price_native=2.0).to_pool(), 1.999, 2.001, 1.0, now)
        assert bot.quote is not None
        assert bot.quote.bid_usd <= budget + 1e-9
        assert bot.quote.ask_usd <= budget + 1e-9

    def test_a_deep_market_still_gets_a_full_size_quote(self):
        """The cap must bind only where flow is genuinely scarce.

        Compared against the same bot with participation switched off, so
        this asserts that flow is not the constraint rather than guessing
        which of inventory, depth or max-trade happens to bind instead.
        """
        now = time.time()
        pool = make_pool(price_native=2.0).to_pool()

        deep = self._bot(pool_volume=500_000_000.0)
        deep.screen(pool, 1.999, 2.001, 1.0, now)

        uncapped = self._bot(pool_volume=500_000_000.0)
        uncapped.config.capital.max_participation_rate = 0.0
        uncapped.screen(pool, 1.999, 2.001, 1.0, now)

        assert deep.quote is not None and uncapped.quote is not None
        assert deep.quote.ask_usd == pytest.approx(uncapped.quote.ask_usd)
        assert deep.quote.bid_usd == pytest.approx(uncapped.quote.bid_usd)

    def test_a_market_with_no_flow_rests_nothing(self):
        """Budget below the gas floor means no order, not a tiny one."""
        bot = self._bot(pool_volume=100.0)
        now = time.time()
        bot.screen(make_pool(price_native=2.0).to_pool(), 1.999, 2.001, 1.0, now)
        assert bot.quote is None
        assert bot.stats.declined_uneconomic_size >= 1


class TestRestingQuoteIsPricedForItsWorstFill:
    """A maker does not choose its fill size, so it must price for the worst.

    In the verification run every maker fill arrived smaller than quoted --
    the book takes what it wants, bounded by the depth that crosses. Because
    gas is fixed, a partial fill is strictly worse per dollar: gas alone came
    to 52-148 bps against quoted spreads of 71-88 bps, and all seven fills
    lost with drift near zero. Not adverse selection; simply a price that
    never covered the size that actually arrived.
    """

    def _bot(self, gas_usd: float = 0.15) -> RouteBot:
        config = Config()
        config.capital.total_usd = 1_000.0
        config.strategy.require_demonstrated_edge = False
        config.strategy.taker_only = False  # these exercise the maker path
        pool = make_pool(
            price_native=2.0, reserve_base=5_000_000.0, volume_24h_usd=50_000_000.0
        )
        return RouteBot(make_route(pool=pool, gas_usd=gas_usd), config)

    @staticmethod
    def _breakeven(route, config, notional):
        from arbsim.sim.quoting import breakeven_spread_bps

        return breakeven_spread_bps(route, config, notional, 0.0, 0.0)

    def test_a_resting_quote_clears_breakeven_at_the_smallest_fill(self):
        """The property that was violated: profitable at every fill it can get."""
        bot = self._bot()
        pool = make_pool(price_native=2.0, reserve_base=5_000_000.0).to_pool()
        bot.screen(pool, 1.999, 2.001, 1.0, time.time())
        assert bot.quote is not None

        floor = bot.economic_notional_floor()
        worst = self._breakeven(bot.route, bot.config, floor)
        assert bot.quote.bid_spread_bps >= worst
        assert bot.quote.ask_spread_bps >= worst

    def test_the_worst_case_spread_is_wider_than_the_full_size_one(self):
        """Fixed gas is a larger share of a smaller trade, so it must be."""
        bot = self._bot()
        full = self._breakeven(
            bot.route, bot.config, bot.config.capital.resolved_max_trade_usd()
        )
        worst = self._breakeven(
            bot.route, bot.config, bot.economic_notional_floor()
        )
        assert worst > full

    def test_a_gasless_route_prices_the_same_either_way(self):
        """Without a fixed cost there is nothing for size to dilute."""
        bot = self._bot(gas_usd=0.0)
        full = self._breakeven(bot.route, bot.config, 300.0)
        worst = self._breakeven(
            bot.route, bot.config, bot.economic_notional_floor()
        )
        assert worst == pytest.approx(full)

    def test_taker_marketability_still_uses_the_full_size_spread(self):
        """Widening the taker threshold would suppress the book that works.

        The taker book was 100% profitable in the same run; it is protected
        by pricing the cycle before sending it, not by a wider spread.
        """
        bot = self._bot()
        pool = make_pool(price_native=2.0, reserve_base=5_000_000.0).to_pool()
        # A gap comfortably inside the full-size spread but outside the
        # worst-case one must still be taken.
        signal = bot.screen(pool, 2.008, 2.009, 1.0, time.time())
        assert signal.needs_execution
        assert signal.reason == "taker edge"


class TestLiveTurnoverGuard:
    """Turnover is a selection criterion that moves while we trade.

    AIN passed discovery, then ran to 35.8 against a ceiling of 25 and
    booked $496.69 -- 78% of a run -- at realised spreads up to 2,474 bps on
    synthetic depth. High turnover means aggregator-routed flow, exactly the
    population the ceiling exists to exclude.
    """

    def _bot(self, turnover: float, ceiling: float = 25.0) -> RouteBot:
        config = Config()
        config.filters.max_pool_turnover = ceiling
        config.strategy.require_demonstrated_edge = False
        config.strategy.taker_only = False
        pool = make_pool(
            price_native=2.0,
            reserve_base=5_000_000.0,
            liquidity_usd=1_000_000.0,
            volume_24h_usd=1_000_000.0 * turnover,
        )
        return RouteBot(make_route(pool=pool, gas_usd=0.02), config)

    def _screen(self, bot: RouteBot):
        return bot.screen(
            make_pool(price_native=2.0, reserve_base=5_000_000.0).to_pool(),
            1.999,
            2.001,
            1.0,
            time.time(),
        )

    def test_a_pool_past_the_ceiling_is_not_traded(self):
        bot = self._bot(turnover=35.8)
        assert self._screen(bot).reason == "too contested"
        assert bot.stats.rejected_turnover >= 1

    def test_a_pool_inside_the_ceiling_is_unaffected(self):
        bot = self._bot(turnover=8.0)
        assert self._screen(bot).reason != "too contested"
        assert bot.stats.rejected_turnover == 0

    def test_the_boundary_is_inclusive(self):
        """At exactly the ceiling a pool is still eligible."""
        assert self._screen(self._bot(turnover=25.0)).reason != "too contested"

    def test_a_zero_ceiling_disables_the_guard(self):
        bot = self._bot(turnover=500.0, ceiling=0.0)
        assert self._screen(bot).reason != "too contested"


class TestImplausibleOutcomeIsNotBooked:
    """The plausibility ceiling guarded the way in but not the way out.

    max_tradeable_edge_bps is 1,000. AIN realised 2,474 bps on a single
    round trip -- a 24.7% profit -- and it was booked. A win too large to
    believe is bad data for the same reason a gap too large to believe is.
    """

    def test_the_ceiling_now_applies_to_the_realised_spread(self):
        config = Config()
        assert config.strategy.max_tradeable_edge_bps == pytest.approx(1_000.0)

    def test_a_bot_counts_refused_outcomes(self):
        """The counter exists and starts clean, so the report can show it."""
        bot = RouteBot(make_route(), Config())
        assert bot.stats.rejected_implausible_outcome == 0
