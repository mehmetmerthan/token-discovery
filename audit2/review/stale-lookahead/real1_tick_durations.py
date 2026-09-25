"""How long runs/real1's ticks took, and which trades were booked in long ticks.

The engine fixes ``now`` at the start of a tick, then fetches tickers and
pools, then books and chain reads; every trade booked in the tick carries
that ``now`` and is priced against data fetched up to ``duration_seconds``
later.  A tick longer than the 6 s poll interval means the two legs of a
trade were fetched further apart than one whole cycle could be.

Read-only over runs/real1; writes nothing there.
"""
from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
TICKS = ROOT / "runs" / "real1" / "ticks.jsonl"
TRADES = ROOT / "runs" / "real1" / "trades.jsonl"
INTERVAL = 6.0


def main() -> int:
    ticks = [json.loads(line) for line in TICKS.open(encoding="utf-8") if line.strip()]
    trades = [json.loads(line) for line in TRADES.open(encoding="utf-8") if line.strip()]
    durations = sorted(t["duration_seconds"] for t in ticks)
    n = len(durations)

    def pct(p: float) -> float:
        return durations[min(n - 1, int(p * (n - 1)))]

    print(f"ticks: {n:,}")
    print(
        f"duration s: median {pct(0.5):.2f}  p90 {pct(0.9):.2f}  p99 {pct(0.99):.2f}  "
        f"max {durations[-1]:.2f}"
    )
    over = [d for d in durations if d > INTERVAL]
    print(f"ticks longer than the {INTERVAL:.0f} s interval: {len(over):,} ({100*len(over)/n:.1f}%)")
    for bound in (3.0, 6.0, 10.0, 20.0, 30.0, 60.0):
        c = sum(1 for d in durations if d > bound)
        print(f"  > {bound:5.0f} s: {c:6,} ticks")

    by_ts = {round(t["timestamp"], 3): t for t in ticks}
    joined = 0
    long_trades = []
    buckets = Counter()
    profit_buckets = Counter()
    for tr in trades:
        tick = by_ts.get(round(tr["timestamp"], 3))
        if tick is None:
            continue
        joined += 1
        d = tick["duration_seconds"]
        key = "<=3" if d <= 3 else ("3-6" if d <= 6 else ("6-10" if d <= 10 else ("10-20" if d <= 20 else ">20")))
        buckets[key] += 1
        profit_buckets[key] += tr["profit_usd"]
        if d > INTERVAL:
            long_trades.append((d, tr["token"], tr["profit_usd"], tr["notional_usd"], tr.get("price_source")))
    print(f"\ntrades joined to their tick by timestamp: {joined:,} of {len(trades):,}")
    for key in ("<=3", "3-6", "6-10", "10-20", ">20"):
        print(f"  tick {key:>5} s: {buckets[key]:4d} trades, ${profit_buckets[key]:.2f} gross")
    total_long = sum(p for _, _, p, _, _ in long_trades)
    print(
        f"\ntrades booked in ticks longer than one interval: {len(long_trades)} "
        f"(${total_long:.2f} of ${sum(t['profit_usd'] for t in trades):.2f} gross)"
    )
    for d, tok, p, notional, src in sorted(long_trades, reverse=True)[:15]:
        print(f"  {d:6.1f} s  {tok:8} ${p:7.2f} on ${notional:7.2f}  {src}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
