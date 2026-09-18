"""Turn a sampled edge series into a survival curve.

The question is narrow and decidable: when a gap opens above break-even, how
long does it stay open?  If it typically dies inside a second, execution
latency destroys the strategy and no amount of engineering rescues it.  If
it lives ten seconds, a two-to-three second round trip costs a fraction of
the opportunities and the edge survives contact.

Two counting rules are reported because they answer different questions and
disagree sharply:

*By episode* -- each opening counted once, however long it lasted.  This is
the trader's question: of the chances that arrive, what share can I take?

*By sample* -- each observation counted, so long episodes dominate.  This is
the flatterer's question, and it was nearly believed once already: in the
feed-lag study a sample-weighted 92% survival became 43% once episodes were
counted, because a handful of very long episodes carried the average.

Gaps are censored where the recording ends or where sampling drops out, and
censored episodes are reported separately rather than counted as either
surviving or dying.  Treating a gap that was still open when we stopped
watching as a death would understate persistence exactly where it matters.

    python -m scripts.analyse_gap_persistence out/persistence.jsonl
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

# A sample gap wider than this means the recorder missed observations, so the
# episode is broken rather than continued: we cannot claim a gap persisted
# through a window we did not watch.
MAX_SAMPLE_GAP_SECONDS = 5.0

# Horizons to report survival at, chosen around plausible round trips: BSC
# blocks land in ~0.75s and Base in ~2s, on top of ~200ms of RPC latency and
# whatever the CEX leg costs.
HORIZONS = (1.0, 2.0, 3.0, 5.0, 10.0, 20.0, 30.0, 60.0)


def load(path: Path) -> dict[str, list[dict]]:
    """Group samples by route, in timestamp order."""
    series: dict[str, list[dict]] = defaultdict(list)
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "route" in row and "t" in row:
                series[row["route"]].append(row)
    for route in series:
        series[route].sort(key=lambda row: row["t"])
    return series


def find_episodes(samples: list[dict], margin_bps: float = 0.0) -> list[dict]:
    """Contiguous stretches where the edge cleared break-even plus a margin.

    An episode ends when the edge falls back under the threshold (a death,
    with a known duration) or when the recording breaks -- the end of the
    file, or a sampling gap wide enough that we stopped watching (censored,
    with a duration that is only a lower bound).
    """
    episodes: list[dict] = []
    open_at: float | None = None
    last_t: float | None = None
    peak = 0.0
    edges: list[float] = []

    def close(end: float, censored: bool) -> None:
        nonlocal open_at, peak, edges
        if open_at is None:
            return
        episodes.append(
            {
                "start": open_at,
                "duration": max(0.0, end - open_at),
                "censored": censored,
                "peak_bps": peak,
                "mean_bps": statistics.fmean(edges) if edges else 0.0,
                "samples": len(edges),
            }
        )
        open_at = None
        peak = 0.0
        edges = []

    for row in samples:
        t = row["t"]
        threshold = row["breakeven_bps"] + margin_bps
        live = row["edge_bps"] >= threshold

        if last_t is not None and t - last_t > MAX_SAMPLE_GAP_SECONDS:
            # We stopped watching. Whatever happened in the gap is unknown.
            close(last_t, censored=True)

        if live:
            if open_at is None:
                open_at = t
            peak = max(peak, row["edge_bps"])
            edges.append(row["edge_bps"])
        else:
            close(t, censored=False)
        last_t = t

    close(last_t if last_t is not None else 0.0, censored=True)
    return episodes


def survival(episodes: list[dict], horizon: float) -> tuple[int, int]:
    """Episodes reaching ``horizon``, and those whose fate is known.

    A censored episode shorter than the horizon is excluded from both: it
    neither survived nor was seen to die, and guessing either way is how a
    survival figure becomes a wish.
    """
    survived = 0
    known = 0
    for episode in episodes:
        if episode["duration"] >= horizon:
            survived += 1
            known += 1
        elif not episode["censored"]:
            known += 1
    return survived, known


def report(series: dict[str, list[dict]], margin_bps: float) -> None:
    print("=" * 96)
    print("GAP PERSISTENCE -- how long an opportunity stays open")
    if margin_bps:
        print(f"threshold: break-even + {margin_bps:.0f} bps")
    else:
        print("threshold: break-even")
    print("=" * 96)

    all_episodes: list[dict] = []
    for route in sorted(series):
        samples = series[route]
        episodes = find_episodes(samples, margin_bps)
        all_episodes.extend(episodes)
        span = samples[-1]["t"] - samples[0]["t"] if len(samples) > 1 else 0.0
        token = samples[0].get("token", route[:12])
        complete = [e for e in episodes if not e["censored"]]
        live = sum(1 for row in samples if row["edge_bps"] >= row["breakeven_bps"] + margin_bps)

        print(f"\n{token}  ({route[:62]})")
        print(
            f"  {len(samples):,} samples over {span / 60:.1f} min, "
            f"{live:,} above threshold ({100 * live / max(1, len(samples)):.1f}% of the time)"
        )
        if not episodes:
            print("  no episodes: the gap never cleared cost")
            continue
        print(
            f"  {len(episodes)} episode(s), {len(complete)} with a known end, "
            f"{len(episodes) - len(complete)} censored"
        )
        if complete:
            durations = sorted(e["duration"] for e in complete)
            print(
                f"  duration: median {statistics.median(durations):.1f}s  "
                f"p90 {durations[int(0.9 * (len(durations) - 1))]:.1f}s  "
                f"max {durations[-1]:.1f}s"
            )
        print("  survival:", _survival_line(episodes))

    if not all_episodes:
        print("\nNo episodes anywhere: nothing cleared cost in this window.")
        return

    print("\n" + "=" * 96)
    print("ALL ROUTES")
    print("=" * 96)
    complete = [e for e in all_episodes if not e["censored"]]
    print(
        f"  {len(all_episodes)} episode(s), {len(complete)} with a known end, "
        f"{len(all_episodes) - len(complete)} censored"
    )
    print(f"  by episode: {_survival_line(all_episodes)}")
    print(f"  by sample:  {_sample_weighted_line(all_episodes)}")
    print(
        "\n  The two disagree whenever a few long episodes carry the average."
        "\n  The episode figure is the one that answers 'can I take the chances"
        "\n  that arrive'; a sample-weighted 92% once hid an episode-level 43%."
    )
    print(
        "\n  Both pooled figures are also dominated by whichever route opens the"
        "\n  most gaps, which is not the route that earns the most. Read the"
        "\n  per-route numbers above; the pooled ones only describe the mix of"
        "\n  routes that happened to be watched."
    )
    _verdict(series, margin_bps)


def _survival_line(episodes: list[dict]) -> str:
    parts = []
    for horizon in HORIZONS:
        survived, known = survival(episodes, horizon)
        if known == 0:
            parts.append(f"{horizon:g}s n/a")
        else:
            parts.append(f"{horizon:g}s {100 * survived / known:3.0f}%")
    return "  ".join(parts)


def _sample_weighted_line(episodes: list[dict]) -> str:
    total = sum(e["samples"] for e in episodes) or 1
    parts = []
    for horizon in HORIZONS:
        weight = sum(e["samples"] for e in episodes if e["duration"] >= horizon)
        parts.append(f"{horizon:g}s {100 * weight / total:3.0f}%")
    return "  ".join(parts)


def _verdict(series: dict[str, list[dict]], margin_bps: float) -> None:
    """Judge per route, never on a pooled episode count.

    Pooling was the first version and it was wrong in a way that would have
    killed a working strategy. Across five routes it printed 35% survival
    at three seconds, because one route -- BNKR -- opened 202 of the 238
    episodes while earning a tenth of the profit; the two routes carrying
    three quarters of the profit survived at 91% and 100%. Averaging over
    episodes weights by how often a route *offers* a chance, and what
    matters is how often the chances you actually take are still there.
    """
    rows = []
    for route in sorted(series):
        episodes = find_episodes(series[route], margin_bps)
        survived, known = survival(episodes, 3.0)
        token = series[route][0].get("token", route[:12])
        rows.append(
            (token, None if known == 0 else survived / known, len(episodes))
        )

    judged = [row for row in rows if row[1] is not None]
    print("\n" + "=" * 96)
    print("VERDICT")
    print("=" * 96)
    if not judged:
        print("  No completed episodes on any route; record longer.")
        return

    print("  Survival at 3 seconds, per route:")
    for token, share, count in sorted(judged, key=lambda row: -row[1]):
        print(f"    {token:10} {100 * share:3.0f}%   ({count} episodes)")
    for token, share, count in rows:
        if share is None:
            print(f"    {token:10}  n/a   (no episode ever cleared cost)")

    fast = [row[0] for row in judged if row[1] < 0.5]
    slow = [row[0] for row in judged if row[1] >= 0.5]
    print()
    if slow:
        print(
            f"  {len(slow)} route(s) keep a majority of their gaps open past"
            " three seconds:"
        )
        print(f"  {', '.join(slow)}.")
        print(
            "  There, latency is a cost rather than a disqualifier, and"
            " competition"
        )
        print(
            "  becomes the only remaining unknown -- which nothing but a live"
            " test"
        )
        print("  can measure.")
    if fast:
        print(
            f"\n  {len(fast)} route(s) lose most of their gaps inside three"
            " seconds:"
        )
        print(f"  {', '.join(fast)}.")
        print(
            "  Check how many of their episodes the simulator already"
            " converts: gaps"
        )
        print(
            "  dying in about a second are lost to the polling interval long"
            " before"
        )
        print(
            "  latency applies, so dropping such a route costs less than its"
            " trade"
        )
        print("  count suggests.")
    if not slow:
        print(
            "\n  No route survives on a majority of its gaps. That is the"
            " answer that"
        )
        print("  costs two days rather than real money.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="analyse_gap_persistence",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("path", type=str, help="the .jsonl written by the recorder")
    parser.add_argument(
        "--margin",
        type=float,
        default=0.0,
        help="bps required above break-even before a gap counts as open",
    )
    args = parser.parse_args(argv)

    path = Path(args.path)
    if not path.exists():
        print(f"no such file: {path}", file=sys.stderr)
        return 1
    series = load(path)
    if not series:
        print(f"no samples in {path}", file=sys.stderr)
        return 1
    report(series, args.margin)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
