"""The book we price against is the venue's snapshot less what we took.

The engine walked a fresh level-2 snapshot every cycle and removed nothing
from it. If nobody else traded, the resting order it "consumed" six seconds
earlier was there again and was consumed again, as long as the pool had
moved 5 bps in any direction. In the 16.8-hour run 133 of AKE's 273 trades
and 110 of COQ's 300 were same-direction follow-ups one or two cycles after
the previous fill, carrying half of those routes' profit.
"""

from __future__ import annotations

import time

import pytest

from arbsim.config import Config
from arbsim.core.orderbook import Level, OrderBook
from arbsim.sim.bookmemory import BookMemory
from arbsim.sim.bot import RouteBot

from .factories import make_book, make_pool, make_route


def _book(sequence: int = 0, top_bid_size: float = 125.0) -> OrderBook:
    """One rich bid crossing the DEX price, one deep bid far below it."""
    return OrderBook(
        symbol="TKN-USDT",
        bids=(Level(2.059, top_bid_size), Level(1.90, 100_000.0)),
        asks=(Level(2.07, 1_000.0), Level(2.10, 1_000.0)),
        timestamp_ms=1,
        sequence=sequence,
    )


class TestThePureMemory:
    def test_a_fill_is_subtracted_from_the_next_snapshot(self):
        memory = BookMemory(ttl_seconds=120.0)
        book = _book()
        fill = book.sell_base(100.0)
        memory.record("TKN-USDT", "bids", fill, now=0.0, book=book)
        effective = memory.effective(_book(), now=5.0)
        assert effective.bids[0].price == pytest.approx(2.059)
        assert effective.bids[0].size == pytest.approx(25.0)

    def test_a_level_taken_whole_disappears(self):
        memory = BookMemory()
        book = _book()
        memory.record("TKN-USDT", "bids", book.sell_base(125.0), now=0.0, book=book)
        effective = memory.effective(_book(), now=1.0)
        assert effective.best_bid == pytest.approx(1.90)

    def test_a_level_that_left_the_book_is_forgotten(self):
        memory = BookMemory()
        book = _book()
        memory.record("TKN-USDT", "bids", book.sell_base(100.0), now=0.0, book=book)
        without = OrderBook("TKN-USDT", (Level(1.90, 100_000.0),), book.asks, 1, 0)
        memory.effective(without, now=1.0)
        assert memory.gone == 1
        assert memory.remembered("TKN-USDT") == 0
        # ...and a new order at that price later is new liquidity. (One of
        # the size we took from would be that order back; see
        # test_fix_book_report.TestMovedOrder.)
        again = memory.effective(_book(top_bid_size=130.0), now=2.0)
        assert again.bids[0].size == pytest.approx(130.0)

    def test_an_unchanged_level_is_held_past_the_window(self):
        """The 24-hour run found 40 such levels and ate them again."""
        memory = BookMemory(ttl_seconds=10.0)
        book = _book()
        memory.record("TKN-USDT", "bids", book.sell_base(100.0), now=0.0, book=book)
        effective = memory.effective(_book(top_bid_size=125.0), now=11.0)
        assert effective.bids[0].size == pytest.approx(25.0)
        assert memory.held_unchanged == 1
        # ...and is counted once, however long it sits.
        later = memory.effective(_book(top_bid_size=125.0), now=3_600.0)
        assert later.bids[0].size == pytest.approx(25.0)
        assert memory.held_unchanged == 1

    def test_only_the_growth_of_a_level_after_the_window_is_new_liquidity(self):
        """This asserted 500 until the 2026-09-24 audit: the growth after
        the window freed the 100 we had taken as well."""
        memory = BookMemory(ttl_seconds=10.0)
        book = _book()
        memory.record("TKN-USDT", "bids", book.sell_base(100.0), now=0.0, book=book)
        effective = memory.effective(_book(top_bid_size=500.0), now=11.0)
        assert effective.bids[0].size == pytest.approx(400.0)
        assert memory.refilled == 1
        assert memory.remembered("TKN-USDT") == 1

    def test_a_level_that_shrank_is_still_the_order_we_took_from(self):
        memory = BookMemory(ttl_seconds=10.0)
        book = _book()
        memory.record("TKN-USDT", "bids", book.sell_base(100.0), now=0.0, book=book)
        effective = memory.effective(_book(top_bid_size=110.0), now=11.0)
        assert effective.bids[0].size == pytest.approx(10.0)

    def test_inside_the_window_a_grown_level_is_still_reduced(self):
        memory = BookMemory(ttl_seconds=120.0)
        book = _book()
        memory.record("TKN-USDT", "bids", book.sell_base(100.0), now=0.0, book=book)
        effective = memory.effective(_book(top_bid_size=500.0), now=5.0)
        assert effective.bids[0].size == pytest.approx(400.0)

    def test_sequence_zero_never_means_unchanged(self):
        memory = BookMemory()
        book = _book(sequence=0)
        memory.record("TKN-USDT", "bids", book.sell_base(10.0), now=0.0, book=book)
        assert not memory.unchanged_since_fill(_book(sequence=0))

    def test_an_equal_sequence_is_the_same_book(self):
        memory = BookMemory()
        book = _book(sequence=5)
        memory.record("TKN-USDT", "bids", book.sell_base(10.0), now=0.0, book=book)
        assert memory.unchanged_since_fill(_book(sequence=5))
        assert not memory.unchanged_since_fill(_book(sequence=6))

    def test_the_refusal_is_the_filling_routes_alone(self):
        """Another route on the market prices the same snapshot reduced."""
        memory = BookMemory()
        book = _book(sequence=5)
        memory.record("TKN-USDT", "bids", book.sell_base(10.0), now=0.0, book=book, owner="A")
        assert memory.unchanged_since_fill(_book(sequence=5), "A")
        assert not memory.unchanged_since_fill(_book(sequence=5), "B")
        reduced = memory.effective(_book(sequence=5), now=0.0)
        assert reduced.bids[0].size == pytest.approx(115.0)

    def test_other_symbols_are_untouched(self):
        memory = BookMemory()
        book = _book()
        memory.record("TKN-USDT", "bids", book.sell_base(10.0), now=0.0, book=book)
        other = make_book(mid=3_000.0, symbol="ETH-USDT")
        assert memory.effective(other, now=1.0) is other

    def test_an_empty_fill_records_nothing(self):
        memory = BookMemory()
        book = _book()
        memory.record("TKN-USDT", "bids", book.sell_base(0.0), now=0.0, book=book)
        assert memory.remembered("TKN-USDT") == 0


