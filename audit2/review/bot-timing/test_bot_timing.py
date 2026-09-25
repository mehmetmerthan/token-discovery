"""Reproductions for the bot-timing review: decision path, gating, drift sampling.

Run:  ./venv/Scripts/python.exe -m pytest -q -o addopts="" -p no:cacheprovider audit2/review/bot-timing/

Each test asserts the CURRENT behaviour of the code (so the suite passes)
and its docstring says why that behaviour is a finding. Nothing under
arbsim/ is modified.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from arbsim.config import Config  # noqa: E402
from arbsim.core.models import Direction  # noqa: E402
from arbsim.core.profit import RoundTrip  # noqa: E402
from arbsim.sim.bot import RouteBot  # noqa: E402
from arbsim.sim.drift import MIN_SAMPLES, ExecutionDrift  # noqa: E402
from tests.factories import make_book, make_pool, make_route  # noqa: E402

BIG = dict(price_usd=2.0, reserve_base=5_000_000.0)


# ---------------------------------------------------------------------------
# Finding 1: on Ethereum the follow-up sample is block-granular, not 6 s
# ---------------------------------------------------------------------------

class TestEthereumFollowupsAreBlockGranular:
    """The engine reads the pool every 6 s; Ethereum seals a block every
    12 s. Two consecutive reads land in the same block about half the
    time, so half of a route's conditional samples are exactly 0 bps --
    not because the pool held still after the trade condition but because
    the chain state cannot change inside a block. The other half is a full
    one-block move recorded as a 6 s move and then scaled UP by
    sqrt(15/6) = 1.58 for the 15 s latency.

    Symptom in audit2/engine_run: PHA (ethereum) has 42 conditional samples
    with typical_closing_bps = 0.000 (the median sample is exactly zero),
    13 of its 23 trades carry no drift leg (a 0.0 draw appends none) and
    the other 10 are charged -105.6 to -668.8 bps, i.e. one-block moves
    times 1.58. FLOKI, ANYONE, DUSK and QNT (all ethereum) also report a
    typical closing move of -0.0.
    """

    @staticmethod
    def _drift_from_twelve_second_blocks(latency: float, ticks: int, move_per_block: float):
        drift = ExecutionDrift(latency_seconds=latency, seed=7)
        price = 1.0
        for index in range(ticks):
            # Two reads per block: the price only changes on even ticks.
            if index % 2 == 0 and index > 0:
                price *= 1.0 + move_per_block / 10_000.0  # pool climbs toward the CEX bid: closing
            drift.observe(6.0 * index, price, gap_open=True, closing_direction=1)
        return drift

    def test_half_the_samples_are_exact_zeros_from_the_same_block(self):
        drift = self._drift_from_twelve_second_blocks(15.0, 2 * MIN_SAMPLES + 2, 100.0)
        samples = [move for move, _ in drift._conditional]
        zeros = sum(1 for move in samples if move == 0.0)
        assert len(samples) == 2 * MIN_SAMPLES + 1
        assert zeros == (len(samples) + 1) // 2  # every other read is the same block
        # The median sample is exactly zero, as PHA's typical_closing_bps is.
        assert drift.typical_closing_bps() == 0.0

    def test_the_nonzero_half_is_a_one_block_move_scaled_as_if_six_seconds(self):
        drift = self._drift_from_twelve_second_blocks(15.0, 2 * MIN_SAMPLES + 1, 100.0)
        draws = [drift.draw_bps() for _ in range(400)]
        nonzero = [d for d in draws if d != 0.0]
        zero = [d for d in draws if d == 0.0]
        # About half the draws charge nothing at all...
        assert 0.35 < len(zero) / len(draws) < 0.65
        # ...and the rest charge the 12 s block move times sqrt(15 / 6).
        expected = -100.0 * (15.0 / 6.0) ** 0.5
        assert all(d == pytest.approx(expected, rel=1e-3) for d in nonzero)
        # Had the sample been taken per block (12 s), the same latency
        # would scale it by sqrt(15 / 12) = 1.12, not 1.58.
        assert (15.0 / 6.0) ** 0.5 / (15.0 / 12.0) ** 0.5 == pytest.approx(1.414, rel=1e-3)

    def test_a_thin_draw_ignores_the_zeros_and_takes_the_inflated_move(self):
        """Below MIN_SAMPLES the draw is max(samples): the zeros never win,
        so an Ethereum route's first trades are charged 1.58x the block
        move (QNT -176.7, DUSK -70.4 bps in the run), while its later
        trades draw zero half the time."""
        drift = self._drift_from_twelve_second_blocks(15.0, 4, 100.0)  # 3 samples: 0, 100, 0
        assert drift.conditional_count == 3
        assert drift.draw_bps() == pytest.approx(-100.0 * (15.0 / 6.0) ** 0.5, rel=1e-3)
        assert drift.thin_draws == 1


# ---------------------------------------------------------------------------
# Finding 2: a thin draw from favourable follow-ups credits a gain
# ---------------------------------------------------------------------------

class TestThinFavourableDrawIsAGain:
    """draw_bps() with fewer than MIN_SAMPLES own follow-ups returns
    -max(moves). When every follow-up so far widened the gap the "most
    adverse" one is still favourable, so a single observation credits the
    trade a gain. The pooled fallback for a route with no samples is
    clamped to adverse-only (max(0, ...)); the own-sample thin draw is not.
    WOD in audit2/engine_run drew +0.68 bps on one trade this way."""

    def test_one_widening_followup_credits_the_trade(self):
        drift = ExecutionDrift(latency_seconds=2.0, seed=1)
        drift.observe(0.0, 1.0, gap_open=True, closing_direction=1)
        drift.observe(6.0, 0.997)  # the pool fell 30 bps AWAY from the CEX bid: widening
        assert drift.conditional_count == 1
        draw = drift.draw_bps()
        assert draw > 0  # a gain, from one sample
        assert draw == pytest.approx(30.0 * (2.0 / 6.0) ** 0.5, rel=1e-2)
        assert drift.thin_draws == 1


# ---------------------------------------------------------------------------
# Finding 3: one implausible screen reading raises the believability ceiling
# ---------------------------------------------------------------------------

class TestImplausibleEdgePollutesTheBelievabilityCeiling:
    """screen() records the edge in spread_samples BEFORE _edge_is_plausible
    rejects it, and _outcome_is_believable uses spread_samples.maximum
    (the running maximum over every value ever added, not the reservoir).
    One bad tick therefore lifts the route's believability ceiling for the
    rest of the run. PHA in audit2/engine_run had 2 implausible readings."""

    @staticmethod
    def _bot_with_history(edges_bps):
        bot = RouteBot(make_route(pool=make_pool(price_native=2.0, **BIG)), Config())
        pool = make_pool(price_native=2.0, **BIG).to_pool()
        now = time.time()
        for edge in edges_bps:
            bid = 2.0 * (1.0 + edge / 10_000.0)
            bot.screen(pool, bid, bid * 1.0005, 1.0, now)
        return bot

    @staticmethod
    def _trip(realised_bps: float, cost_bps: float, notional: float = 100.0) -> RoundTrip:
        trip = RoundTrip(label="x")
        trip.notional_usd = notional
        trip.spend(notional, "cex_market_buy_token")
        trip.receive(notional * (1.0 + realised_bps / 10_000.0), "dex_sell_token")
        trip.ledger.cex_fees_usd += notional * cost_bps / 10_000.0
        return trip

    def test_without_the_bad_tick_a_wide_win_is_refused(self):
        bot = self._bot_with_history([50.0] * 70)  # p90 and max both 50 bps
        assert bot.stats.rejected_implausible_edge == 0
        trip = self._trip(realised_bps=700.0, cost_bps=50.0)
        assert not bot._outcome_is_believable(trip, Direction.BUY_DEX_SELL_CEX)

    def test_one_implausible_reading_admits_it(self):
        bot = self._bot_with_history([50.0] * 70 + [5_000.0])
        assert bot.stats.rejected_implausible_edge == 1
        assert bot.spread_samples.maximum == pytest.approx(5_000.0)
        trip = self._trip(realised_bps=700.0, cost_bps=50.0)
        # Same trade, same plausible history (max 50 bps): now believable.
        assert bot._outcome_is_believable(trip, Direction.BUY_DEX_SELL_CEX)
        # Only the absolute 1,000 bps ceiling remains.
        assert bot._outcome_is_believable(self._trip(950.0, 40.0), Direction.BUY_DEX_SELL_CEX)


# ---------------------------------------------------------------------------
# Finding 4: the screen's repeat guard compares the feed with the chain
# ---------------------------------------------------------------------------

class TestScreenRepeatGuardMixesFeedAndChain:
    """After a trade, last_trade_reference is the CHAIN price the trade was
    priced at. The screen then compares the FEED reference (DexScreener,
    ~30 s behind) against it and returns "stale repeat" whenever the two
    are within 5 bps -- which is the normal case right after a trade
    (feed-vs-chain median 1.99 bps in audit2/engine_run) even when the
    chain has since moved by far more than 5 bps. The route loses its
    evaluation slot, so the chain-priced check that would have passed
    never runs. 220 "price unmoved since this route traded" refusals in
    the 2-hour run mix this screen-side block with the correct
    evaluate-side one."""

    def test_feed_unchanged_chain_moved_is_refused_at_the_screen(self):
        route = make_route(pool=make_pool(price_native=2.0, **BIG))
        bot = RouteBot(route, Config())
        now = time.time()
        chain_pool = make_pool(price_native=2.0, **BIG).to_pool()
        above = make_book(mid=2.06, size_per_level=50_000.0)  # CEX bids 300 bps above the pool

        # First chain-priced evaluation: opens the drift sample, sends nothing
        # (require_own_followup); the follow-up closes it; the next one trades.
        bot.evaluate(chain_pool, above, None, 1.0, now, price_source="chain")
        assert bot.gap_open and not bot.trades
        bot.observe_chain(now + 6.0, chain_pool)
        records = bot.evaluate(chain_pool, make_book(mid=2.06, size_per_level=50_000.0, sequence=2),
                               None, 1.0, now + 12.0, price_source="chain")
        assert len(records) == 1
        assert bot.last_trade_reference == pytest.approx(2.0)

        # Next cycle. The chain has moved 500 bps (2.0 -> 2.10) and the CEX
        # bid still sits 300 bps above the new pool price: a fresh gap.
        # The feed, 30 s behind, still shows 2.0.
        feed_pool = make_pool(price_native=2.0, **BIG).to_pool()
        signal = bot.screen(feed_pool, top_bid=2.163, top_ask=2.164, bridge_price_usd=1.0, now=now + 18.0)
        assert signal.reason == "stale repeat"
        assert not signal.needs_execution
        # The chain-priced guard that evaluate() would apply passes.
        assert bot._reference_has_moved(2.10)
        assert bot.stats.rejected_stale_repeat == 1
