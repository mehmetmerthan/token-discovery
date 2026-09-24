"""Tests for the machinery that makes a multi-day run survivable.

Two failure modes are specific to long runs and invisible in short ones:
memory that grows with observation count, and an answer that exists only in
memory until the final second.  :class:`ReservoirSample` and
:class:`Checkpointer` address those, so the tests here are about bounded
memory, sampling that is not biased toward the end of the run, and files
that are readable while the run is still going.
"""

from __future__ import annotations

import json
import random
import statistics
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arbsim.core.stats import ReservoirSample
from arbsim.sim.checkpoint import Checkpointer, RunDirectoryInUse
from arbsim.sim.engine import TickReport


class TestReservoirExactAggregates:
    """Count, sum, min and max cost nothing, so they are never estimates."""

    def test_count_is_observations_seen_not_retained(self):
        sample = ReservoirSample(capacity=10)
        sample.extend(range(1000))
        assert sample.count == 1000
        assert len(sample) == 1000
        assert len(sample.values) == 10

    def test_mean_min_max_are_exact_beyond_capacity(self):
        sample = ReservoirSample(capacity=5)
        sample.extend(float(value) for value in range(1, 101))
        assert sample.minimum == 1.0
        assert sample.maximum == 100.0
        assert sample.mean == pytest.approx(50.5)
        assert sample.total == pytest.approx(5050.0)

    def test_empty_sample_is_falsey_and_safe(self):
        sample = ReservoirSample(capacity=4)
        assert not sample
        assert sample.mean == 0.0
        assert sample.percentile(0.5) == 0.0
        assert sample.share_at_least(0.0) == 0.0

    def test_is_truncated_flags_when_the_figure_became_a_sample(self):
        sample = ReservoirSample(capacity=3)
        sample.extend([1.0, 2.0, 3.0])
        assert not sample.is_truncated
        sample.add(4.0)
        assert sample.is_truncated

    def test_capacity_must_be_positive(self):
        with pytest.raises(ValueError):
            ReservoirSample(capacity=0)


class TestReservoirMemoryIsFlat:
    """The whole point: observation count must not drive memory."""

    def test_retained_size_stops_growing_at_capacity(self):
        sample = ReservoirSample(capacity=50)
        sizes = []
        for index in range(5_000):
            sample.add(float(index))
            if index % 1_000 == 0:
                sizes.append(len(sample.values))
        assert sizes[1:] == [50] * (len(sizes) - 1)
        assert len(sample.values) == 50


class TestReservoirIsUnbiased:
    """Keeping the last N would be simpler and would rewrite history."""

    def test_early_observations_survive_a_long_stream(self):
        """A reservoir must not degenerate into a trailing window.

        The distinction matters for exactly our case: an edge that appeared
        for an hour on day one must still be visible in a percentile taken
        at the end of day three.
        """
        sample = ReservoirSample(capacity=100)
        sample._random = random.Random(20260912)
        sample.extend(float(value) for value in range(10_000))
        # A trailing window of 100 would hold only values >= 9_900.
        assert min(sample.values) < 9_900
        assert sum(1 for value in sample.values if value < 1_000) > 0

    def test_sample_mean_tracks_the_stream_mean(self):
        sample = ReservoirSample(capacity=500)
        sample._random = random.Random(7)
        source = random.Random(11)
        stream = [source.gauss(30.0, 10.0) for _ in range(20_000)]
        sample.extend(stream)
        # 500 draws from a sd-10 population: standard error is ~0.45, so a
        # 2 bps tolerance is loose enough not to flake and tight enough to
        # catch a reservoir that has drifted toward one end of the stream.
        assert sample.percentile(0.5) == pytest.approx(
            statistics.median(stream), abs=2.0
        )

    def test_two_halves_are_represented_in_proportion(self):
        sample = ReservoirSample(capacity=1_000)
        sample._random = random.Random(3)
        sample.extend([0.0] * 10_000)
        sample.extend([1.0] * 10_000)
        share_late = sum(sample.values) / len(sample.values)
        assert share_late == pytest.approx(0.5, abs=0.06)