def _bot(model_book_memory: bool = True) -> RouteBot:
    config = Config()
    # Enough inventory that the second cycle is refused by the book, not
    # by an empty bucket; the inventory fix is tested elsewhere.
    config.capital.total_usd = 10_000.0
    config.capital.max_participation_rate = 0.0
    config.execution.model_book_memory = model_book_memory
    config.execution.model_own_impact = False
    config.execution.model_drift = False
    pool = make_pool(price_native=2.0, price_usd=2.0, reserve_base=50_000_000.0)
    return RouteBot(make_route(pool=pool), config)


class TestTheAuditReplay:
    """The 16.8-hour run's shape: the same bid eaten on consecutive cycles."""

    def _twice(self, bot: RouteBot, first, second):
        now = time.time()
        pool_a = make_pool(price_native=2.0, price_usd=2.0, reserve_base=50_000_000.0).to_pool()
        # Past the 5 bps repeat guard, but the gap still open.
        pool_b = make_pool(price_native=2.01, price_usd=2.01, reserve_base=50_000_000.0).to_pool()
        one = bot.evaluate(pool_a, first, None, 1.0, now)
        two = bot.evaluate(pool_b, second, None, 1.0, now + 6.0)
        return one, two

    def test_without_memory_the_same_bid_is_eaten_twice(self):
        bot = _bot(model_book_memory=False)
        one, two = self._twice(bot, _book(), _book())
        assert len(one) == 1 and len(two) == 1
        assert two[0].notional_usd == pytest.approx(one[0].notional_usd)

    def test_with_memory_it_is_eaten_once(self):
        bot = _bot()
        one, two = self._twice(bot, _book(), _book())
        assert len(one) == 1
        assert two == []
        assert bot.stats.taker_executions == 1
        # The venue's snapshot still crossed; only what we took did.
        assert bot.stats.declined_book_consumed == 1
        assert bot.stats.book_trim_usd == pytest.approx(2.059 * 125.0, rel=0.02)

    def test_new_liquidity_at_a_new_price_trades(self):
        # A different size: an order of exactly the size we took, at a new
        # price, is the same order moved (tests/test_fix_book_report.py).
        bot = _bot()
        replaced = OrderBook(
            "TKN-USDT",
            bids=(Level(2.06, 130.0), Level(1.90, 100_000.0)),
            asks=_book().asks,
            timestamp_ms=2,
            sequence=0,
        )
        one, two = self._twice(bot, _book(), replaced)
        assert len(one) == 1 and len(two) == 1

    def test_an_unchanged_bid_is_never_eaten_again(self):
        bot = _bot()
        bot.config.execution.book_memory_seconds = 3.0
        bot.book_memory.ttl_seconds = 3.0
        one, two = self._twice(bot, _book(), _book())
        assert len(one) == 1 and two == []

    def test_a_refilled_bid_trades_again_after_the_window(self):
        bot = _bot()
        bot.config.execution.book_memory_seconds = 3.0
        bot.book_memory.ttl_seconds = 3.0
        one, two = self._twice(bot, _book(), _book(top_bid_size=400.0))
        assert len(one) == 1 and len(two) == 1

    def test_an_unchanged_sequence_is_refused(self):
        bot = _bot()
        one, two = self._twice(bot, _book(sequence=5), _book(sequence=5))
        assert len(one) == 1 and two == []
        assert bot.stats.declined_book_unchanged == 1

    def test_a_moved_sequence_is_evaluated(self):
        bot = _bot()
        one, two = self._twice(bot, _book(sequence=5), _book(sequence=6))
        assert len(one) == 1
        assert bot.stats.declined_book_unchanged == 0

    def test_the_record_matches_the_fill(self):
        bot = _bot()
        now = time.time()
        pool = make_pool(price_native=2.0, price_usd=2.0, reserve_base=50_000_000.0).to_pool()
        bot.evaluate(pool, _book(), None, 1.0, now)
        # The fill took the whole crossing level and spilled into the next.
        assert bot.book_memory.remembered("TKN-USDT") == 2
        effective = bot.book_memory.effective(_book(), now + 1.0)
        assert effective.bids[0].price == pytest.approx(1.90)
        assert effective.bids[0].size < 100_000.0

    def test_the_report_carries_the_counters(self):
        from arbsim.report.aggregate import _summarise_route

        bot = _bot()
        self._twice(bot, _book(sequence=5), _book(sequence=5))
        summary = _summarise_route(bot, bot.config)
        row = summary.as_dict()
        assert row["declined_book_unchanged"] == 1
        assert row["taker_executions"] == 1
        assert "book_levels_gone" in row
