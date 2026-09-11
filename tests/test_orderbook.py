"""Tests for limit order book mechanics and CEX slippage (Eq. 4-5)."""

from __future__ import annotations

import pytest

from arbsim.core.orderbook import Level, OrderBook


def make_book(
    bids: list[tuple[float, float]] | None = None,
    asks: list[tuple[float, float]] | None = None,
) -> OrderBook:
    return OrderBook(
        symbol="TEST-USDT",
        bids=tuple(Level(price, size) for price, size in (bids or [])),
        asks=tuple(Level(price, size) for price, size in (asks or [])),
        timestamp_ms=1,
    )


@pytest.fixture
def book() -> OrderBook:
    """A book with 10 units at each of three levels per side."""
    return make_book(
        bids=[(99.0, 10.0), (98.0, 10.0), (97.0, 10.0)],
        asks=[(101.0, 10.0), (102.0, 10.0), (103.0, 10.0)],
    )


class TestParsing:
    def test_from_raw_parses_kucoin_string_arrays(self):
        parsed = OrderBook.from_raw(
            "BTC-USDT",
            bids=[["100.5", "1.5"], ["100.0", "2.0"]],
            asks=[["101.0", "1.0"]],
            timestamp_ms=123,
        )
        assert parsed.best_bid == 100.5
        assert parsed.best_ask == 101.0
        assert parsed.timestamp_ms == 123

    def test_from_raw_drops_zero_size_levels(self):
        parsed = OrderBook.from_raw(
            "X-USDT", bids=[["100", "0"], ["99", "1"]], asks=[["101", "1"]]
        )
        assert len(parsed.bids) == 1
        assert parsed.best_bid == 99.0

    def test_from_raw_resorts_out_of_order_levels(self):
        """A malformed snapshot must not corrupt a walk."""
        parsed = OrderBook.from_raw(
            "X-USDT",
            bids=[["98", "1"], ["100", "1"], ["99", "1"]],
            asks=[["103", "1"], ["101", "1"], ["102", "1"]],
        )
        assert [level.price for level in parsed.bids] == [100.0, 99.0, 98.0]
        assert [level.price for level in parsed.asks] == [101.0, 102.0, 103.0]


class TestValidity:
    def test_valid_book(self, book):
        assert book.is_valid

    def test_empty_side_is_invalid(self):
        assert not make_book(bids=[(99.0, 1.0)]).is_valid
        assert not make_book(asks=[(101.0, 1.0)]).is_valid

    def test_crossed_book_is_invalid(self):
        crossed = make_book(bids=[(102.0, 1.0)], asks=[(101.0, 1.0)])
        assert not crossed.is_valid

    def test_invalid_book_reports_infinite_spread(self):
        assert make_book().spread_bps == float("inf")
        assert make_book().mid_price == 0.0


class TestTopOfBook:
    def test_mid_and_spread(self, book):
        assert book.mid_price == pytest.approx(100.0)
        assert book.spread_bps == pytest.approx(200.0)


class TestBuyWalk:
    def test_single_level_fill_has_no_slippage(self, book):
        fill = book.buy_with_quote(505.0)
        assert fill.base_amount == pytest.approx(5.0)
        assert fill.average_price == pytest.approx(101.0)
        assert fill.slippage == pytest.approx(0.0)
        assert not fill.exhausted
        assert fill.levels_consumed == 1

    def test_multi_level_fill_computes_eq4_average(self, book):
        """Spend through two levels: 10 at 101 then 5 at 102."""
        fill = book.buy_with_quote(1010.0 + 510.0)
        assert fill.base_amount == pytest.approx(15.0)
        expected_average = (10 * 101.0 + 5 * 102.0) / 15.0
        assert fill.average_price == pytest.approx(expected_average)

    def test_slippage_is_eq5_against_best_ask(self, book):
        fill = book.buy_with_quote(1010.0 + 510.0)
        assert fill.slippage == pytest.approx(fill.average_price / 101.0 - 1.0)
        assert fill.slippage > 0

    def test_exhaustion_is_reported(self, book):
        total = 10 * 101.0 + 10 * 102.0 + 10 * 103.0
        fill = book.buy_with_quote(total * 2)
        assert fill.exhausted
        assert fill.base_amount == pytest.approx(30.0)

    def test_exact_book_consumption_is_not_exhausted(self, book):
        total = 10 * 101.0 + 10 * 102.0 + 10 * 103.0
        assert not book.buy_with_quote(total).exhausted

    @pytest.mark.parametrize("budget", [0.0, -5.0])
    def test_non_positive_budget_returns_empty(self, book, budget):
        assert book.buy_with_quote(budget).is_empty

    def test_empty_book_returns_empty_fill(self):
        assert make_book(bids=[(99.0, 1.0)]).buy_with_quote(100.0).is_empty


