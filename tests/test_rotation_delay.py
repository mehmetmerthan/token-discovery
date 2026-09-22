"""Inventory travels between venues slowly, in both directions, at a cost.

Rotation used to be instant and one-directional: token moved from the
exchange to the chain the moment a bucket ran low, and nothing ever moved
the other way, so a route that kept buying at the exchange ran out of
settlement funds and stopped. Real transfers take minutes, during which
the funds are spendable at neither venue.
"""

from __future__ import annotations

import pytest

from arbsim.config import Config
from arbsim.core.costs import CostLedger
from arbsim.core.models import ChainToken, Strategy
from arbsim.sim.bot import RouteBot
from arbsim.sim.portfolio import Inventory, rotate, rotate_liquidity

from .factories import make_chain_token, make_route


def _config(enabled: bool = True, patience: float = 0.0, earnings: float = 0.0) -> Config:
    config = Config()
    config.rotation.enabled = enabled
    config.rotation.patience_seconds = patience
    config.rotation.min_net_earnings_multiple = earnings
    config.rotation.withdrawal_delay_seconds = {"base": 600.0}
    config.rotation.deposit_delay_seconds = {"base": 120.0}
    return config


def _usdc() -> ChainToken:
    return make_chain_token(symbol="USDC", address="0xquote", withdrawal_fee=1.0)


class TestTransit:
    def test_a_withdrawal_lands_after_the_delay_less_its_fee(self):
        inventory = Inventory(cex_token_usd=500.0)
        route = make_route()  # base chain, 0.5 tokens of withdrawal fee
        outcome = rotate(
            route, inventory, "cex_token_usd", "dex_token_usd", 250.0,
            _config(), CostLedger(), 2.0, now=1_000.0,
        )
        assert outcome.ok
        assert outcome.cost_usd == pytest.approx(1.0)
        assert outcome.arrives_in_seconds == pytest.approx(600.0)
        assert inventory.cex_token_usd == pytest.approx(250.0)
        assert inventory.dex_token_usd == 0.0
        assert inventory.pending_usd("dex_token_usd") == pytest.approx(249.0)
        assert inventory.settle_transit(1_599.0) == 0
        assert inventory.dex_token_usd == 0.0
        assert inventory.settle_transit(1_600.0) == 1
        assert inventory.dex_token_usd == pytest.approx(249.0)
        assert inventory.in_transit == []

    def test_the_total_counts_what_is_in_transit(self):
        inventory = Inventory(cex_token_usd=500.0)
        rotate(
            make_route(), inventory, "cex_token_usd", "dex_token_usd", 250.0,
            _config(), CostLedger(), 2.0, now=0.0,
        )
        assert inventory.total_usd == pytest.approx(499.0)
        assert inventory.as_dict()["in_transit_usd"] == pytest.approx(249.0)

    def test_the_legacy_call_is_instant(self):
        inventory = Inventory(cex_token_usd=500.0)
        assert rotate_liquidity(make_route(), inventory, 250.0, Config(), CostLedger(), 2.0)
        assert inventory.dex_token_usd == pytest.approx(249.0)
        assert inventory.in_transit == []


class TestWithdrawalRules:
    def test_below_the_exchange_minimum_is_refused(self):
        route = make_route()
        route.chain_token = ChainToken(
            symbol="TKN", chain_id="base", address="0xbase",
            withdrawal_fee=0.5, withdrawal_min=200.0,
        )
        inventory = Inventory(cex_token_usd=500.0)
        outcome = rotate(
            route, inventory, "cex_token_usd", "dex_token_usd", 250.0,
            _config(), CostLedger(), 2.0, now=0.0,
        )
        assert not outcome.ok and "minimum" in outcome.reason
        assert inventory.cex_token_usd == pytest.approx(500.0)

    def test_disabled_withdrawals_are_refused(self):
        route = make_route()
        route.chain_token = make_chain_token(withdrawal_enabled=False)
        outcome = rotate(
            route, Inventory(cex_token_usd=500.0), "cex_token_usd", "dex_token_usd",
            250.0, _config(), CostLedger(), 2.0, now=0.0,
        )
        assert not outcome.ok and "disabled" in outcome.reason

    def test_a_fee_larger_than_the_amount_is_refused(self):
        route = make_route()
        route.chain_token = make_chain_token(withdrawal_fee=1_000.0)
        outcome = rotate(
            route, Inventory(cex_token_usd=500.0), "cex_token_usd", "dex_token_usd",
            50.0, _config(), CostLedger(), 2.0, now=0.0,
        )
        assert not outcome.ok and "fee" in outcome.reason


