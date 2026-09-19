"""Tests for the execution-drift measurement.

This instrument exists to answer the question standing between the
simulator's 42-of-42 win rate and a defensible live estimate: how far does
a pool move between the moment a cycle prices out positive and the moment
the transaction lands?  Whatever number it produces will be used to decide
how often a "winning" trade is really a loss, so the pairing logic has to
be right in the ways it could quietly flatter us.

Two traps in particular.  Pairing a sample with whatever comes next,
regardless of when, turns a gap in the recording into a drift reading for
a horizon that was never observed -- and a long gap spans more price
movement, so the error inflates drift exactly where the data is thinnest.
Reading the mean rather than the tail hides the case that matters: drift is
mostly small and occasionally enormous, and it is the enormous one that
turns a decided trade into a loss.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.measure_execution_drift import _drift_at, _percentile


class TestPairing:
    def test_a_sample_pairs_with_the_first_one_a_horizon_later(self):
        series = [(0.0, 100.0), (1.0, 101.0), (2.0, 99.0)]
        # 100 -> 101 is 100 bps; 101 -> 99 is 198 bps.
        assert _drift_at(series, 1.0) == pytest.approx([100.0, 198.019], rel=1e-3)

    def test_drift_is_absolute_so_direction_does_not_cancel(self):
        """A pool that fell 50 bps is as dangerous as one that rose 50."""
        up = _drift_at([(0.0, 100.0), (1.0, 101.0)], 1.0)
        down = _drift_at([(0.0, 100.0), (1.0, 99.0)], 1.0)
        assert up[0] > 0 and down[0] > 0

    def test_a_longer_horizon_skips_intermediate_samples(self):
        series = [(0.0, 100.0), (1.0, 500.0), (2.0, 102.0)]
        # The 2s reading must compare 0s against 2s, not touch the 1s spike.
        assert _drift_at(series, 2.0)[0] == pytest.approx(200.0, rel=1e-3)

    def test_a_gap_wider_than_twice_the_horizon_is_dropped(self):
        """The trap: a recording gap is not a 1-second drift of 5,000 bps."""
        assert _drift_at([(0.0, 100.0), (10.0, 150.0)], 1.0) == []

    def test_a_gap_inside_twice_the_horizon_is_kept(self):
        """Stretching a little beats discarding a real observation."""
        assert _drift_at([(0.0, 100.0), (1.8, 101.0)], 1.0) != []

    def test_a_horizon_longer_than_the_series_yields_nothing(self):
        assert _drift_at([(0.0, 100.0), (1.0, 101.0)], 600.0) == []


class TestDegenerateInput:
    def test_an_empty_series_is_safe(self):
        assert _drift_at([], 1.0) == []

    def test_a_zero_price_is_skipped_rather_than_dividing(self):
        assert _drift_at([(0.0, 0.0), (1.0, 100.0)], 1.0) == []
        assert _drift_at([(0.0, 100.0), (1.0, 0.0)], 1.0) == []

    def test_a_flat_pool_drifts_zero_rather_than_failing(self):
        series = [(float(i), 100.0) for i in range(5)]
        assert _drift_at(series, 1.0) == [0.0, 0.0, 0.0, 0.0]


class TestPercentile:
    def test_it_reads_the_tail_not_the_average(self):
        """Mostly quiet with one violent move: the mean would hide it."""
        values = [1.0] * 99 + [900.0]
        assert _percentile(values, 0.50) == pytest.approx(1.0)
        assert _percentile(values, 0.99) == pytest.approx(900.0)

    def test_an_empty_sample_is_zero_rather_than_an_error(self):
        assert _percentile([], 0.9) == 0.0

    def test_it_never_runs_off_the_end(self):
        assert _percentile([5.0], 0.99) == 5.0