class TestReservoirPercentiles:
    def test_percentiles_interpolate_over_the_retained_values(self):
        sample = ReservoirSample(capacity=1_000)
        sample.extend([float(value) for value in range(101)])
        assert sample.percentile(0.0) == pytest.approx(0.0)
        assert sample.percentile(0.5) == pytest.approx(50.0)
        assert sample.percentile(0.9) == pytest.approx(90.0)
        assert sample.percentile(1.0) == pytest.approx(100.0)

    def test_single_value_percentile_is_that_value(self):
        sample = ReservoirSample(capacity=10)
        sample.add(42.0)
        assert sample.percentile(0.5) == 42.0
        assert sample.percentile(0.99) == 42.0

    def test_share_at_least_counts_the_retained_sample(self):
        sample = ReservoirSample(capacity=1_000)
        sample.extend([0.001] * 300 + [0.01] * 700)
        assert sample.share_at_least(0.005) == pytest.approx(0.7)
        assert sample.share_at_least(0.0) == pytest.approx(1.0)
        assert sample.share_at_least(1.0) == 0.0


def _report(index: int, trades: int = 0, profit: float = 0.0) -> TickReport:
    return TickReport(
        index=index,
        timestamp=1_757_000_000.0 + index,
        duration_seconds=3.25,
        routes_screened=225,
        routes_evaluated=24,
        pools_refreshed=24,
        books_fetched=24,
        chain_confirmed=6,
        trades=trades,
        trade_profit_usd=profit,
    )


class _Record:
    """Minimal stand-in for a trade record, which only needs as_dict()."""

    def __init__(self, token: str, profit: float):
        self.token = token
        self.profit = profit

    def as_dict(self) -> dict:
        return {"token": self.token, "profit_usd": self.profit}


class TestCheckpointerWrites:
    def test_ticks_are_appended_one_json_object_per_line(self, tmp_path):
        with Checkpointer(tmp_path) as checkpointer:
            for index in range(3):
                checkpointer.record_tick(_report(index))
        lines = checkpointer.ticks_path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 3
        payloads = [json.loads(line) for line in lines]
        assert [payload["index"] for payload in payloads] == [0, 1, 2]
        assert payloads[0]["routes_screened"] == 225
        assert checkpointer.ticks_written == 3

    def test_extra_fields_ride_along_with_the_tick(self, tmp_path):
        with Checkpointer(tmp_path) as checkpointer:
            checkpointer.record_tick(_report(0), {"confirmed_total": 12})
        payload = json.loads(checkpointer.ticks_path.read_text(encoding="utf-8"))
        assert payload["confirmed_total"] == 12

    def test_trades_are_appended_as_they_book(self, tmp_path):
        with Checkpointer(tmp_path) as checkpointer:
            checkpointer.record_trades([_Record("AERO", 0.42)])
            checkpointer.record_trades([_Record("CAKE", -0.10)])
        payloads = [
            json.loads(line)
            for line in checkpointer.trades_path.read_text(
                encoding="utf-8"
            ).splitlines()
        ]
        assert [payload["token"] for payload in payloads] == ["AERO", "CAKE"]
        assert checkpointer.trades_written == 2

    def test_a_partial_run_is_readable_before_it_finishes(self, tmp_path):
        """The reason this class exists: no waiting for the final report."""
        checkpointer = Checkpointer(tmp_path)
        checkpointer.open()
        try:
            checkpointer.record_tick(_report(0, trades=1, profit=0.31))
            checkpointer.record_trades([_Record("AERO", 0.31)])
            # Still open, nothing closed, no report written yet.
            ticks = checkpointer.ticks_path.read_text(encoding="utf-8")
            trades = checkpointer.trades_path.read_text(encoding="utf-8")
        finally:
            checkpointer.close()
        assert json.loads(ticks)["trade_profit_usd"] == pytest.approx(0.31)
        assert "profit_usd" not in json.loads(ticks)
        assert json.loads(trades)["token"] == "AERO"

    def test_a_second_run_appends_rather_than_truncating(self, tmp_path):
        with Checkpointer(tmp_path) as checkpointer:
            checkpointer.record_tick(_report(0))
        with Checkpointer(tmp_path) as checkpointer:
            checkpointer.record_tick(_report(1))
        lines = (tmp_path / "ticks.jsonl").read_text(encoding="utf-8").splitlines()
        assert len(lines) == 2

    def test_directory_is_created_on_open(self, tmp_path):
        target = tmp_path / "nested" / "run"
        with Checkpointer(target) as checkpointer:
            checkpointer.record_tick(_report(0))
        assert checkpointer.ticks_path.exists()

    def test_recording_without_open_is_a_no_op(self, tmp_path):
        checkpointer = Checkpointer(tmp_path)
        checkpointer.record_tick(_report(0))
        checkpointer.record_trades([_Record("AERO", 1.0)])
        assert not checkpointer.ticks_path.exists()
        assert checkpointer.ticks_written == 0

    def test_an_unserialisable_record_is_logged_not_raised(self, tmp_path):
        class Hostile:
            def as_dict(self):
                raise ValueError("no")

        with Checkpointer(tmp_path) as checkpointer:
            checkpointer.record_trades([Hostile()])
            checkpointer.record_trades([_Record("AERO", 1.0)])
        assert checkpointer.trades_written == 1


