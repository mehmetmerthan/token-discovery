"""A pool must not be sized against beyond what it was measured to honour.

A concentrated pool reports ``liquidity_usd`` as a total, not a depth. The
simulator synthesises a reserve from that total and prices by constant
product, which is right when the liquidity sits near spot and badly wrong
when it does not -- and nothing in the feed separates the two.

Quoted against the real routers at five sizes, 54 of 57 tradeable pools
agreed with the model to within a basis point. Three did not:

    SUSHI   -144 bps at $25     -4,128 bps at $1,000
    BLUAI    -21 bps at $25       -761 bps at $1,000
    BR       -19 bps at $25       -695 bps at $1,000

BR's one trade in the twelve-hour run went out at $250, where the shortfall
is -184 bps against a realised +31: a loss booked as a win. It cost $0.78
only because the size was small. SUSHI never traded; a $1,000 cycle there
would have given back 41% of the notional while the report showed profit.

The two failures to guard against are opposite. Sizing into a pool that
cannot pay is the one that costs money. Refusing a pool that is merely
unmeasured, or capping one that is fine, costs edge -- so the ceiling has
to bind only where it was actually measured to bind.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from arbsim.config import Config
from arbsim.discovery.depth import DepthAudit
from arbsim.sim.bot import RouteBot

from .factories import make_route


def _bot(max_notional, floor=10.0, **kw) -> RouteBot:
    config = Config()
    config.capital.min_trade_usd = floor
    route = replace(make_route(**kw), max_notional_usd=max_notional)
    return RouteBot(route, config)


class TestTheCeilingBinds:
    def test_a_trade_inside_the_ceiling_is_untouched(self):
        bot = _bot(max_notional=500.0)
        assert bot._cap_to_measured_depth(250.0) == pytest.approx(250.0)

    def test_a_trade_above_the_ceiling_is_trimmed_to_it(self):
        """BR: honest to $25, quoted -184 bps at the $250 it actually traded."""
        bot = _bot(max_notional=25.0)
        assert bot._cap_to_measured_depth(250.0) == pytest.approx(25.0)
        assert bot.stats.trimmed_to_depth == 1

    def test_a_trade_exactly_at_the_ceiling_passes(self):
        bot = _bot(max_notional=250.0)
        assert bot._cap_to_measured_depth(250.0) == pytest.approx(250.0)
        assert bot.stats.trimmed_to_depth == 0

    def test_a_ceiling_below_the_economic_floor_refuses_outright(self):
        """SUSHI: -144 bps at the smallest size the engine can send."""
        bot = _bot(max_notional=0.0)
        assert bot._cap_to_measured_depth(250.0) == 0.0
        assert bot.stats.declined_shallow_pool == 1
        assert bot.stats.trimmed_to_depth == 0


class TestWhatMustNotBind:
    def test_an_unaudited_route_sizes_as_before(self):
        """None means never measured, not measured-and-zero."""
        bot = _bot(max_notional=None)
        assert bot._cap_to_measured_depth(1_000.0) == pytest.approx(1_000.0)
        assert bot.stats.trimmed_to_depth == 0
        assert bot.stats.declined_shallow_pool == 0

    def test_a_clean_pool_at_full_capital_is_not_capped(self):
        """54 of 57 pools; capping them would cost edge for nothing."""
        bot = _bot(max_notional=1_000.0)
        assert bot._cap_to_measured_depth(1_000.0) == pytest.approx(1_000.0)
        assert bot.stats.trimmed_to_depth == 0


class TestTheAuditDistinguishesSilenceFromHealth:
    def test_a_refusal_is_not_counted_as_verified(self):
        """"We asked and it was fine" must not look like "we could not ask"."""
        audit = DepthAudit()
        audit.refused.append("GIGGLE")
        assert audit.verified == 0
        assert "refused" in audit.summary()

    def test_an_unquotable_venue_is_reported_apart_from_a_refusal(self):
        """The first wired run zeroed BTC, ETH, CAKE and VIRTUAL.

        Their pools are not thin; we simply have no quoter for the venue.
        Refusing to trade on the strength of our own missing table is a
        different bug, not caution, so the two must not share a bucket.
        """
        audit = DepthAudit()
        audit.unsupported.append("ETH")
        audit.refused.append("GIGGLE")
        summary = audit.summary()
        assert "1 unquotable venue" in summary
        assert "1 refused" in summary

    def test_the_summary_names_each_outcome(self):
        audit = DepthAudit()
        audit.verified = 54
        audit.capped.append(("BR", 25.0, -183.8))
        audit.dropped.append(("SUSHI", -144.2))
        summary = audit.summary()
        assert "54 verified" in summary
        assert "1 capped" in summary
        assert "1 dropped" in summary
