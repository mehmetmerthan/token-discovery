"""Does the venue pay what the model says it will?

The comparison that decides whether the edge survives contact.  Reported as
a distribution per route rather than an average, because an average hides
exactly the case that matters: a model right most of the time and wrong by
200 bps occasionally is not a model you can trade, and its mean looks fine.

The sign convention is the one to keep hold of.  **Negative means the venue
pays less than the model** -- the edge is smaller than every run claimed, by
that many basis points.  Positive means our model overstates the cost, so
the route is better than reported and has been under-traded.

Both were present on the first real run.  TUT quoted 73.6 bps *below* the
model and PLAY 30.0 bps *above*, because the fee table guessed one tier per
venue while each concentrated pool declares its own: TUT charges 1% and was
modelled at 0.25%, PLAY charges 0.01% and was modelled the same way.  Pooled
into one median those two nearly cancelled and printed "the model and the
router agree", which was false about both of them.  Hence: per route, never
pooled.

    python -m scripts.analyse_shadow out/shadow.jsonl
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

AGREEMENT_BPS = 5.0
"""Within this, model and venue are saying the same thing."""


def load(path: Path) -> dict[str, list[dict]]:
    rows: dict[str, list[dict]] = defaultdict(list)
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if row.get("token"):
                rows[row["token"]].append(row)
    return rows


def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = fraction * (len(ordered) - 1)
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    weight = position - low
    return ordered[low] * (1.0 - weight) + ordered[high] * weight


def report(rows: dict[str, list[dict]]) -> None:
    print("=" * 96)
    print("SHADOW -- venue quote against the simulator's model")
    print("negative = the venue pays LESS than the model, so the edge shrinks")
    print("=" * 96)

    everything: list[float] = []
    verdicts: list[tuple[str, float, float, int]] = []

    for token in sorted(rows):
        observations = rows[token]
        quoted = [row for row in observations if row.get("quoted")]
        kinds = {row.get("pool_kind") or "?" for row in observations}
        print(f"\n{token}  ({'/'.join(sorted(kinds))})")
        print(f"  {len(observations):,} observations, {len(quoted):,} quoted")
        if not quoted:
            notes = {row.get("note", "") for row in observations if row.get("note")}
            for note in sorted(n for n in notes if n):
                print(f"    not quoted: {note}")
            continue

        gaps = [row["disagreement_bps"] for row in quoted]
        edges = [row["edge_bps"] for row in quoted]
        everything.extend(gaps)
        median_gap = statistics.median(gaps)
        median_edge = statistics.median(edges)
        verdicts.append((token, median_gap, median_edge, len(quoted)))

        print(
            f"  disagreement: p10 {_percentile(gaps, 0.10):+7.1f}  "
            f"median {median_gap:+7.1f}  p90 {_percentile(gaps, 0.90):+7.1f}  "
            f"worst {min(gaps):+7.1f} bps"
        )
        breakeven = statistics.median([r["breakeven_bps"] for r in quoted])
        print(
            f"  edge seen:    median {median_edge:7.1f} bps   "
            f"break-even {breakeven:7.1f} bps"
        )
        share_bad = sum(1 for gap in gaps if gap < -10.0) / len(gaps)
        print(f"  quotes more than 10 bps below the model: {100 * share_bad:.1f}%")

    if not verdicts:
        print("\nNothing was quoted. The comparison has not been made.")
        return

    _verdict(verdicts, everything)


def _verdict(verdicts: list[tuple], everything: list[float]) -> None:
    """Judge per route. Pooling once printed agreement about two wrong routes."""
    print("\n" + "=" * 96)
    print("VERDICT")
    print("=" * 96)
    for token, gap, edge, count in sorted(verdicts, key=lambda row: row[1]):
        surviving = edge + gap
        outcome = "survives" if surviving > 0 else "GONE"
        print(
            f"  {token:9} edge {edge:6.1f} bps  {gap:+6.1f} from the venue"
            f"  -> {surviving:6.1f} bps  {outcome}   ({count} quotes)"
        )

    agree = [row for row in verdicts if abs(row[1]) <= AGREEMENT_BPS]
    disagree = [row for row in verdicts if abs(row[1]) > AGREEMENT_BPS]

    print()
    if agree:
        names = ", ".join(row[0] for row in agree)
        print(f"  Priced correctly to within {AGREEMENT_BPS:.0f} bps: {names}.")

    for token, gap, _edge, _count in sorted(disagree, key=lambda row: row[1]):
        print()
        if gap < 0:
            print(f"  {token}: the venue pays {abs(gap):.1f} bps LESS than the model.")
            print("    This route's edge is smaller than every run reported, by")
            print("    that much. Re-read its profit with the shortfall taken off.")
        else:
            print(f"  {token}: the venue pays {gap:.1f} bps MORE than the model.")
            print("    The model overstates this route's cost, so it is better")
            print("    than reported and has been under-traded.")

    if not disagree:
        print()
        print("  Pricing is not the open risk. Execution is: whether a gap")
        print("  survives the seconds between deciding and landing, against")
        print("  competition that can see the same gap.")

    print(f"\n  worst single quote: {min(everything):+.1f} bps against the model")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="analyse_shadow",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("path", type=str)
    args = parser.parse_args(argv)
    path = Path(args.path)
    if not path.exists():
        print(f"no such file: {path}", file=sys.stderr)
        return 1
    rows = load(path)
    if not rows:
        print(f"no observations in {path}", file=sys.stderr)
        return 1
    report(rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
