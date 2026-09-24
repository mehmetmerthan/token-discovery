"""Tests for tier-2 chain confirmation of DEX prices.

Screening runs on the data feed; execution must not. A measurement against
chain truth showed the feed runs ~30s behind with disagreement reaching
90 bps during moves, and under half the gaps it reported survived being
re-priced from the chain. These tests pin the behaviour that closes that
gap: the flagged routes get their pool read directly before anything books.
"""

from __future__ import annotations

import asyncio
import time

import pytest
from dataclasses import replace

from arbsim.config import Config
from arbsim.core.amm import spot_price
from arbsim.exchanges.evm_rpc import ChainPrice, EvmRpcClient, PoolIdentity
from arbsim.sim.engine import SimulationEngine

from .factories import make_book, make_pool, make_route


class TestRepricing:
    def test_exact_reserves_are_used_verbatim(self):
        """A constant-product read gives price and depth together."""
        pool = make_pool(price_native=2.0, price_usd=2.0, reserve_base=1_000.0)
        repriced = pool.repriced(2.1, reserve_base=990.0, reserve_quote=2_079.0)
        assert repriced.reserve_base == pytest.approx(990.0)
        assert repriced.reserve_quote == pytest.approx(2_079.0)
        assert repriced.reserve_source == "chain"
        assert repriced.is_chain_priced

    def test_price_only_read_synthesises_depth_at_the_true_price(self):
        """A concentrated read gives the price but not usable depth."""
        pool = make_pool(
            price_native=2.0, price_usd=2.0, reserve_base=1_000.0,
            liquidity_usd=4_000.0,
        )
        repriced = pool.repriced(2.1)
        assert repriced.reserve_source == "chain_synthetic"
        assert spot_price(repriced.to_pool()) == pytest.approx(2.1)

    def test_synthesised_reserves_preserve_tvl(self):
        pool = make_pool(
            price_native=2.0, price_usd=2.0, reserve_base=1_000.0,
            liquidity_usd=4_000.0,
        )
        repriced = pool.repriced(2.1)
        value = repriced.reserve_base * repriced.price_usd + repriced.reserve_quote
        assert value == pytest.approx(4_000.0)

    def test_usd_price_scales_with_the_native_price(self):
        """The quote asset's own value has not changed in that instant."""
        pool = make_pool(price_native=2.0, price_usd=6_000.0)
        repriced = pool.repriced(2.2)
        assert repriced.price_usd == pytest.approx(6_600.0)

    def test_repricing_refreshes_the_snapshot_timestamp(self):
        """Otherwise the staleness guard would veto a just-read price."""
        pool = make_pool()
        pool.fetched_at = 0.0
        assert pool.repriced(2.0, observed_at=12_345.0).fetched_at == 12_345.0

    def test_feed_sourced_pool_is_not_marked_chain_priced(self):
        assert not make_pool().is_chain_priced

    @pytest.mark.parametrize("price", [0.0, -1.0])
    def test_rejects_a_non_positive_price(self, price):
        with pytest.raises(ValueError, match="price must be positive"):
            make_pool().repriced(price)

    def test_cannot_synthesise_without_tvl(self):
        pool = make_pool(liquidity_usd=0.0)
        with pytest.raises(ValueError, match="cannot synthesise"):
            pool.repriced(2.1)


class StubRpc:
    """Serves scripted chain prices without touching the network."""

    def __init__(self, prices: dict[str, ChainPrice], chains=("base", "bsc")) -> None:
        self._prices = prices
        self._chains = set(chains)
        self.calls = 0
        self.requested: list[tuple] = []

    def supports(self, chain: str) -> bool:
        return (chain or "").lower() in self._chains

    async def read_prices(self, requests):
        self.calls += 1
        self.requested.extend(requests)
        return {
            key: price
            for key, price in self._prices.items()
            if any(f"{c}:{a.lower()}" == key for c, a, _, _ in requests)
        }


def chain_price(address: str, price: float, chain: str = "base", **kwargs) -> ChainPrice:
    return ChainPrice(
        chain=chain,
        address=address,
        kind=kwargs.get("kind", "v3"),
        price_native=price,
        reserve_base=kwargs.get("reserve_base"),
        reserve_quote=kwargs.get("reserve_quote"),
        observed_at=kwargs.get("observed_at", time.time()),
    )


