"""A fee learned from the chain must survive the next feed refresh.

Each cycle overwrites ``route.pool`` twice: the feed refresh replaces it
with a record carrying the venue's table guess, then tier-2 confirmation
replaces it again with the chain's declared tier. Whichever happened last
was what the report showed, so TUT -- confirmed 91 cycles out of 166 --
still reported 25 bps against a real tier of 100, while USDC, whose last
event happened to be a confirmation, correctly showed 5.

Trades were never mispriced: they execute on the confirmed snapshot inside
the same cycle. What was wrong was the break-even the report displayed and
the one the demonstrated-edge gate would compute. Both are read by a person
deciding what to fund, which is reason enough.

The fix is the same principle as orientation: a refresh must not discard
something the chain told us and the feed cannot know.
"""

from __future__ import annotations

import pytest

from arbsim.sim.engine import _preserve_orientation

from .factories import make_pool


def _pool(fee: float, **kwargs):
    defaults = dict(
        base_address="0xbase",
        quote_address="0xquote",
        price_native=2.0,
        price_usd=2.0,
        liquidity_usd=1_000_000.0,
        fee=fee,
    )
    defaults.update(kwargs)
    return make_pool(**defaults)


class TestDeclaredFeeSurvivesRefresh:
    def test_a_declared_fee_is_carried_onto_the_refreshed_record(self):
        """The regression: TUT's 100 bps reverting to the table's 25."""
        confirmed = _pool(fee=0.0025).repriced(price_native=2.0, fee_bps=100.0)
        assert confirmed.fee_source == "declared"

        refreshed = _pool(fee=0.0025)  # the feed only knows the venue default
        merged = _preserve_orientation(confirmed, refreshed)
        assert merged.fee == pytest.approx(0.01)
        assert merged.fee_source == "declared"

    def test_a_cheaper_declared_tier_survives_too(self):
        """PLAY sits at 1 bp and the table says 25; both directions matter."""
        confirmed = _pool(fee=0.0025).repriced(price_native=2.0, fee_bps=1.0)
        merged = _preserve_orientation(confirmed, _pool(fee=0.0025))
        assert merged.fee == pytest.approx(0.0001)

    def test_a_table_fee_is_not_pinned_by_the_merge(self):
        """Only a fee the chain gave us is worth defending."""
        current = _pool(fee=0.0030)
        assert current.fee_source == "table"
        merged = _preserve_orientation(current, _pool(fee=0.0025))
        assert merged.fee == pytest.approx(0.0025)
        assert merged.fee_source == "table"

    def test_the_refreshed_price_still_wins(self):
        """Carrying the fee must not also freeze stale prices."""
        confirmed = _pool(fee=0.0025).repriced(price_native=2.0, fee_bps=100.0)
        refreshed = _pool(fee=0.0025, price_native=3.0, price_usd=3.0)
        merged = _preserve_orientation(confirmed, refreshed)
        assert merged.price_native == pytest.approx(3.0)
        assert merged.fee == pytest.approx(0.01)

    def test_an_unmatched_refresh_still_keeps_the_previous_snapshot(self):
        """The original behaviour, unchanged: no silent pair flip."""
        confirmed = _pool(fee=0.0025).repriced(price_native=2.0, fee_bps=100.0)
        unrelated = make_pool(base_address="0xzzz", quote_address="0xyyy")
        assert _preserve_orientation(confirmed, unrelated) is confirmed

    def test_repeated_refreshes_do_not_erode_it(self):
        """A cycle runs this every tick; once is not the interesting case."""
        pool = _pool(fee=0.0025).repriced(price_native=2.0, fee_bps=100.0)
        for _ in range(50):
            pool = _preserve_orientation(pool, _pool(fee=0.0025))
        assert pool.fee == pytest.approx(0.01)


class TestFeeSourceMarker:
    def test_a_fresh_pool_is_marked_as_a_table_guess(self):
        assert make_pool().fee_source == "table"

    def test_repricing_without_a_tier_leaves_the_marker_alone(self):
        """A v2 pool is confirmed on chain but declares no fee."""
        pool = _pool(fee=0.0030).repriced(price_native=2.0)
        assert pool.fee_source == "table"
        assert pool.fee == pytest.approx(0.0030)

    def test_repricing_with_a_tier_sets_the_marker(self):
        pool = _pool(fee=0.0030).repriced(price_native=2.0, fee_bps=5.0)
        assert pool.fee_source == "declared"

    def test_a_declared_pool_reconfirmed_without_a_tier_keeps_it(self):
        """A later confirmation that cannot read fee() must not undo one that could."""
        pool = _pool(fee=0.0030).repriced(price_native=2.0, fee_bps=100.0)
        again = pool.repriced(price_native=2.1)
        assert again.fee == pytest.approx(0.01)
        assert again.fee_source == "declared"
