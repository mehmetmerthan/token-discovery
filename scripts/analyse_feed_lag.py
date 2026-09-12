"""Analyse a feed-lag measurement and decide whether the edge survives.

Reads the JSONL written by ``scripts.measure_feed_lag`` and answers three
questions, in increasing order of importance.

**1. How far apart are the two prices?**
Reported separately from the feed's *quantisation floor*.  DexScreener
rounds ``priceNative`` to a handful of significant figures, so a pool priced
at 0.5768 carries roughly half a basis point of rounding error before any
staleness is involved.  Counting that as lag would overstate the problem;
the floor is estimated from the feed's own decimal precision and subtracted
from the interpretation.

**2. Does the feed lag the chain, and by how much?**
Estimated by shifting the chain series against the feed series and finding
the shift that minimises disagreement.  This is only meaningful when the
price actually moved: if a pool traded flat for the whole window, every
shift fits equally well and the estimate is reported as indeterminate rather
than as zero lag.

**3. Does the arbitrage edge survive being priced from the chain?**
The one that decides whether the simulator's results stand.  For every
sample where the feed showed a tradeable gap, the same moment is re-priced
from chain truth.  A gap that vanishes under ground truth was never an
opportunity -- it was our own staleness.

Usage::

    python -m scripts.analyse_feed_lag --input out/measure/feed_lag.jsonl
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

MOVEMENT_THRESHOLD_BPS = 1.0
"""Minimum chain-price change between samples to count as a real move."""


@dataclass
class PoolSeries:
    """Every observation of one pool, in sampling order."""

    token: str
    chain: str
    dex: str
    pair: str
    kind: str
    reserve_source: str
    liquidity_usd: float
    samples: list[dict] = field(default_factory=list)

    @property
    def label(self) -> str:
        return f"{self.token}/{self.dex}/{self.pair}"

    @property
    def feed_prices(self) -> list[float]:
        return [row["feed_price_native"] for row in self.samples]

    @property
    def rpc_prices(self) -> list[float]:
        return [row["rpc_price_native"] for row in self.samples]

    @property
    def divergences_bps(self) -> list[float]:
        return [abs(row["divergence_bps"]) for row in self.samples]

    def quantisation_floor_bps(self) -> float:
        """Rounding error implied by the feed's reported precision.

        The feed publishes a rounded decimal, so the last digit it prints
        bounds how precisely the price can be expressed at all.  Half of that
        last place is the expected rounding error, and no disagreement
        smaller than it can be attributed to staleness.

        Derived from the actual unit in the last place rather than from a
        significant-figure count, because relative precision depends on the
        magnitude: a price of 0.5768 carries 0.87 bp of rounding, while
        1.323e-09 carries nearly 4 bp for the same four digits.

        The *finest* precision observed across the window is used, not the
        typical one.  A price that happens to land on a round number prints
        with trailing zeros stripped -- a feed reporting ``1.6000`` arrives as
        ``1.6`` -- which on its own would imply a 312 bp floor and hide any
        real disagreement behind it.  Over many samples some will show the
        feed's full precision, and that is the honest bound.
        """
        finest_ulp = math.inf
        reference_price = 0.0
        for row in self.samples:
            price = float(row["feed_price_native"])
            if price <= 0:
                continue
            exponent = Decimal(repr(price)).as_tuple().exponent
            if not isinstance(exponent, int):
                continue
            unit_in_last_place = 10.0**exponent
            if unit_in_last_place < finest_ulp:
                finest_ulp = unit_in_last_place
                reference_price = price
        if not math.isfinite(finest_ulp) or reference_price <= 0:
            return 0.0
        return 0.5 * finest_ulp / reference_price * 10_000.0

    def movement_threshold_bps(self) -> float:
        """Smallest chain move the feed could even express.

        A move finer than the feed's own rounding cannot show up in it, so
        counting such moves as evidence would imply a lag that is really
        quantisation.  Deep pools trade constantly in sub-basis-point
        increments; only moves above this threshold carry usable signal.
        """
        return max(MOVEMENT_THRESHOLD_BPS, 2.0 * self.quantisation_floor_bps())

    def movement_count(self) -> int:
        """How many samples showed a chain move the feed could reflect."""
        threshold = self.movement_threshold_bps()
        prices = self.rpc_prices
        moves = 0
        for previous, current in zip(prices, prices[1:]):
            if previous > 0 and abs(current / previous - 1.0) * 10_000.0 > threshold:
                moves += 1
        return moves

    def estimate_lag_samples(self, max_lag: int = 20) -> tuple[int, bool, bool]:
        """Shift that best aligns the chain series onto the feed series.

        Returns ``(lag_in_samples, is_determinate, is_clipped)``.
        Indeterminate means the pool barely moved, so the fit cannot
        distinguish one shift from another and no lag claim should be made.
        Clipped means the best fit sat at the edge of the search window, so
        the true lag may be larger than reported.
        """
        feed = self.feed_prices
        rpc = self.rpc_prices
        if len(feed) < max_lag + 5 or self.movement_count() < 5:
            return 0, False, False

        best_lag, best_error = 0, math.inf
        errors: list[float] = []
        for lag in range(max_lag + 1):
            residuals = [
                abs(rpc[index - lag] / feed[index] - 1.0)
                for index in range(lag, len(feed))
                if feed[index] > 0
            ]
            if not residuals:
                continue
            error = statistics.fmean(residuals)
            errors.append(error)
            if error < best_error:
                best_lag, best_error = lag, error

        # If shifting barely improves the fit, there is no detectable lag.
        if errors and max(errors) > 0:
            improvement = (max(errors) - best_error) / max(errors)
            if improvement < 0.05:
                return 0, False, False
        return best_lag, True, best_lag >= max_lag


def load(path: Path) -> dict[str, PoolSeries]:
    series: dict[str, PoolSeries] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        key = f"{row['chain']}:{row['pool'].lower()}"
        if key not in series:
            series[key] = PoolSeries(
                token=row["token"],
                chain=row["chain"],
                dex=row["dex"],
                pair=row["pair"],
                kind=row["kind"],
                reserve_source=row["reserve_source"],
                liquidity_usd=row.get("liquidity_usd", 0.0),
            )
        series[key].samples.append(row)
    return series


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = fraction * (len(ordered) - 1)
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


def render_table(rows: list[list[str]], headers: list[str]) -> str:
    if not rows:
        return "  (no rows)"
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    line = lambda cells: "  ".join(c.ljust(widths[i]) for i, c in enumerate(cells))
    return "\n".join(
        [line(headers), "  ".join("-" * w for w in widths)]
        + [line(r) for r in rows]
    )


def divergence_section(series: dict[str, PoolSeries], interval: float) -> str:
    rows = []
    for pool in sorted(series.values(), key=lambda s: -s.liquidity_usd):
        divergences = pool.divergences_bps
        if not divergences:
            continue
        floor = pool.quantisation_floor_bps()
        lag_samples, determinate, clipped = pool.estimate_lag_samples()
        median = statistics.median(divergences)
        lag_label = "n/a"
        if determinate:
            lag_label = f"{'>' if clipped else ''}{lag_samples * interval:.0f}s"
        rows.append(
            [
                pool.token,
                pool.chain,
                pool.dex[:11],
                pool.pair[:14],
                pool.reserve_source[:9],
                pool.kind,
                str(len(divergences)),
                str(pool.movement_count()),
                f"{median:.2f}",
                f"{percentile(divergences, 0.90):.2f}",
                f"{max(divergences):.2f}",
                f"{floor:.2f}",
                f"{max(0.0, median - floor):.2f}",
                lag_label,
            ]
        )
    return render_table(
        rows,
        [
            "TOKEN", "CHAIN", "DEX", "PAIR", "SRC", "KIND", "N", "MOVES",
            "MED bp", "P90 bp", "MAX bp", "ROUND", "NET bp", "LAG",
        ],
    )


def find_episodes(
    samples: list[dict], threshold: float
) -> list[list[dict]]:
    """Group consecutive samples of the same open gap into episodes.

    A gap that stays open for four minutes produces eighty samples at a
    three-second cadence, but it is *one* opportunity, not eighty.  Counting
    samples lets a single persistent gap outvote every other observation in
    the dataset.  An episode -- a maximal run of consecutive samples above
    the threshold -- is the honest unit.
    """
    episodes: list[list[dict]] = []
    current: list[dict] = []
    for row in samples:
        edge = row.get("edge_feed_bps")
        if _finite(edge) and edge >= threshold:
            current.append(row)
        elif current:
            episodes.append(current)
            current = []
    if current:
        episodes.append(current)
    return episodes


def episode_survives(episode: list[dict], threshold: float) -> bool:
    """Whether an episode still clears the threshold when priced on chain."""
    priced = [
        row["edge_rpc_bps"] for row in episode if _finite(row.get("edge_rpc_bps"))
    ]
    if not priced:
        return False
    return statistics.fmean(priced) >= threshold


def edge_section(series: dict[str, PoolSeries], threshold: float) -> tuple[str, dict]:
    """Re-price every feed-detected opportunity from the chain."""
    rows = []
    totals = {
        "detected": 0,
        "survived": 0,
        "losses": [],
        "pools_with_gaps": 0,
        "pools_surviving": 0,
        "episodes": 0,
        "episodes_surviving": 0,
    }

    for pool in sorted(series.values(), key=lambda s: -s.liquidity_usd):
        detected = [
            row
            for row in pool.samples
            if _finite(row.get("edge_feed_bps")) and row["edge_feed_bps"] >= threshold
        ]
        if not detected:
            continue
        survived = [
            row
            for row in detected
            if _finite(row.get("edge_rpc_bps")) and row["edge_rpc_bps"] >= threshold
        ]
        losses = [
            row["edge_feed_bps"] - row["edge_rpc_bps"]
            for row in detected
            if _finite(row.get("edge_rpc_bps"))
        ]
        totals["detected"] += len(detected)
        totals["survived"] += len(survived)
        totals["losses"].extend(losses)
        episodes = find_episodes(pool.samples, threshold)
        surviving_episodes = [
            ep for ep in episodes if episode_survives(ep, threshold)
        ]
        totals["episodes"] += len(episodes)
        totals["episodes_surviving"] += len(surviving_episodes)
        totals["pools_with_gaps"] += 1
        # A pool counts as surviving only if most of its gaps do. Sample
        # counts alone are misleading: one pool holding a persistent gap
        # contributes hundreds of samples and can outvote every other pool.
        if len(survived) >= 0.5 * len(detected):
            totals["pools_surviving"] += 1

        rows.append(
            [
                pool.token,
                pool.dex[:11],
                pool.pair[:14],
                str(len(episodes)),
                str(len(surviving_episodes)),
                str(len(detected)),
                f"{100 * len(survived) / len(detected):.0f}%",
                f"{statistics.fmean(r['edge_feed_bps'] for r in detected):.1f}",
                f"{statistics.fmean(r['edge_rpc_bps'] for r in detected if _finite(r.get('edge_rpc_bps'))):.1f}"
                if losses
                else "n/a",
                f"{statistics.fmean(losses):+.1f}" if losses else "n/a",
            ]
        )

    table = render_table(
        rows,
        [
            "TOKEN", "DEX", "PAIR", "EPISODES", "KEPT", "SAMPLES",
            "SAMPLE%", "FEED bp", "CHAIN bp", "DELTA",
        ],
    )
    return table, totals


def _finite(value: object) -> bool:
    return isinstance(value, (int, float)) and math.isfinite(value)


def verdict(series: dict[str, PoolSeries], totals: dict, threshold: float) -> str:
    lines = ["", "=" * 96, "VERDICT", "=" * 96]

    all_divergences = [d for pool in series.values() for d in pool.divergences_bps]
    if not all_divergences:
        return "\n".join(lines + ["  No comparable samples."])

    median = statistics.median(all_divergences)
    p99 = percentile(all_divergences, 0.99)
    floors = [pool.quantisation_floor_bps() for pool in series.values()]
    floor = statistics.median(floors) if floors else 0.0
    net = max(0.0, median - floor)
    movement = sum(pool.movement_count() for pool in series.values())

    lines.append(
        f"  feed-vs-chain divergence: median {median:.2f} bp, "
        f"p99 {p99:.2f} bp, rounding floor ~{floor:.2f} bp"
    )
    lines.append(f"  divergence net of rounding: {net:.2f} bp")
    lines.append(f"  chain price moves observed: {movement}")

    estimates = [pool.estimate_lag_samples() for pool in series.values()]
    determinate = [lag for lag, ok, _ in estimates if ok]
    clipped = sum(1 for _, ok, clip in estimates if ok and clip)
    if determinate:
        lines.append(
            f"  measurable lag on {len(determinate)} of {len(series)} pools "
            f"(median {statistics.median(determinate):.0f} samples"
            + (f", {clipped} pinned at the search limit" if clipped else "")
            + ")"
        )
    else:
        lines.append(
            "  no pool showed enough movement to estimate a lag -- "
            "run longer, or on more volatile pairs"
        )

    lines.append("")
    if totals["detected"] == 0:
        lines.append(
            f"  No sample showed a gap above {threshold:.0f} bp, so edge survival"
        )
        lines.append(
            "  is untested. That is itself informative: over this window there"
        )
        lines.append("  was nothing to capture on these pools.")
    else:
        rate = 100 * totals["survived"] / totals["detected"]
        pools_with = totals["pools_with_gaps"]
        pools_ok = totals["pools_surviving"]
        pool_rate = 100 * pools_ok / pools_with if pools_with else 0.0
        mean_loss = statistics.fmean(totals["losses"]) if totals["losses"] else 0.0
        lines.append(
            f"  {totals['detected']} feed-detected gaps above {threshold:.0f} bp; "
            f"{totals['survived']} survived chain pricing ({rate:.0f}% of samples)"
        )
        episodes = totals["episodes"]
        episodes_ok = totals["episodes_surviving"]
        episode_rate = 100 * episodes_ok / episodes if episodes else 0.0
        lines.append(
            f"  as distinct episodes: {episodes_ok} of {episodes} survived "
            f"({episode_rate:.0f}%)  <-- the honest unit"
        )
        lines.append(
            f"  by pool: {pools_ok} of {pools_with} kept most of their gaps "
            f"({pool_rate:.0f}% of pools)"
        )
        lines.append(f"  mean edge lost to re-pricing: {mean_loss:+.1f} bp")
        lines.append("")
        lines.append(
            "  A gap open for minutes yields one opportunity, not one per"
        )
        lines.append(
            "  sample, so the episode and per-pool rows carry the signal and"
        )
        lines.append("  the sample percentage is shown only for context.")
        lines.append("")
        # Every view must agree before calling the feed fit for purpose.
        if episode_rate >= 80 and pool_rate >= 70 and abs(mean_loss) < 10:
            lines.append("  READ: the feed is fit for research purposes. Keep")
            lines.append("  DexScreener for discovery and screening; proceed to the")
            lines.append("  long observation run. RPC is still required for live")
            lines.append("  execution, sizing and slippage bounds.")
        elif episode_rate >= 50 or pool_rate >= 50:
            lines.append("  READ: the edge is real but overstated by the feed. Build")
            lines.append("  the hybrid -- feed for screening, RPC to confirm before")
            lines.append("  committing -- and recalibrate expectations downward.")
        else:
            lines.append("  READ: most detected gaps do not survive chain pricing.")
            lines.append("  The simulator's results are substantially an artefact of")
            lines.append("  feed staleness. Do not proceed to a long run on this")
            lines.append("  data source.")

    concentrated = [p for p in series.values() if p.reserve_source == "synthetic"]
    if concentrated:
        worst = max(concentrated, key=lambda p: statistics.median(p.divergences_bps))
        lines.append("")
        lines.append(
            f"  Concentrated pools ({len(concentrated)} of {len(series)}) also test the"
        )
        lines.append(
            f"  simulator's TVL-based depth approximation. Worst price disagreement:"
        )
        lines.append(
            f"  {worst.label} at {statistics.median(worst.divergences_bps):.2f} bp median."
        )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="analyse_feed_lag",
        description="Decide whether DexScreener prices survive chain truth.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--input", default="out/measure/feed_lag.jsonl")
    parser.add_argument(
        "--threshold",
        type=float,
        default=40.0,
        help="gap in bps treated as a tradeable opportunity",
    )
    parser.add_argument(
        "--interval", type=float, default=3.0, help="sampling interval used"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    path = Path(args.input)
    if not path.exists():
        print(f"No measurement at {path}.", file=sys.stderr)
        return 1

    series = load(path)
    if not series:
        print(f"{path} contains no samples.", file=sys.stderr)
        return 1

    total = sum(len(pool.samples) for pool in series.values())
    span = max(
        (pool.samples[-1]["t"] - pool.samples[0]["t"] for pool in series.values()),
        default=0.0,
    )
    print("=" * 96)
    print("DEXSCREENER VERSUS CHAIN TRUTH")
    print("=" * 96)
    print(f"  samples {total:,} across {len(series)} pools over {span / 60:.1f} min")
    print()
    print("PRICE DISAGREEMENT")
    print(divergence_section(series, args.interval))
    print()
    print(f"EDGE SURVIVAL (gaps at or above {args.threshold:.0f} bp)")
    table, totals = edge_section(series, args.threshold)
    print(table)
    print(verdict(series, totals, args.threshold))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
