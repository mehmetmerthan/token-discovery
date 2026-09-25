"""Independent audit, dimension: book walking, book memory, drift, own impact.

Each test class is one candidate finding.  A test that PASSES here proves the
behaviour it describes (the assertions state what the code does, not what it
should do).  Run from the repository root::

    ./venv/Scripts/python.exe -m pytest -q -o addopts="" -p no:cacheprovider \
        audit2/review/bookmemory-drift-impact/

Nothing here touches the network, out/ or runs/.
"""

from __future__ import annotations

import math
import os
import sys
import time
from collections import Counter

import pytest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from arbsim.config import Config  # noqa: E402
from arbsim.core.amm import Pool, Side, apply_swap, spot_price  # noqa: E402
from arbsim.core.models import Direction  # noqa: E402
from arbsim.core.orderbook import BookFill, Level, OrderBook  # noqa: E402
from arbsim.core.profit import RoundTrip  # noqa: E402
from arbsim.sim.bookmemory import BookMemory  # noqa: E402
from arbsim.sim.bot import RouteBot  # noqa: E402
from arbsim.sim.drift import MIN_SAMPLES, ExecutionDrift  # noqa: E402
from tests.factories import make_pool, make_route  # noqa: E402

DEEP = 50_000_000.0


def _bids(*levels: tuple[float, float], sequence: int = 0) -> OrderBook:
    return OrderBook(
        symbol="TKN-USDT",
        bids=tuple(Level(p, s) for p, s in levels),
        asks=(Level(9.99, 1_000.0),),
        timestamp_ms=1,
        sequence=sequence,
    )


def _sell_all_at_top(memory: BookMemory, book: OrderBook, now: float, owner="r") -> None:
    """Sell exactly the top bid's size, so the level is taken whole."""
    fill = book.sell_base(book.bids[0].size)
    memory.record("TKN-USDT", "bids", fill, now, book, owner=owner)


def _available(memory: BookMemory, book: OrderBook, now: float) -> dict[float, float]:
    reduced = memory.effective(book, now)
    return {level.price: level.size for level in reduced.bids}


# ---------------------------------------------------------------------------
# Finding 1 (overstates): a follow-up read inside one block is a zero sample
# ---------------------------------------------------------------------------


class TestSubBlockZeroSamples:
    """On a 12-second chain the engine's 6-second follow-up read lands inside
    the same block about half the time.  The pool then shows exactly the
    price it showed when the gap opened, and the conditional sample is
    exactly 0.0 bps.  ``_to_latency`` cannot rescale a zero, so the model's
    draw for a 15-second latency carries the 6-second point mass at zero,
    and a zero draw leaves no leg, no cost and no counter on the trade.

    audit2/engine_run (2 h, today's build): PHA on Ethereum drew exactly 0.0
    on 13 of 23 trades ($32.65 booked on them, the other 10 charged $49.96).
    """

    def test_same_block_follow_up_is_a_zero_sample_at_any_latency(self):
        drift = ExecutionDrift(latency_seconds=15.0, seed=1)
        drift.observe(0.0, 1.0)
        drift.open_gap(0.0, 1.0, closing_direction=+1)
        drift.observe(6.0, 1.0)  # same block: identical price
        assert drift.conditional_count == 1
        assert drift._conditional[0] == (0.0, 6.0)
        # The rescaling has nothing to scale.
        assert drift._to_latency(0.0, 6.0) == 0.0
        assert drift.draw_bps() == 0.0
        # A real move over the same 6 s is scaled UP for the 15 s latency.
        assert drift._to_latency(169.0, 6.0) == pytest.approx(169.0 * math.sqrt(15.0 / 6.0))

    def test_the_zero_point_mass_survives_into_the_bootstrap(self):
        """PHA-like: 57% of follow-ups zero, the rest a reversal."""
        drift = ExecutionDrift(latency_seconds=15.0, seed=7)
        for _ in range(24):
            drift._conditional.append((0.0, 6.0))
        for _ in range(18):
            drift._conditional.append((169.0, 6.0))
        assert drift.conditional_ready
        draws = Counter(round(drift.draw_bps(), 2) for _ in range(4_000))
        share_zero = draws[0.0] / 4_000
        # The 6-second zero share is carried to a 15-second latency unchanged.
        assert 0.52 <= share_zero <= 0.62
        # Whereas a 15 s window on a 12 s chain always contains a block, so a
        # zero share this high cannot be what a 15 s exposure looks like.

    def test_a_zero_draw_leaves_no_leg_and_no_counter(self):
        config = Config()
        config.execution.model_drift = True
        bot = RouteBot(make_route(pool=make_pool(reserve_base=DEEP)), config)
        bot.drift._conditional.append((0.0, 6.0))
        trip = RoundTrip(label="t")
        trip.notional_usd = 200.0
        trip.receive(201.0, "cex_market_sell_token")
        bot._apply_execution_drift(trip, Direction.BUY_CEX_SELL_DEX)
        assert trip.usd_in == 201.0
        assert not any(leg.get("leg") == "execution drift" for leg in trip.legs)
        assert bot.stats.drifted_trades == 0
        assert bot.stats.undrifted_trades == 0  # invisible in the report
        assert bot.drift.conditional_draws == 1  # only the draw counter moves