class TestDeposits:
    def test_a_token_deposit_pays_gas_and_waits(self):
        ledger = CostLedger()
        inventory = Inventory(dex_token_usd=500.0)
        outcome = rotate(
            make_route(gas_usd=0.02), inventory, "dex_token_usd", "cex_token_usd",
            250.0, _config(), ledger, 2.0, now=0.0,
        )
        assert outcome.ok
        assert outcome.cost_usd == pytest.approx(0.02)
        assert outcome.arrives_in_seconds == pytest.approx(120.0)
        assert ledger.gas_usd == pytest.approx(0.02)
        assert inventory.pending_usd("cex_token_usd") == pytest.approx(250.0)

    def test_the_quote_asset_needs_its_own_exchange_listing(self):
        route = make_route()
        assert route.quote_chain_token is None
        outcome = rotate(
            route, Inventory(dex_quote_usd=500.0), "dex_quote_usd",
            "cex_settlement_usd", 250.0, _config(), CostLedger(), 1.0, now=0.0,
        )
        assert not outcome.ok and "unknown" in outcome.reason

    def test_a_stablecoin_deposit_refills_settlement(self):
        route = make_route()
        route.quote_chain_token = _usdc()
        inventory = Inventory(dex_quote_usd=500.0)
        outcome = rotate(
            route, inventory, "dex_quote_usd", "cex_settlement_usd", 250.0,
            _config(), CostLedger(), 1.0, now=0.0,
        )
        assert outcome.ok
        inventory.settle_transit(120.0)
        assert inventory.cex_settlement_usd == pytest.approx(250.0)

    def test_a_stablecoin_withdrawal_pays_its_own_fee(self):
        route = make_route()
        route.quote_chain_token = _usdc()
        inventory = Inventory(cex_settlement_usd=500.0)
        outcome = rotate(
            route, inventory, "cex_settlement_usd", "dex_quote_usd", 250.0,
            _config(), CostLedger(), 1.0, now=0.0,
        )
        assert outcome.ok
        assert outcome.cost_usd == pytest.approx(1.0)
        assert inventory.pending_usd("dex_quote_usd") == pytest.approx(249.0)

    def test_a_bridge_deposit_lands_in_the_bridge_bucket(self):
        route = make_route(strategy=Strategy.TRIANGULAR, bridge_symbol="ETH-USDT")
        route.quote_chain_token = make_chain_token(symbol="ETH", address="")
        inventory = Inventory(dex_quote_usd=500.0)
        outcome = rotate(
            route, inventory, "dex_quote_usd", "cex_bridge_usd", 250.0,
            _config(), CostLedger(), 3_000.0, now=0.0,
        )
        assert outcome.ok
        inventory.settle_transit(1_000.0)
        assert inventory.cex_bridge_usd == pytest.approx(250.0)