class StubKuCoin:
    def __init__(self, tickers: dict, books: dict) -> None:
        self._tickers = tickers
        self._books = books

    async def fetch_tickers(self) -> dict:
        return self._tickers

    async def fetch_orderbooks(self, symbols, depth=100) -> dict:
        return {s: self._books[s] for s in symbols if s in self._books}


class StubDex:
    async def refresh_pools(self, pools) -> dict:
        return {}


def build_engine(config: Config, rpc, cex_mid: float = 2.06, chain: str = "base"):
    """A one-route engine whose feed price is 2.0 and CEX book is elsewhere."""
    pool = make_pool(
        price_native=2.0,
        price_usd=2.0,
        reserve_base=5_000_000.0,
        chain_id=chain,
        base_address="0xbase",
        quote_address="0xquote",
    )
    pool.pair_address = "0xPOOL"
    route = make_route(pool=pool)
    tickers = {
        "TKN-USDT": {"buy": str(cex_mid * 0.9995), "sell": str(cex_mid * 1.0005)}
    }
    books = {"TKN-USDT": make_book(mid=cex_mid, size_per_level=50_000.0)}
    return SimulationEngine(
        routes=[route],
        kucoin=StubKuCoin(tickers, books),
        dexscreener=StubDex(),
        config=config,
        rpc=rpc,
    )


def short_run(config: Config) -> None:
    config.runtime.duration_seconds = 0.25
    config.runtime.poll_interval_seconds = 0.1


class TestConfirmationPath:
    def test_chain_price_replaces_the_feed_price_before_booking(self):
        """The trade must be evaluated on chain truth, not the feed's guess."""
        config = Config()
        short_run(config)
        rpc = StubRpc({"base:0xpool": chain_price("0xPOOL", 2.0)})
        engine = build_engine(config, rpc)
        asyncio.run(engine.run())
        assert engine.confirmed_count >= 1
        assert engine.routes["TKN|two_point|base:uniswap:0xPOOL|TKN-USDT"].pool.is_chain_priced

    def test_trades_are_labelled_with_their_price_source(self):
        config = Config()
        short_run(config)
        rpc = StubRpc({"base:0xpool": chain_price("0xPOOL", 2.0)})
        engine = build_engine(config, rpc)
        result = asyncio.run(engine.run())
        assert result.trades
        assert all(trade.price_source == "chain" for trade in result.trades)

    def test_a_gap_the_chain_denies_is_not_traded(self):
        """The whole point: a feed-only gap must not survive confirmation.

        The feed says the pool is at 2.00 against a book at 2.06 -- a 300 bps
        gap. The chain says the pool is really at 2.06, so there is nothing
        to capture and nothing should book.
        """
        config = Config()
        short_run(config)
        rpc = StubRpc({"base:0xpool": chain_price("0xPOOL", 2.06)})
        engine = build_engine(config, rpc, cex_mid=2.06)
        result = asyncio.run(engine.run())
        assert result.trades == []

    def test_a_gap_the_chain_confirms_is_traded(self):
        config = Config()
        short_run(config)
        rpc = StubRpc({"base:0xpool": chain_price("0xPOOL", 2.0)})
        engine = build_engine(config, rpc, cex_mid=2.06)
        result = asyncio.run(engine.run())
        assert result.trades
        assert result.total_profit_usd > 0

    def test_a_large_feed_chain_disagreement_does_not_veto_the_trade(self):
        """Regression: the guards must not treat confirmation as corruption.

        The bot cross-checks the price it is given against ``route.pool``.
        If the confirmed snapshot were passed as an argument while the route
        kept its feed price, a disagreement beyond ``max_reference_divergence``
        would read as a corrupt snapshot and veto the trade -- inverting the
        purpose of confirming it.
        """
        config = Config()
        short_run(config)
        # 2.5% below the feed: past the 2% reference-divergence limit, but
        # the resulting gap stays inside the plausibility ceiling.
        rpc = StubRpc({"base:0xpool": chain_price("0xPOOL", 1.95)})
        engine = build_engine(config, rpc, cex_mid=2.06)
        result = asyncio.run(engine.run())
        assert result.trades, "confirmed price was vetoed by a consistency guard"
        bot = next(iter(engine.bots.values()))
        assert bot.stats.rejected_reference_mismatch == 0