# ---------------------------------------------------------------------------
# Finding 2 (understates): the thin rule charges the single worst follow-up,
# scaled up for a long latency and never down for a long sample
# ---------------------------------------------------------------------------


class TestThinDrawIsTheWorstSampleScaledUp:
    """Documented design, quantified: PHA (Ethereum, 15 s latency) was
    charged -267.19 bps four times and -668.78 bps once (-$13.95 on a
    $208.58 trade); the -668.78 is one 423 bps six-second move times
    sqrt(15/6).  A 30-second sample is charged whole at a 2-second latency.
    """

    def test_worst_of_fewer_than_eight_is_charged_to_every_trade(self):
        drift = ExecutionDrift(latency_seconds=15.0, seed=3)
        drift._conditional.extend([(5.0, 6.0), (423.0, 6.0)])
        draws = [drift.draw_bps() for _ in range(20)]
        assert all(d == pytest.approx(-423.0 * math.sqrt(15.0 / 6.0)) for d in draws)
        assert drift.thin_draws == 20
        assert min(draws) == pytest.approx(-668.8, abs=0.1)

    def test_a_thirty_second_sample_is_charged_whole_at_two_seconds(self):
        drift = ExecutionDrift(latency_seconds=2.0, seed=3)
        drift._conditional.append((100.0, 30.0))
        assert drift.draw_bps() == -100.0
        # sqrt-time would have said 100 * sqrt(2/30) = 25.8 bps.
        assert 100.0 * math.sqrt(2.0 / 30.0) == pytest.approx(25.8, abs=0.1)

    def test_all_favourable_thin_samples_credit_the_least_favourable(self):
        """The mirror image: with only favourable follow-ups on record the
        'most adverse' is a credit, drawn deterministically (WOD's first
        trade in audit2/engine_run: +0.68 bps)."""
        drift = ExecutionDrift(latency_seconds=2.0, seed=3)
        drift._conditional.extend([(-40.0, 6.0), (-10.0, 6.0)])
        assert drift.draw_bps() == pytest.approx(10.0 * math.sqrt(2.0 / 6.0))


# ---------------------------------------------------------------------------
# Finding 3 (overstates): a moved order whose size changed is eaten again
# ---------------------------------------------------------------------------


class TestMovedOrderWithChangedSizeIsEatenAgain:
    """The relocation rule needs the moved level to show exactly the size it
    last showed.  A maker who re-quotes 124 where it had 125 (one token
    filled elsewhere, or a re-sized quote) is new liquidity to the memory
    and its order is taken whole a second time.
    """

    def test_exact_size_is_followed_but_one_token_less_is_not(self):
        t0 = 1_000.0
        first = _bids((2.059, 125.0), (1.90, 100_000.0), sequence=1)

        followed = BookMemory()
        _sell_all_at_top(followed, first, t0)
        moved_same = _bids((2.058, 125.0), (1.90, 100_000.0), sequence=2)
        assert _available(followed, moved_same, t0 + 6.0).get(2.058, 0.0) == 0.0
        assert followed.relocated == 1

        lost = BookMemory()
        _sell_all_at_top(lost, first, t0)
        moved_smaller = _bids((2.058, 124.0), (1.90, 100_000.0), sequence=2)
        assert _available(lost, moved_smaller, t0 + 6.0)[2.058] == 124.0
        assert lost.relocated == 0 and lost.gone == 1

    def test_the_second_fill_books_the_whole_moved_order(self):
        memory = BookMemory()
        t0 = 1_000.0
        first = _bids((2.059, 125.0), (1.90, 100_000.0), sequence=1)
        _sell_all_at_top(memory, first, t0)
        second = _bids((2.058, 124.0), (1.90, 100_000.0), sequence=2)
        reduced = memory.effective(second, t0 + 6.0)
        fill = reduced.sell_base(124.0)
        assert not fill.exhausted
        assert fill.quote_amount == pytest.approx(2.058 * 124.0)


