"""Tests for the gap-persistence measurement.

This instrument exists to answer one question -- does a 40 bps gap survive
the two to three seconds it takes to act on it -- and the answer decides
whether real money goes near this. So the episode logic has to be right in
the ways it could quietly flatter us.

Two specific traps, both already sprung once in this project. Counting
samples instead of episodes let a sample-weighted 92% survival hide an
episode-level 43%, because a few long episodes carried the average. And
treating a gap that was still open when the recording stopped as a *death*
understates persistence precisely where persistence matters most.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.analyse_gap_persistence import (
    MAX_SAMPLE_GAP_SECONDS,
    find_episodes,
    load,
    survival,
)
from scripts.measure_gap_persistence import _edge_bps


def _samples(pattern: str, breakeven: float = 40.0, start: float = 1_000.0, step: float = 1.0):
    """Build a series from a string: '#' above break-even, '.' below."""
    rows = []
    for index, mark in enumerate(pattern):
        rows.append(
            {
                "t": start + index * step,
                "route": "R",
                "token": "TKN",
                "edge_bps": breakeven + 10.0 if mark == "#" else breakeven - 10.0,
                "breakeven_bps": breakeven,
            }
        )
    return rows


class TestEdgeCalculation:
    """Must match the engine's screening definition exactly.

    A persistence measured against a different notion of "gap" would not
    describe the thing the simulator trades.
    """

    def test_a_higher_cex_bid_is_a_sell_side_gap(self):
        assert _edge_bps(reference=1.0, bid=1.01, ask=1.011) == pytest.approx(100.0)

    def test_a_lower_cex_ask_is_a_buy_side_gap(self):
        assert _edge_bps(reference=1.0, bid=0.989, ask=0.99) == pytest.approx(100.0)

    def test_the_better_direction_wins(self):
        assert _edge_bps(1.0, 1.02, 1.03) == pytest.approx(200.0)

    def test_a_straddling_book_gives_no_gap(self):
        assert _edge_bps(1.0, 0.999, 1.001) < 0

    def test_degenerate_inputs_are_zero_not_an_exception(self):
        assert _edge_bps(0.0, 1.0, 1.0) == 0.0
        assert _edge_bps(1.0, 0.0, 1.0) == 0.0
        assert _edge_bps(1.0, 1.0, 0.0) == 0.0


class TestEpisodeDetection:
    def test_a_single_run_is_one_episode(self):
        episodes = find_episodes(_samples(".###."))
        assert len(episodes) == 1
        assert episodes[0]["duration"] == pytest.approx(3.0)
        assert not episodes[0]["censored"]

    def test_separate_runs_are_separate_episodes(self):
        episodes = find_episodes(_samples(".##..###."))
        assert len(episodes) == 2
        assert [round(e["duration"]) for e in episodes] == [2, 3]

    def test_a_series_with_no_gap_has_no_episodes(self):
        assert find_episodes(_samples("......")) == []

    def test_an_episode_still_open_at_the_end_is_censored(self):
        """It did not die; we stopped watching. Those are different."""
        episodes = find_episodes(_samples(".####"))
        assert len(episodes) == 1
        assert episodes[0]["censored"]

    def test_a_sampling_dropout_censors_rather_than_bridges(self):
        """We cannot claim a gap persisted through a window we did not watch."""
        rows = _samples("##")
        rows += _samples("##", start=rows[-1]["t"] + MAX_SAMPLE_GAP_SECONDS + 5)
        episodes = find_episodes(rows)
        assert len(episodes) == 2
        assert episodes[0]["censored"]

    def test_the_threshold_is_breakeven_not_zero(self):
        rows = _samples("###", breakeven=40.0)
        for row in rows:
            row["edge_bps"] = 20.0  # positive, but under cost
        assert find_episodes(rows) == []

    def test_a_margin_raises_the_bar(self):
        rows = _samples("###", breakeven=40.0)  # edge is breakeven + 10
        assert len(find_episodes(rows, margin_bps=5.0)) == 1
        assert find_episodes(rows, margin_bps=50.0) == []

    def test_peak_and_mean_describe_the_episode(self):
        rows = _samples("###")
        rows[1]["edge_bps"] = 500.0
        episode = find_episodes(rows)[0]
        assert episode["peak_bps"] == pytest.approx(500.0)
        assert episode["mean_bps"] > 50.0
        assert episode["samples"] == 3


class TestSurvivalCounting:
    def test_an_episode_reaching_the_horizon_survives(self):
        episodes = [{"duration": 5.0, "censored": False, "samples": 5}]
        assert survival(episodes, 3.0) == (1, 1)

    def test_a_short_completed_episode_counts_as_a_death(self):
        episodes = [{"duration": 1.0, "censored": False, "samples": 1}]
        assert survival(episodes, 3.0) == (0, 1)

    def test_a_short_censored_episode_counts_as_neither(self):
        """The trap: guessing either way turns a measurement into a wish."""
        episodes = [{"duration": 1.0, "censored": True, "samples": 1}]
        assert survival(episodes, 3.0) == (0, 0)

    def test_a_long_censored_episode_still_counts_as_surviving(self):
        """It demonstrably lasted past the horizon, whatever came after."""
        episodes = [{"duration": 30.0, "censored": True, "samples": 30}]
        assert survival(episodes, 3.0) == (1, 1)

    def test_episode_and_sample_weighting_can_disagree_sharply(self):
        """The error that nearly shipped: 92% by sample, 43% by episode.

        One long episode plus many short ones. Counting observations makes
        persistence look near-universal; counting chances does not.
        """
        episodes = [{"duration": 100.0, "censored": False, "samples": 100}]
        episodes += [
            {"duration": 1.0, "censored": False, "samples": 1} for _ in range(9)
        ]
        survived, known = survival(episodes, 3.0)
        by_episode = survived / known
        total = sum(e["samples"] for e in episodes)
        by_sample = sum(e["samples"] for e in episodes if e["duration"] >= 3.0) / total
        assert by_episode == pytest.approx(0.10)
        assert by_sample > 0.90


class TestLoading:
    def test_samples_are_grouped_by_route_and_ordered(self, tmp_path):
        path = tmp_path / "s.jsonl"
        path.write_text(
            "\n".join(
                json.dumps({"t": t, "route": r, "edge_bps": 1.0, "breakeven_bps": 0.5})
                for t, r in [(3.0, "A"), (1.0, "A"), (2.0, "B")]
            ),
            encoding="utf-8",
        )
        series = load(path)
        assert set(series) == {"A", "B"}
        assert [row["t"] for row in series["A"]] == [1.0, 3.0]

    def test_malformed_and_blank_lines_are_skipped(self, tmp_path):
        path = tmp_path / "s.jsonl"
        path.write_text(
            '{"t": 1.0, "route": "A", "edge_bps": 1.0, "breakeven_bps": 0.5}\n'
            "\n"
            "not json\n"
            '{"missing": "fields"}\n',
            encoding="utf-8",
        )
        series = load(path)
        assert len(series["A"]) == 1