class TestProfitFloor:
    """A trivially small win is noise, not a trade."""

    def test_a_sub_floor_profit_is_not_booked(self):
        """A taker declines before sending; a maker only after settling.

        The two counters mean different things and the distinction is the
        point. A taker knows the whole outcome in advance -- AMM output from
        reserves, CEX fill from the book, gas fixed -- so it simply does not
        send the transaction. A resting quote that gets hit has no such
        choice, so its sub-floor cycles are declined at settlement instead.
        """
        config = Config()
        short_run(config)
        config.capital.min_profit_usd = 100.0  # nothing will clear this
        rpc = StubRpc({"base:0xpool": chain_price("0xPOOL", 2.0)})
        engine = build_engine(config, rpc, cex_mid=2.06)
        result = asyncio.run(engine.run())
        assert result.trades == []
        bot = next(iter(engine.bots.values()))
        assert (
            bot.stats.declined_unprofitable_taker + bot.stats.declined_below_floor
        ) >= 1

    def test_a_profit_above_the_floor_is_booked(self):
        config = Config()
        short_run(config)
        config.capital.min_profit_usd = 0.01
        rpc = StubRpc({"base:0xpool": chain_price("0xPOOL", 2.0)})
        engine = build_engine(config, rpc, cex_mid=2.06)
        assert asyncio.run(engine.run()).trades

    def test_losses_are_always_booked(self):
        """Declining to record a loss would flatter the result."""
        from arbsim.core.profit import RoundTrip
        from arbsim.sim.bot import RouteBot

        config = Config()
        config.capital.min_profit_usd = 1_000.0
        bot = RouteBot(make_route(), config)
        trip = RoundTrip(notional_usd=100.0)
        trip.spend(100.0, "buy")
        trip.receive(99.0, "sell")
        record = bot._settle(
            trip, style="taker", side="x", reference=2.0,
            bridge_price_usd=1.0, spread_bps=50.0, now=0.0,
        )
        assert record is not None
        assert record.profit_usd < 0