# ---------------------------------------------------------------------------
# Finding 4 (understates): a vanished level binds to a stranger's order of
# the same size and follows it for as long as it reappears
# ---------------------------------------------------------------------------


class TestMisbindingToAStranger:
    def test_a_cancelled_order_binds_to_another_makers_same_size_order(self):
        memory = BookMemory()
        t0 = 1_000.0
        first = _bids((2.059, 125.0), (1.90, 100_000.0), sequence=1)
        _sell_all_at_top(memory, first, t0)
        # Our maker cancels; a different maker posts 125 lower down.
        stranger = _bids((2.050, 125.0), (1.90, 100_000.0), sequence=2)
        assert _available(memory, stranger, t0 + 6.0).get(2.050, 0.0) == 0.0
        assert memory.relocated == 1
        # The stranger re-quotes every tick and stays refused for the whole
        # of the run, well past the 300 s relocation window.
        price = 2.050
        for tick in range(1, 120):
            price = round(price - 0.001, 3)
            book = _bids((price, 125.0), (1.90, 100_000.0), sequence=2 + tick)
            assert _available(memory, book, t0 + 6.0 * (tick + 1)).get(price, 0.0) == 0.0
        assert memory.relocation_hops == 120
        assert memory.remembered("TKN-USDT") == 1

    def test_a_round_size_is_enough_to_bind(self):
        """Two makers with round sizes: the order that vanished binds to the
        first fresh same-size level in price order, not to its own."""
        memory = BookMemory()
        t0 = 1_000.0
        first = _bids((2.059, 1_000.0), (2.040, 1_000.0), (1.90, 100_000.0), sequence=1)
        _sell_all_at_top(memory, first, t0)
        # Ours moved to 2.045; the 2.040 maker also re-quoted to 2.050 (fresh).
        second = _bids((2.050, 1_000.0), (2.045, 1_000.0), (1.90, 100_000.0), sequence=2)
        available = _available(memory, second, t0 + 6.0)
        assert available.get(2.050, 0.0) == 0.0  # the stranger is refused
        assert available[2.045] == 1_000.0  # ours is fully available again


# ---------------------------------------------------------------------------
# Coverage (no finding): two routes on one market in one tick
# ---------------------------------------------------------------------------


class TestTwoRoutesOneTick:
    def test_the_second_route_prices_the_book_less_the_first_routes_fill(self):
        memory = BookMemory()
        t0 = 1_000.0
        book = _bids((2.059, 125.0), (1.90, 100_000.0), sequence=1)
        # Route A takes 50 of the 125.
        fill_a = memory.effective(book, t0).sell_base(50.0)
        memory.record("TKN-USDT", "bids", fill_a, t0, book, owner="A")
        # Route B, same tick, same snapshot, its own sequence memory.
        assert not memory.unchanged_since_fill(book, "B")
        assert memory.unchanged_since_fill(book, "A")
        assert _available(memory, book, t0)[2.059] == 75.0
        fill_b = memory.effective(book, t0).sell_base(75.0)
        memory.record("TKN-USDT", "bids", fill_b, t0, book, owner="B")
        # Next tick the maker moves the (still 125-sized) order: both follow.
        moved = _bids((2.058, 125.0), (1.90, 100_000.0), sequence=2)
        assert _available(memory, moved, t0 + 6.0).get(2.058, 0.0) == 0.0
        assert memory.relocated == 2 and memory.relocation_hops == 1