class TestSellWalk:
    def test_single_level_fill(self, book):
        fill = book.sell_base(5.0)
        assert fill.quote_amount == pytest.approx(5 * 99.0)
        assert fill.average_price == pytest.approx(99.0)
        assert fill.slippage == pytest.approx(0.0)

    def test_multi_level_average(self, book):
        fill = book.sell_base(15.0)
        expected_average = (10 * 99.0 + 5 * 98.0) / 15.0
        assert fill.average_price == pytest.approx(expected_average)
        assert fill.quote_amount == pytest.approx(10 * 99.0 + 5 * 98.0)

    def test_slippage_is_a_positive_cost_for_sellers(self, book):
        """A seller realises less than best bid, reported as a positive cost."""
        fill = book.sell_base(25.0)
        assert fill.slippage > 0
        assert fill.slippage == pytest.approx(1.0 - fill.average_price / 99.0)

    def test_exhaustion(self, book):
        fill = book.sell_base(100.0)
        assert fill.exhausted
        assert fill.base_amount == pytest.approx(30.0)

    def test_zero_size_returns_empty(self, book):
        assert book.sell_base(0.0).is_empty


class TestRoundTripCost:
    def test_crossing_both_sides_always_loses(self, book):
        """Buying then selling immediately must lose the spread."""
        bought = book.buy_with_quote(500.0)
        sold = book.sell_base(bought.base_amount)
        assert sold.quote_amount < 500.0


class TestDepth:
    def test_depth_within_band_counts_only_close_levels(self, book):
        # Mid is 100; a 150 bps band reaches 101.5, so only the 101 level.
        assert book.depth_quote_within(150.0, "ask") == pytest.approx(1010.0)
        assert book.depth_quote_within(150.0, "bid") == pytest.approx(990.0)

    def test_wider_band_includes_more_levels(self, book):
        narrow = book.depth_quote_within(150.0, "ask")
        wide = book.depth_quote_within(400.0, "ask")
        assert wide > narrow

    def test_depth_on_invalid_book_is_zero(self):
        assert make_book().depth_quote_within(100.0, "ask") == 0.0


class TestCrossingNotional:
    def test_bid_is_filled_only_by_asks_at_or_below_it(self, book):
        """A resting bid below the book cannot be filled."""
        assert book.quote_notional_available_at_or_better(100.0, "bid") == 0.0

    def test_bid_captures_crossing_ask_depth(self, book):
        available = book.quote_notional_available_at_or_better(102.0, "bid")
        assert available == pytest.approx(10 * 101.0 + 10 * 102.0)

    def test_ask_is_filled_only_by_bids_at_or_above_it(self, book):
        assert book.quote_notional_available_at_or_better(100.0, "ask") == 0.0

    def test_ask_captures_crossing_bid_depth(self, book):
        available = book.quote_notional_available_at_or_better(98.0, "ask")
        assert available == pytest.approx(10 * 99.0 + 10 * 98.0)

    def test_marketable_quote_sees_only_the_crossing_side(self, book):
        """Depth is bounded by what actually rests at crossing prices."""
        deep = book.quote_notional_available_at_or_better(1e9, "bid")
        assert deep == pytest.approx(10 * 101.0 + 10 * 102.0 + 10 * 103.0)