class TestParticipationBudget:
    """A real gap can still be unrepeatable.

    One run booked 48 GIGGLE trades in 20 minutes -- $7,884 against a market
    whose whole 24h turnover was $102,185, i.e. 556% of the volume that
    actually occurred, 38 clips in one direction. The gap was genuine and
    chain-confirmed; harvesting it that many times was not possible.
    """

    def _bot(self, cex_volume=102_185.0, pool_volume=205_098.0, **capital):
        import time

        from arbsim.sim.bot import RouteBot

        config = Config()
        for key, value in capital.items():
            setattr(config.capital, key, value)
        pool = make_pool(volume_24h_usd=pool_volume)
        route = make_route(pool=pool)
        route.cex_volume_24h_usd = cex_volume
        bot = RouteBot(route, config)
        bot.started_at = time.time() - 1200  # twenty minutes in
        return bot

    def test_budget_reflects_contemporaneous_flow(self):
        import time

        bot = self._bot()
        # 20 min of a $102,185/day market is ~$1,419; 10% of that.
        assert bot.participation_budget_usd(time.time()) == pytest.approx(
            141.9, rel=0.02
        )

    def test_the_slower_venue_binds(self):
        """Either side can be the constraint, so the minimum is taken."""
        import time

        thin_cex = self._bot(cex_volume=10_000.0, pool_volume=1_000_000.0)
        thin_pool = self._bot(cex_volume=1_000_000.0, pool_volume=10_000.0)
        now = time.time()
        assert thin_cex.participation_budget_usd(now) == pytest.approx(
            thin_pool.participation_budget_usd(now)
        )

    def test_a_thinning_market_stops_earning_but_keeps_what_it_earned(self):
        """The GIGGLE leak: a budget granted early must not be recomputed.

        Its pool's rolling 24h volume decayed through the run. Because the
        budget was recomputed each cycle as *current* volume x *total*
        elapsed, the allowance shrank retroactively below what had already
        been spent -- and the route still reached 53.6% of the pool's flow
        against a 10% target. Accrual fixes the direction of the error: a
        market that thins simply stops earning new budget.
        """
        import time

        bot = self._bot(pool_volume=1_000_000.0, cex_volume=1_000_000.0)
        start = bot.started_at
        earned = bot.participation_budget_usd(start + 3_600)
        assert earned > 0

        # The market collapses to a hundredth of its former flow.
        bot.route.pool = replace(bot.route.pool, volume_24h_usd=10_000.0)
        later = bot.participation_budget_usd(start + 3_660)

        # What was earned is kept; the next minute earns almost nothing.
        assert later >= earned
        assert later - earned < earned * 0.01

    def test_budget_depletes_as_the_route_trades(self):
        """Spending the whole budget leaves none at the same moment.

        Both reads use one clock value: the budget accrues continuously, so
        two ``time.time()`` calls a few microseconds apart earned a few
        cents in between and failed about one full run in three.
        """
        bot = self._bot()
        now = bot.started_at + 1200
        before = bot.participation_budget_usd(now)
        assert before > 0
        bot.traded_notional_usd = before
        assert bot.participation_budget_usd(now) == pytest.approx(0.0, abs=1e-9)
        # And it earns again only as time passes: a minute of a
        # $102,185/day market at 10% is about $7.10.
        assert bot.participation_budget_usd(now + 60) == pytest.approx(
            102_185.0 * 60 / 86_400 * 0.10, rel=1e-6
        )

    def test_a_trade_is_trimmed_rather_than_refused(self):
        """Take the size the market supports instead of standing aside."""
        import time

        bot = self._bot()
        now = time.time()
        budget = bot.participation_budget_usd(now)
        assert bot._cap_to_participation(10_000.0, now) == pytest.approx(budget)
        assert bot.stats.trimmed_to_participation == 1

    def test_an_exhausted_budget_declines_the_trade(self):
        import time

        bot = self._bot()
        bot.traded_notional_usd = 1e9
        assert bot._cap_to_participation(100.0, time.time()) == 0.0
        assert bot.stats.declined_participation == 1

    def test_a_trade_inside_budget_passes_untouched(self):
        import time

        bot = self._bot()
        now = time.time()
        assert bot._cap_to_participation(50.0, now) == pytest.approx(50.0)
        assert bot.stats.trimmed_to_participation == 0

    def test_warmup_lets_a_fresh_run_trade(self):
        """Budget otherwise starts at zero and nothing could ever fill."""
        import time

        from arbsim.sim.bot import RouteBot

        config = Config()
        route = make_route(pool=make_pool(volume_24h_usd=205_098.0))
        route.cex_volume_24h_usd = 102_185.0
        bot = RouteBot(route, config)  # started just now
        assert bot.participation_budget_usd(time.time()) > 0

    def test_missing_volume_data_does_not_halt_trading(self):
        """A silent, unexplained halt would be worse than no cap."""
        import time

        bot = self._bot(cex_volume=0.0, pool_volume=0.0)
        assert bot.participation_budget_usd(time.time()) == float("inf")

    def test_a_zero_rate_disables_the_cap(self):
        import time

        bot = self._bot(max_participation_rate=0.0)
        assert bot.participation_budget_usd(time.time()) == float("inf")

    def test_the_cap_actually_limits_a_live_run(self):
        config = Config()
        config.runtime.duration_seconds = 0.45
        config.runtime.poll_interval_seconds = 0.1
        config.capital.max_participation_rate = 1e-9  # effectively zero budget
        config.capital.participation_warmup_seconds = 1.0
        rpc = StubRpc({"base:0xpool": chain_price("0xPOOL", 2.0)})
        engine = build_engine(config, rpc, cex_mid=2.06)
        for route in engine.routes.values():
            route.cex_volume_24h_usd = 1_000.0
        result = asyncio.run(engine.run())
        assert result.trades == []
        bot = next(iter(engine.bots.values()))
        assert bot.stats.declined_participation >= 1