# ---------------------------------------------------------------------------
# Coverage (no finding): book walk arithmetic and subtraction
# ---------------------------------------------------------------------------


class TestBookWalkArithmetic:
    def test_buy_walk_sums_and_slippage_sign(self):
        book = OrderBook(
            symbol="X", bids=(Level(1.0, 1.0),),
            asks=(Level(2.00, 10.0), Level(2.10, 10.0), Level(2.50, 10.0)),
        )
        fill = book.buy_with_quote(20.0 + 21.0 + 2.5)
        assert fill.base_amount == pytest.approx(21.0)
        assert fill.quote_amount == pytest.approx(43.5)
        assert fill.consumed == ((2.0, 10.0), (2.1, 10.0), (2.5, 1.0))
        assert fill.slippage == pytest.approx(43.5 / 21.0 / 2.0 - 1.0)
        assert fill.slippage > 0 and not fill.exhausted
        assert book.buy_with_quote(1_000.0).exhausted

    def test_sell_walk_sums_and_slippage_sign(self):
        book = OrderBook(
            symbol="X", asks=(Level(9.0, 1.0),),
            bids=(Level(2.00, 10.0), Level(1.90, 10.0)),
        )
        fill = book.sell_base(15.0)
        assert fill.quote_amount == pytest.approx(20.0 + 9.5)
        assert fill.consumed == ((2.0, 10.0), (1.9, 5.0))
        assert fill.slippage == pytest.approx(1.0 - (29.5 / 15.0) / 2.0)
        assert fill.slippage > 0
        assert book.sell_base(25.0).exhausted

    def test_less_removes_exactly_what_was_taken(self):
        book = _bids((2.059, 125.0), (2.050, 10.0), (1.90, 100_000.0))
        reduced = book.less(None, {2.059: 100.0, 2.050: 10.0})
        assert [(l.price, l.size) for l in reduced.bids] == [(2.059, 25.0), (1.90, 100_000.0)]
        # Taking more than the level holds drops it; the levels below stand.
        assert [l.price for l in book.less(None, {2.059: 1_000.0}).bids] == [2.05, 1.90]


# ---------------------------------------------------------------------------
# Coverage (no finding): drift sign for both trade directions
# ---------------------------------------------------------------------------


class TestDriftSignByDirection:
    def _bot(self) -> RouteBot:
        config = Config()
        config.execution.model_drift = True
        return RouteBot(make_route(pool=make_pool(reserve_base=DEEP, chain_id="bsc")), config)

    def test_buy_cex_sell_dex_is_hurt_by_a_falling_pool(self):
        bot = self._bot()
        # bid marketable -> closing direction -1; the pool then falls 50 bps.
        bot.drift.observe(0.0, 2.0)
        bot.drift.open_gap(0.0, 2.0, -1)
        bot.drift.observe(6.0, 2.0 * (1 - 0.005))
        trip = RoundTrip(label="t"); trip.notional_usd = 100.0
        trip.receive(101.0, "dex_sell_token")
        bot._apply_execution_drift(trip, Direction.BUY_CEX_SELL_DEX)
        assert trip.usd_in == pytest.approx(101.0 - 100.0 * 0.005)

    def test_buy_dex_sell_cex_is_hurt_by_a_rising_pool(self):
        bot = self._bot()
        bot.drift.observe(0.0, 2.0)
        bot.drift.open_gap(0.0, 2.0, +1)
        bot.drift.observe(6.0, 2.0 * (1 + 0.005))
        trip = RoundTrip(label="t"); trip.notional_usd = 100.0
        trip.receive(101.0, "cex_market_sell_token")
        bot._apply_execution_drift(trip, Direction.BUY_DEX_SELL_CEX)
        assert trip.usd_in == pytest.approx(101.0 - 100.0 * 0.005)


# ---------------------------------------------------------------------------
# Finding 5 (info): own impact is cleared by the very flow the drift model
# charges, so it rarely carries beyond one tick
# ---------------------------------------------------------------------------


def _impact_bot(half_life: float = 2_000.0) -> RouteBot:
    config = Config()
    config.execution.model_book_memory = False
    config.execution.model_drift = False
    config.execution.model_own_impact = True
    config.own_impact.half_life_seconds = half_life
    pool = make_pool(price_native=2.0, price_usd=2.0, reserve_base=100_000.0)
    return RouteBot(make_route(pool=pool), config)