class TestTheBotRebalances:
    def _drained_bot(self, enabled: bool = True, patience: float = 0.0) -> RouteBot:
        route = make_route()
        route.quote_chain_token = _usdc()
        bot = RouteBot(route, _config(enabled, patience))
        # The AKE shape: asks until the exchange token bucket is empty.
        for _ in range(3):
            bot._spend_inventory(bid=False, notional=100.0)
        assert bot.inventory.cex_token_usd == 0.0
        assert bot.inventory.dex_quote_usd == 0.0
        return bot

    def test_low_buckets_are_refilled_from_the_other_venue(self):
        bot = self._drained_bot()
        bot._rebalance(now=0.0, token_price_usd=2.0, bridge_price_usd=1.0)
        assert bot.stats.rotations == 2
        assert bot.inventory.pending_usd("cex_token_usd") == pytest.approx(250.0)
        assert bot.inventory.pending_usd("dex_quote_usd") == pytest.approx(249.0)
        assert bot.inventory.cex_token_usd == 0.0  # not yet
        assert bot._inventory_available_usd(bid=False) < 10.0

    def test_nothing_is_scheduled_twice(self):
        bot = self._drained_bot()
        bot._rebalance(now=0.0, token_price_usd=2.0, bridge_price_usd=1.0)
        bot._rebalance(now=10.0, token_price_usd=2.0, bridge_price_usd=1.0)
        assert bot.stats.rotations == 2

    def test_the_funds_arrive_and_the_side_can_trade_again(self):
        bot = self._drained_bot()
        bot._rebalance(now=0.0, token_price_usd=2.0, bridge_price_usd=1.0)
        bot._rebalance(now=121.0, token_price_usd=2.0, bridge_price_usd=1.0)
        assert bot.inventory.cex_token_usd == pytest.approx(250.0)
        bot._rebalance(now=601.0, token_price_usd=2.0, bridge_price_usd=1.0)
        assert bot.inventory.dex_quote_usd == pytest.approx(249.0)
        assert bot._inventory_available_usd(bid=False) == pytest.approx(249.0)

    def test_the_cost_comes_out_of_profit(self):
        bot = self._drained_bot()
        bot.realised_profit_usd = 10.0
        bot._rebalance(now=0.0, token_price_usd=2.0, bridge_price_usd=1.0)
        # $1 stablecoin withdrawal fee plus $0.02 of deposit gas.
        assert bot.realised_profit_usd == pytest.approx(10.0 - 1.02)
        assert bot.stats.travel_cost_usd == pytest.approx(1.02)

    def test_disabled_means_nothing_moves(self):
        bot = self._drained_bot(enabled=False)
        bot._rebalance(now=0.0, token_price_usd=2.0, bridge_price_usd=1.0)
        assert bot.stats.rotations == 0
        assert bot.inventory.in_transit == []

    def test_a_transfer_waits_for_the_opposite_gap_first(self):
        """A withdrawal fee can exceed the profit that emptied the bucket."""
        bot = self._drained_bot(patience=600.0)
        bot._rebalance(now=0.0, token_price_usd=2.0, bridge_price_usd=1.0)
        assert bot.stats.rotations == 0
        bot._rebalance(now=599.0, token_price_usd=2.0, bridge_price_usd=1.0)
        assert bot.stats.rotations == 0
        bot._rebalance(now=600.0, token_price_usd=2.0, bridge_price_usd=1.0)
        assert bot.stats.rotations == 2

    def test_a_bucket_that_recovers_resets_its_patience(self):
        bot = self._drained_bot(patience=600.0)
        bot._rebalance(now=0.0, token_price_usd=2.0, bridge_price_usd=1.0)
        # The opposite gap refills both low buckets for nothing.
        bot._spend_inventory(bid=True, notional=200.0)
        bot._rebalance(now=300.0, token_price_usd=2.0, bridge_price_usd=1.0)
        bot._spend_inventory(bid=False, notional=200.0)
        bot._rebalance(now=700.0, token_price_usd=2.0, bridge_price_usd=1.0)
        assert bot.stats.rotations == 0

    def test_the_shipped_default_waits_ten_minutes(self):
        assert Config().rotation.patience_seconds == pytest.approx(600.0)
        assert Config.load("config.yaml").rotation.patience_seconds == pytest.approx(600.0)

    def test_a_transfer_is_paid_from_what_the_route_has_netted(self):
        """MOG: a $2.50 deposit was made to enable a $0.11 trade."""
        route = make_route(gas_usd=2.50)
        route.quote_chain_token = _usdc()
        config = _config(earnings=2.0)
        bot = RouteBot(route, config)
        for _ in range(3):
            bot._spend_inventory(bid=False, notional=100.0)
        bot.realised_profit_usd = 0.11
        bot._rebalance(now=0.0, token_price_usd=2.0, bridge_price_usd=1.0)
        assert bot.stats.rotations == 0
        assert bot.stats.rotations_unearned == 2
        bot.realised_profit_usd = 10.0
        bot._rebalance(now=1.0, token_price_usd=2.0, bridge_price_usd=1.0)
        assert bot.stats.rotations == 2

    def test_the_shipped_default_requires_twice_the_cost(self):
        assert Config().rotation.min_net_earnings_multiple == pytest.approx(2.0)
        assert Config.load("config.yaml").rotation.min_net_earnings_multiple == pytest.approx(2.0)

    def test_a_preview_moves_nothing(self):
        from arbsim.sim.portfolio import rotate

        inventory = Inventory(cex_token_usd=500.0)
        ledger = CostLedger()
        outcome = rotate(
            make_route(), inventory, "cex_token_usd", "dex_token_usd", 250.0,
            _config(), ledger, 2.0, now=0.0, preview=True,
        )
        assert outcome.ok and outcome.cost_usd == pytest.approx(1.0)
        assert inventory.cex_token_usd == pytest.approx(500.0)
        assert inventory.in_transit == []
        assert ledger.withdrawal_usd == 0.0

    def test_a_refused_transfer_is_counted(self):
        route = make_route()
        route.chain_token = make_chain_token(withdrawal_enabled=False)
        bot = RouteBot(route, _config(patience=0.0))
        for _ in range(3):
            bot._spend_inventory(bid=True, notional=100.0)  # drains dex_token
        bot._rebalance(now=0.0, token_price_usd=2.0, bridge_price_usd=1.0)
        assert bot.stats.rotations_refused >= 1

    def test_the_screen_settles_and_rebalances_every_cycle(self):
        import time

        from .factories import make_pool

        bot = self._drained_bot()
        pool = make_pool(price_native=2.0).to_pool()
        now = time.time()
        bot.screen(pool, 1.999, 2.001, 1.0, now)
        assert bot.stats.rotations == 2
        bot.screen(pool, 1.999, 2.001, 1.0, now + 700.0)
        assert bot.inventory.cex_token_usd == pytest.approx(250.0)
        assert bot.inventory.dex_quote_usd == pytest.approx(249.0)