class TestSnapshotTiming:
    def test_not_due_immediately_after_construction(self, tmp_path):
        checkpointer = Checkpointer(tmp_path, snapshot_interval_seconds=300.0)
        assert not checkpointer.due_for_snapshot()

    def test_due_once_the_interval_has_passed(self, tmp_path):
        checkpointer = Checkpointer(tmp_path, snapshot_interval_seconds=300.0)
        assert checkpointer.due_for_snapshot(time.time() + 301.0)

    def test_marking_a_snapshot_resets_the_clock(self, tmp_path):
        checkpointer = Checkpointer(tmp_path, snapshot_interval_seconds=300.0)
        later = time.time() + 301.0
        checkpointer.mark_snapshot(later)
        assert not checkpointer.due_for_snapshot(later + 1.0)
        assert checkpointer.due_for_snapshot(later + 301.0)
        assert checkpointer.snapshots_written == 1

    def test_a_zero_interval_disables_snapshots(self, tmp_path):
        checkpointer = Checkpointer(tmp_path, snapshot_interval_seconds=0.0)
        assert not checkpointer.due_for_snapshot(time.time() + 86_400.0)


class TestOutputDirectoryIsExclusive:
    """Two runs sharing a directory corrupt each other in silence.

    One such pair interleaved as index 0..5, then 0,6,1,7,2,8 -- two runs
    appending to the same ticks.jsonl -- and the final report described 16
    cycles over 164 minutes, which was one run's view of the other's
    writes. Nothing raised, nothing was logged, and the numbers were simply
    wrong. Before a run measured in days, that has to fail at start-up.
    """

    def test_a_second_run_is_refused(self, tmp_path):
        first = Checkpointer(tmp_path)
        first.open()
        try:
            with pytest.raises(RunDirectoryInUse):
                Checkpointer(tmp_path).open()
        finally:
            first.close()

    def test_the_directory_is_reusable_once_released(self, tmp_path):
        with Checkpointer(tmp_path) as first:
            first.record_tick(_report(0))
        with Checkpointer(tmp_path) as second:
            second.record_tick(_report(1))
        assert second.ticks_written == 1

    def test_the_claim_is_released_even_when_the_run_raises(self, tmp_path):
        with pytest.raises(ValueError):
            with Checkpointer(tmp_path):
                raise ValueError("the run failed")
        Checkpointer(tmp_path).open()  # must not raise

    def test_a_stale_lock_names_itself_in_the_error(self, tmp_path):
        """The message has to say what to delete; a run can be killed."""
        first = Checkpointer(tmp_path)
        first.open()
        try:
            with pytest.raises(RunDirectoryInUse, match=r"run\.lock"):
                Checkpointer(tmp_path).open()
        finally:
            first.close()

    def test_separate_directories_do_not_contend(self, tmp_path):
        with Checkpointer(tmp_path / "a") as a, Checkpointer(tmp_path / "b") as b:
            a.record_tick(_report(0))
            b.record_tick(_report(0))
        assert a.ticks_written == 1 and b.ticks_written == 1