class TestUnconfirmableRoutes:
    def test_unsupported_chain_is_skipped_by_default(self):
        """Solana has no reader yet, so its routes cannot be confirmed."""
        config = Config()
        short_run(config)
        rpc = StubRpc({}, chains=("base",))
        engine = build_engine(config, rpc, cex_mid=2.06, chain="solana")
        result = asyncio.run(engine.run())
        assert result.trades == []
        assert engine.unconfirmed_skips >= 1
        assert engine.unsupported_chain_routes

    def test_unsupported_chain_trades_on_feed_when_allowed(self):
        config = Config()
        short_run(config)
        config.rpc.require_confirmation = False
        rpc = StubRpc({}, chains=("base",))
        engine = build_engine(config, rpc, cex_mid=2.06, chain="solana")
        result = asyncio.run(engine.run())
        assert result.trades
        assert all(trade.price_source == "feed" for trade in result.trades)

    def test_a_failed_read_is_skipped_not_silently_trusted(self):
        config = Config()
        short_run(config)
        rpc = StubRpc({})  # supports base, but returns nothing
        engine = build_engine(config, rpc, cex_mid=2.06)
        result = asyncio.run(engine.run())
        assert result.trades == []
        assert engine.unconfirmed_skips >= 1

    def test_disabling_rpc_restores_feed_pricing(self):
        config = Config()
        short_run(config)
        config.rpc.enabled = False
        engine = build_engine(config, StubRpc({}), cex_mid=2.06)
        result = asyncio.run(engine.run())
        assert engine.rpc is None
        assert result.trades
        assert all(trade.price_source == "feed" for trade in result.trades)

    def test_no_rpc_client_means_no_skipping(self):
        """Without a reader, requiring confirmation would halt everything."""
        config = Config()
        short_run(config)
        engine = build_engine(config, None, cex_mid=2.06)
        assert engine._require_confirmation is False
        assert asyncio.run(engine.run()).trades


class TestBudgetIsNotWastedOnUnconfirmableRoutes:
    """An unconfirmable route must stop competing for evaluation slots.

    Such a route keeps showing an apparent edge -- that is precisely why it
    gets flagged -- so without this it wins a slot every cycle forever while
    never being able to book anything, starving routes that can.
    """

    def test_a_failed_route_stops_consuming_budget(self):
        config = Config()
        config.runtime.duration_seconds = 0.45
        config.runtime.poll_interval_seconds = 0.1
        rpc = StubRpc({})  # supports base, never returns a price
        engine = build_engine(config, rpc, cex_mid=2.06)
        asyncio.run(engine.run())
        # Flagged and skipped on the first cycle, then excluded from the rest.
        assert engine.unreadable_pool_routes
        assert engine.unconfirmed_skips == 1

    def test_confirmable_routes_keep_their_slots(self):
        config = Config()
        config.runtime.duration_seconds = 0.35
        config.runtime.poll_interval_seconds = 0.1
        rpc = StubRpc({"base:0xpool": chain_price("0xPOOL", 2.0)})
        engine = build_engine(config, rpc, cex_mid=2.06)
        result = asyncio.run(engine.run())
        # It confirms and trades; the stale-repeat guard then stops it being
        # re-flagged, which is why confirmations do not keep accumulating.
        assert engine.confirmed_count >= 1
        assert result.trades
        assert not engine.unreadable_pool_routes

    def test_feed_priced_mode_does_not_block_anything(self):
        """With confirmation optional, an unreadable route still trades."""
        config = Config()
        config.runtime.duration_seconds = 0.35
        config.runtime.poll_interval_seconds = 0.1
        config.rpc.require_confirmation = False
        rpc = StubRpc({})
        engine = build_engine(config, rpc, cex_mid=2.06)
        assert asyncio.run(engine.run()).trades


