"""A route can only trade what it holds.

Until this was fixed nothing spent inventory. The only write to any bucket
added profit, so a route could trade in one direction without limit, and
the runs that looked best were the ones that did it most. In the 16.8-hour
run AKE pushed $17,340 of net one-directional flow on $1,000 of capital --
17 times what it held -- with zero rotations, because no bucket ever
emptied to trigger one. Replayed through real bucket flows that run kept
25% of its profit and the twelve-hour run kept 41%.

The sizing logic was always right: ``compute_quote_sizes`` caps each side
by the buckets it consumes. It was simply never given a bucket that moved.
"""

from __future__ import annotations

import pytest

from arbsim.config import Config
from arbsim.core.models import Direction, Strategy
from arbsim.sim.bot import RouteBot

from .factories import make_route


def _bot(strategy=Strategy.TWO_POINT) -> RouteBot:
    route = make_route(
        strategy=strategy,
        bridge_symbol="BNB-USDT" if strategy is Strategy.TRIANGULAR else "",
    )
    return RouteBot(route, Config())


class TestTheBucketsMove:
    def test_an_ask_spends_exchange_token_and_onchain_quote(self):
        bot = _bot()
        before = dict(vars(bot.inventory))  # raw: as_dict() rounds to cents
        bot._spend_inventory(bid=False, notional=100.0)
        after = bot.inventory
        assert after.cex_token_usd == pytest.approx(before["cex_token_usd"] - 100)
        assert after.dex_quote_usd == pytest.approx(before["dex_quote_usd"] - 100)
        assert after.dex_token_usd == pytest.approx(before["dex_token_usd"] + 100)
        assert after.cex_settlement_usd == pytest.approx(
            before["cex_settlement_usd"] + 100
        )

    def test_a_bid_is_the_mirror_image(self):
        bot = _bot()
        before = dict(vars(bot.inventory))  # raw: as_dict() rounds to cents
        bot._spend_inventory(bid=True, notional=100.0)
        after = bot.inventory
        assert after.dex_token_usd == pytest.approx(before["dex_token_usd"] - 100)
        assert after.cex_settlement_usd == pytest.approx(
            before["cex_settlement_usd"] - 100
        )
        assert after.cex_token_usd == pytest.approx(before["cex_token_usd"] + 100)
        assert after.dex_quote_usd == pytest.approx(before["dex_quote_usd"] + 100)

    def test_a_triangular_bid_spends_the_exchange_bridge_not_settlement(self):
        bot = _bot(Strategy.TRIANGULAR)
        before = dict(vars(bot.inventory))  # raw: as_dict() rounds to cents
        bot._spend_inventory(bid=True, notional=50.0)
        assert bot.inventory.cex_bridge_usd == pytest.approx(
            before["cex_bridge_usd"] - 50
        )
        assert bot.inventory.cex_settlement_usd == pytest.approx(
            before["cex_settlement_usd"]
        )

    @pytest.mark.parametrize("strategy", [Strategy.TWO_POINT, Strategy.TRIANGULAR])
    @pytest.mark.parametrize("bid", [True, False])
    def test_the_total_is_conserved(self, strategy, bid):
        """Flows are value-neutral at the trade price; only profit moves it."""
        bot = _bot(strategy)
        total = bot.inventory.total_usd
        bot._spend_inventory(bid=bid, notional=40.0)
        assert bot.inventory.total_usd == pytest.approx(total)


class TestOneWayFlowIsBounded:
    @pytest.mark.parametrize("strategy", [Strategy.TWO_POINT, Strategy.TRIANGULAR])
    def test_repeated_asks_exhaust_the_side(self, strategy):
        """The AKE shape: the same direction over and over."""
        bot = _bot(strategy)
        trades = 0
        while bot._inventory_available_usd(bid=False) >= 10.0 and trades < 1000:
            bot._spend_inventory(bid=False, notional=100.0)
            trades += 1
        assert trades < 10  # $1,000 of capital cannot fund a hundred of these
        assert bot._inventory_available_usd(bid=False) < 10.0

    def test_trading_the_other_way_refills_it(self):
        """Without active rebalancing the opposite gap is what restores a side."""
        bot = _bot()
        while bot._inventory_available_usd(bid=False) >= 10.0:
            bot._spend_inventory(bid=False, notional=100.0)
        bot._spend_inventory(bid=True, notional=100.0)
        assert bot._inventory_available_usd(bid=False) >= 10.0

    def test_no_bucket_goes_negative(self):
        bot = _bot()
        for _ in range(50):
            bot._spend_inventory(bid=False, notional=500.0)
        for value in bot.inventory.as_dict().values():
            assert value >= 0.0


class TestSettlementSpends:
    def _trip(self, notional=100.0, profit=1.0):
        from arbsim.core.profit import RoundTrip

        trip = RoundTrip(label="t", notional_usd=notional)
        trip.usd_out = notional
        trip.usd_in = notional + profit
        return trip

    @pytest.mark.parametrize(
        "side,bid",
        [
            ("bid", True),
            ("ask", False),
            (Direction.BUY_CEX_SELL_DEX.value, True),
            (Direction.BUY_DEX_SELL_CEX.value, False),
        ],
    )
    def test_settle_moves_the_buckets_for_every_side_label(self, side, bid):
        """Maker fills say bid/ask; taker fills say the direction. Both count."""
        bot = _bot()
        spent = "dex_token_usd" if bid else "cex_token_usd"
        before = getattr(bot.inventory, spent)
        record = bot._settle(
            self._trip(),
            style="taker",
            side=side,
            reference=2.0,
            bridge_price_usd=1.0,
            spread_bps=50.0,
            now=0.0,
        )
        assert record is not None
        assert getattr(bot.inventory, spent) == pytest.approx(before - 100.0)

    def test_profit_still_lands_in_settlement(self):
        bot = _bot()
        before = bot.inventory.total_usd
        bot._settle(
            self._trip(profit=2.5),
            style="taker",
            side=Direction.BUY_DEX_SELL_CEX.value,
            reference=2.0,
            bridge_price_usd=1.0,
            spread_bps=50.0,
            now=0.0,
        )
        assert bot.inventory.total_usd == pytest.approx(before + 2.5)