def _pool(price: float, reserve_base: float = 100_000.0) -> Pool:
    return make_pool(price_native=price, price_usd=price, reserve_base=reserve_base).to_pool()


class TestOwnImpactAndReversalFlow:
    def test_the_gap_closing_move_clears_our_impact_in_one_tick(self):
        """We sold base (pool pushed down ~12 bps).  The next chain read shows
        the pool 15 bps lower -- the reversal the drift model charges as
        adverse -- and the swap is forgotten: the next sell is priced on the
        observed pool alone.  audit2/engine_run: 84 of 88 trades' swaps were
        dropped this way, none aged out; own impact cost $0.25 in total."""
        bot = _impact_bot()
        observed = _pool(2.0)
        trip = RoundTrip(label="t"); trip.dex_swap = (Side.SELL_BASE, 125.0)
        bot._remember_cycle(trip, _bids((2.0, 1.0)), None, observed, 1_000.0)
        before, after = bot._impact_anchor
        assert after < before
        assert (after / before - 1.0) * 1e4 == pytest.approx(-25.0, abs=1.0)
        # A reversal larger than our impact: cleared.
        lower = _pool(2.0 * (1 - 0.0030))
        bot._reconcile_own_impact(lower, 1_006.0)
        assert bot._pending_swaps == [] and bot.stats.own_impact_reconciled == 1
        assert bot._pricing_pool(lower, Side.SELL_BASE, 1_006.0) is lower

    def test_partial_substitute_progress_is_discarded_when_we_trade_again(self):
        """Market moved half of our impact; the second trade re-anchors on
        the current pool with the first swap re-applied whole, so the
        threshold to clear is now a full impact below the *new* price."""
        bot = _impact_bot(half_life=0.0)  # no decay, to isolate the anchor
        first = _pool(2.0)
        trip = RoundTrip(label="t"); trip.dex_swap = (Side.SELL_BASE, 125.0)
        bot._remember_cycle(trip, _bids((2.0, 1.0)), None, first, 1_000.0)
        _, after_first = bot._impact_anchor
        halfway = _pool(0.5 * (2.0 + after_first))
        bot._reconcile_own_impact(halfway, 1_006.0)
        assert bot._pending_swaps  # not cleared: only half way
        # Second, identical trade on the half-way pool.
        trip2 = RoundTrip(label="t2"); trip2.dex_swap = (Side.SELL_BASE, 125.0)
        bot._remember_cycle(trip2, _bids((2.0, 1.0)), None, halfway, 1_006.0)
        before2, after2 = bot._impact_anchor
        assert before2 == spot_price(halfway)
        moved_twice, _ = apply_swap(apply_swap(halfway, 125.0, Side.SELL_BASE)[0], 125.0, Side.SELL_BASE)
        assert after2 == pytest.approx(spot_price(moved_twice))
        # i.e. two full swaps below the half-way price, not one and a half.
        one_and_a_half = spot_price(apply_swap(first, 125.0 * 1.5, Side.SELL_BASE)[0])
        assert after2 < one_and_a_half

    def test_own_impact_never_makes_a_price_better(self):
        bot = _impact_bot()
        observed = _pool(2.0)
        trip = RoundTrip(label="t"); trip.dex_swap = (Side.SELL_BASE, 125.0)
        bot._remember_cycle(trip, _bids((2.0, 1.0)), None, observed, 1_000.0)
        # A buy after our sell would be cheaper on the moved pool; refused.
        assert bot._pricing_pool(observed, Side.BUY_BASE, 1_000.0) is observed
        # Mixed pending swaps netting slightly favourable: observed is used.
        trip2 = RoundTrip(label="t2"); trip2.dex_swap = (Side.BUY_BASE, 2.0 * 130.0)
        bot._remember_cycle(trip2, _bids((2.0, 1.0)), None, observed, 1_000.0)
        assert bot._pricing_pool(observed, Side.SELL_BASE, 1_000.0) is observed
        # The reference the trade condition is tested on is the observed
        # pool in evaluate(); the impacted pool only enters at DEX pricing.