class TestConfirmationAccounting:
    def test_divergence_is_recorded(self):
        config = Config()
        short_run(config)
        rpc = StubRpc({"base:0xpool": chain_price("0xPOOL", 2.02)})
        engine = build_engine(config, rpc)
        asyncio.run(engine.run())
        assert engine.confirmation_divergences
        assert engine.confirmation_divergences[0] == pytest.approx(0.01, rel=1e-6)

    def test_significant_divergence_is_counted(self):
        config = Config()
        short_run(config)
        config.rpc.warn_divergence = 0.005
        rpc = StubRpc({"base:0xpool": chain_price("0xPOOL", 2.10)})
        engine = build_engine(config, rpc)
        asyncio.run(engine.run())
        assert engine.significant_divergences >= 1

    def test_small_divergence_is_not_flagged(self):
        config = Config()
        short_run(config)
        config.rpc.warn_divergence = 0.05
        rpc = StubRpc({"base:0xpool": chain_price("0xPOOL", 2.001)})
        engine = build_engine(config, rpc)
        asyncio.run(engine.run())
        assert engine.significant_divergences == 0

    def test_confirmations_are_capped_per_tick(self):
        config = Config()
        short_run(config)
        config.rpc.max_confirmations_per_tick = 1
        rpc = StubRpc({"base:0xpool": chain_price("0xPOOL", 2.0)})
        engine = build_engine(config, rpc, cex_mid=2.06)
        asyncio.run(engine.run())
        assert engine.confirmed_count >= 1

    def test_zero_confirmation_cap_tracks_the_evaluation_cap(self):
        """The two caps must move together.

        Confirming fewer routes than are priced means the surplus is
        evaluated and then discarded unconfirmed, so raising the evaluation
        cap alone would silently shrink coverage instead of widening it.
        """
        config = Config()
        short_run(config)
        config.rpc.max_confirmations_per_tick = 0
        config.runtime.max_evaluations_per_tick = 5
        rpc = StubRpc({"base:0xpool": chain_price("0xPOOL", 2.0)})
        engine = build_engine(config, rpc, cex_mid=2.06)
        asyncio.run(engine.run())
        assert engine.confirmed_count >= 1

    def test_an_unreadable_pool_is_recorded_separately(self):
        """A supported chain whose pool cannot be probed is its own case."""
        config = Config()
        short_run(config)
        rpc = StubRpc({})  # supports base, returns no price for the pool
        engine = build_engine(config, rpc, cex_mid=2.06)
        asyncio.run(engine.run())
        assert engine.unreadable_pool_routes
        assert not engine.unsupported_chain_routes

    def test_tick_report_carries_the_confirmation_count(self):
        config = Config()
        short_run(config)
        rpc = StubRpc({"base:0xpool": chain_price("0xPOOL", 2.0)})
        engine = build_engine(config, rpc, cex_mid=2.06)
        result = asyncio.run(engine.run())
        assert any(tick.chain_confirmed >= 1 for tick in result.ticks)


class TestRpcClientPlumbing:
    def test_supports_known_and_unknown_chains(self):
        client = EvmRpcClient()
        assert client.supports("base")
        assert client.supports("BSC")
        assert not client.supports("solana")

    def test_configured_endpoints_override_defaults(self):
        client = EvmRpcClient(endpoints={"base": ["https://example.test"]})
        assert client._endpoints_for("base") == ("https://example.test",)

    def test_configured_endpoints_can_add_a_chain(self):
        client = EvmRpcClient(endpoints={"newchain": ["https://example.test"]})
        assert client.supports("newchain")

    def test_identity_cache_avoids_repeat_lookups(self):
        client = EvmRpcClient()
        identity = PoolIdentity(
            chain="base", address="0xA", token0="0x1", token1="0x2",
            decimals0=18, decimals1=6, kind="v2",
        )
        client._identities["base:0xa"] = identity
        assert asyncio.run(client.identity("base", "0xA")) is identity

    def test_unidentifiable_pools_are_not_retried(self):
        client = EvmRpcClient()
        client._unidentifiable.add("base:0xa")
        assert asyncio.run(client.identity("base", "0xA")) is None

    def test_empty_request_list_short_circuits(self):
        assert asyncio.run(EvmRpcClient().read_prices([])) == {}

    def test_chain_price_reports_whether_depth_is_exact(self):
        exact = chain_price("0xA", 1.0, reserve_base=1.0, reserve_quote=2.0)
        approximate = chain_price("0xA", 1.0)
        assert exact.has_exact_depth
        assert not approximate.has_exact_depth
