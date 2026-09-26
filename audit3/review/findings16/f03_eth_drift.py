"""Finding 3: Ethereum follow-up reads inside one 12 s block give 0.0 bps drift samples.

Independent reproduction with the real ExecutionDrift class (arbsim/sim/drift.py), fed from a
synthetic chain: blocks sealed every 12 s, the engine reading the pool every 6 s with a random
phase, and a gap that the next block closes by M bps (searchers restore the pool in one block).
The "truth" for a transaction sent at the decision and landing up to 15 s later is at least one new
block, i.e. the full M move. We compare the model's mean charge with M.

Part 2 prices the effect on the Ethereum trades of audit2/engine_run (read only) in two ways.
"""
from __future__ import annotations

import json
import math
import random
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from arbsim.sim.drift import MIN_SAMPLES, ExecutionDrift  # noqa: E402

BLOCK = 12.0
TICK = 6.0
LATENCY = 15.0  # DEFAULT_LATENCY_SECONDS["ethereum"]


def simulate(move_bps: float, events: int, seed: int) -> ExecutionDrift:
    rng = random.Random(seed)
    drift = ExecutionDrift(latency_seconds=LATENCY, seed=seed)
    t = 0.0
    price = 1.0
    for _ in range(events):
        t += 600.0 + rng.random() * 60.0  # events far apart; random phase against the block clock
        block_before = math.floor(t / BLOCK)
        # pool at the decision read: the state of the last sealed block
        drift.observe(t, price)
        drift.open_gap(t, price, +1)  # gap closes by the pool rising
        t_follow = t + TICK
        block_after = math.floor(t_follow / BLOCK)
        if block_after > block_before:  # a block was sealed between the reads: searchers closed the gap
            price *= 1.0 + move_bps / 10_000.0
        drift.observe(t_follow, price)
        price = 1.0  # reset for the next independent event (the unconditional series is irrelevant here)
        drift._last = None
    return drift


def part1() -> None:
    print("== Part 1: synthetic 12 s chain, 6 s reads, 15 s latency, one-block reversal M = 100 bps")
    drift = simulate(100.0, 400, seed=7)
    samples = [m for m, _ in drift._conditional]
    zeros = sum(1 for m in samples if m == 0.0)
    print(f"conditional samples {len(samples)}; exactly 0.0: {zeros} ({zeros / len(samples):.0%})")
    elapsed = {round(e, 3) for _, e in drift._conditional}
    print(f"elapsed of every sample: {sorted(elapsed)} s -> nonzero samples rescaled x{math.sqrt(LATENCY / TICK):.3f}"
          f" (a per-block sample would be x{math.sqrt(LATENCY / BLOCK):.3f})")
    draws = [drift.draw_bps() for _ in range(20_000)]
    print(f"mean draw {statistics.fmean(draws):+.1f} bps; share of draws = 0: "
          f"{sum(1 for d in draws if d == 0.0) / len(draws):.0%}; nonzero draw value {min(draws):+.1f} bps")
    print("truth for a tx landing >= 1 block later: -100.0 bps on every trade")
    print(f"=> model under-charges by {100 + statistics.fmean(draws):.1f} bps on average (x1.0 truth) or "
          f"{100 * math.sqrt(LATENCY / BLOCK) + statistics.fmean(draws):.1f} bps (x1.118 truth); "
          "half the trades are charged nothing")
    thin = simulate(100.0, 4, seed=3)
    print(f"thin regime (< {MIN_SAMPLES} samples, draw = worst sample): samples "
          f"{[round(m, 1) for m, _ in thin._conditional]} -> draw {thin.draw_bps():+.1f} bps "
          "(over-charges by 58% until 8 samples exist)")


def part2() -> None:
    print("\n== Part 2: audit2/engine_run Ethereum trades (read only)")
    trades = [json.loads(l) for l in open(ROOT / "audit2/engine_run/trades.jsonl", encoding="utf-8") if l.strip()]
    eth = [t for t in trades if "|ethereum:" in t["route_id"]]
    up = math.sqrt(LATENCY / TICK)
    per_block = math.sqrt(LATENCY / BLOCK)
    rows = []
    for t in eth:
        leg = next((l for l in t["legs"] if l.get("leg") == "execution drift"), None)
        rows.append((t["token"], t["notional_usd"], leg["bps"] if leg else 0.0, t["profit_usd"]))
    tokens = sorted({r[0] for r in rows})
    total_charged = total_a = total_b = 0.0
    print(f"{'token':7s} {'n':>3s} {'zero':>4s} {'charged$':>9s} {'A: every trade one-block move x1.118':>38s} {'B: same, x1.0':>14s}")
    for token in tokens:
        mine = [r for r in rows if r[0] == token]
        charged = sum(r[1] * r[2] / 1e4 for r in mine)
        nonzero = [r for r in mine if r[2] != 0.0]
        if not nonzero:
            print(f"{token:7s} {len(mine):3d} {len(mine):4d} {charged:9.2f}   (no nonzero sample drawn: cannot size)")
            continue
        block_moves = [abs(r[2]) / up for r in nonzero]  # the one-block move each nonzero draw came from
        mean_block = statistics.fmean(block_moves)
        # nonzero trades keep their own block move; zero trades get the route's mean block move
        a = -sum((abs(r[2]) / up if r[2] else mean_block) * per_block * r[1] / 1e4 for r in mine)
        b = -sum((abs(r[2]) / up if r[2] else mean_block) * r[1] / 1e4 for r in mine)
        total_charged += charged
        total_a += a
        total_b += b
        zeros = len(mine) - len(nonzero)
        print(f"{token:7s} {len(mine):3d} {zeros:4d} {charged:9.2f} {a:38.2f} {b:14.2f}")
    print(f"total charged ${total_charged:.2f}; A ${total_a:.2f} (under-charge ${total_charged - total_a:.2f}); "
          f"B ${total_b:.2f} (under-charge ${total_charged - total_b:.2f})")
    print("A/B assume each zero-draw trade would have faced the route's mean one-block move; a route whose")
    print("pool genuinely did not move in the block gets less. Only PHA has enough zero draws to matter.")


if __name__ == "__main__":
    part1()
    part2()
