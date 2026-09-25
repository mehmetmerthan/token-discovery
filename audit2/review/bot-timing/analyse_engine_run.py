"""Read-only look at audit2/engine_run: drift legs, tick timing, shared markets."""
from __future__ import annotations

import json
import statistics
from collections import Counter, defaultdict
from pathlib import Path

RUN = Path(__file__).resolve().parents[3] / "audit2" / "engine_run"


def load(name):
    with open(RUN / name, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def main() -> None:
    trades = load("trades.jsonl")
    ticks = load("ticks.jsonl")

    print("== tick timing ==")
    durations = [t["duration_seconds"] for t in ticks]
    stamps = [t["timestamp"] for t in ticks]
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    print(f"ticks {len(ticks)}  duration median {statistics.median(durations):.2f}s  "
          f"p90 {sorted(durations)[int(0.9 * len(durations))]:.2f}s  max {max(durations):.2f}s")
    print(f"inter-tick gap median {statistics.median(gaps):.2f}s  max {max(gaps):.2f}s  "
          f"ticks longer than the 6 s interval: {sum(d > 6.0 for d in durations)}")

    print("\n== trades by token: drift legs ==")
    by_token = defaultdict(list)
    for trade in trades:
        by_token[trade["token"]].append(trade)
    for token, rows in sorted(by_token.items(), key=lambda kv: -len(kv[1])):
        drift = [leg for row in rows for leg in row["legs"] if leg["leg"] == "execution drift"]
        drift_bps = [leg["bps"] for leg in drift]
        decided = sum(row["profit_usd"] - row["drift_usd"] for row in rows)
        booked = sum(row["profit_usd"] for row in rows)
        latency = {leg["latency_s"] for leg in drift}
        distinct = Counter(round(b, 2) for b in drift_bps)
        print(f"{token:8s} n={len(rows):3d} decided ${decided:8.2f} booked ${booked:8.2f} "
              f"drift ${sum(row['drift_usd'] for row in rows):8.2f} latency {sorted(latency)} "
              f"drift bps median {statistics.median(drift_bps) if drift_bps else 0:.1f} "
              f"min {min(drift_bps) if drift_bps else 0:.1f} max {max(drift_bps) if drift_bps else 0:.1f} "
              f"distinct values {len(distinct)} zero draws {sum(1 for b in drift_bps if b == 0)}")
        if len(distinct) <= 6:
            print("         values:", dict(distinct))

    print("\n== same-tick trades on a shared exchange market ==")
    by_stamp = defaultdict(list)
    for trade in trades:
        by_stamp[(trade["timestamp"], trade["token"])].append(trade["route_id"])
    shared = {k: v for k, v in by_stamp.items() if len(v) > 1}
    print(f"ticks where two routes of one token both traded: {len(shared)}")
    for (stamp, token), routes in list(shared.items())[:5]:
        print(f"  {token} @ {stamp}: {[r.split('|')[2] for r in routes]}")

    print("\n== decided vs booked, sign flips caused by drift ==")
    flips = [t for t in trades if t["profit_usd"] < 0 <= t["profit_usd"] - t["drift_usd"]]
    print(f"trades decided positive that drift made negative: {len(flips)} of {len(trades)}; "
          f"drift on those ${sum(t['drift_usd'] for t in flips):.2f}")
    below = [t for t in trades if 0 <= t["profit_usd"] < 0.10]
    print(f"trades booked in [0, floor): {len(below)}")

    print("\n== realised spread and implied gross gap per trade (for the believability gate) ==")
    for token, rows in sorted(by_token.items(), key=lambda kv: -len(kv[1])):
        implied = []
        for row in rows:
            cost_bps = row["costs"]["total_usd"] / row["notional_usd"] * 10_000
            decided_bps = (row["profit_usd"] - row["drift_usd"]) / row["notional_usd"] * 10_000
            implied.append(decided_bps + cost_bps)
        print(f"{token:8s} implied gross gap bps: median {statistics.median(implied):.1f} max {max(implied):.1f}")


if __name__ == "__main__":
    main()
