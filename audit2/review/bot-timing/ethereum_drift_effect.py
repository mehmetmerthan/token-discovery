"""Dollar effect of block-granular drift sampling on the Ethereum routes of audit2/engine_run.

For each Ethereum trade: the drift leg charged (0 when the draw was a
same-block zero), the one-block move it came from (charged / sqrt(15/6)),
and what the route would have been charged had every trade drawn a
one-block move (x1.0, the raw block move, and x1.12 = sqrt(15/12)).
"""
from __future__ import annotations

import json
import statistics
from collections import defaultdict
from pathlib import Path

RUN = Path(__file__).resolve().parents[3] / "audit2" / "engine_run"
UP = (15.0 / 6.0) ** 0.5          # what _to_latency applies to a 6 s adverse move at 15 s
PER_BLOCK = (15.0 / 12.0) ** 0.5  # what it would apply to a 12 s move


def main() -> None:
    trades = [json.loads(line) for line in open(RUN / "trades.jsonl", encoding="utf-8") if line.strip()]
    eth = [t for t in trades if "ethereum" in t["route_id"]]
    by_token = defaultdict(list)
    for t in eth:
        by_token[t["token"]].append(t)
    total_charged = total_x1 = total_x112 = 0.0
    print(f"{'token':7s} {'n':>3s} {'legs':>4s} {'zero':>4s} {'charged$':>9s} {'raw block$':>10s} {'if all x1.0$':>12s} {'if all x1.12$':>13s} {'booked$':>8s}")
    for token, rows in sorted(by_token.items(), key=lambda kv: -len(kv[1])):
        legs = [leg for row in rows for leg in row["legs"] if leg["leg"] == "execution drift"]
        charged = sum(leg["usd"] for leg in legs)
        zero = len(rows) - len(legs)
        raw_block_usd = charged / UP  # the one-block move behind the charged legs
        # Average raw block move per charged trade, in bps of notional, applied to every trade.
        if legs:
            raw_bps = [leg["bps"] / UP for leg in legs]
            mean_raw_bps = statistics.mean(raw_bps)
        else:
            mean_raw_bps = 0.0
        notional_all = sum(row["notional_usd"] for row in rows)
        all_x1 = notional_all * mean_raw_bps / 10_000.0
        all_x112 = all_x1 * PER_BLOCK
        booked = sum(row["profit_usd"] for row in rows)
        total_charged += charged
        total_x1 += all_x1
        total_x112 += all_x112
        print(f"{token:7s} {len(rows):3d} {len(legs):4d} {zero:4d} {charged:9.2f} {raw_block_usd:10.2f} {all_x1:12.2f} {all_x112:13.2f} {booked:8.2f}")
    print(f"\nethereum routes: charged ${total_charged:.2f}; if every trade drew a one-block move: "
          f"${total_x1:.2f} (x1.0) / ${total_x112:.2f} (x1.12)")
    print(f"difference vs charged: ${total_x1 - total_charged:+.2f} (x1.0) / ${total_x112 - total_charged:+.2f} (x1.12)")
    print("negative difference = the run UNDER-charged drift (overstated profit) on these routes")


if __name__ == "__main__":
    main()
