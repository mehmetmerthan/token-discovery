"""R3: how long does replay3's fresh-landing rule wait on Arbitrum rows (block = L1 number)?

Streams one route file; for each row taken as a decision at t, finds the landing row replay3's
_landing would pick with latency L (first row with t_r >= t+L and block > block_at_decision) and
reports the wait distribution, versus the plain +L rule.
    venv/Scripts/python.exe audit4/review/recorder/verify/arb_blocks.py <rows file> [latency]
"""
from __future__ import annotations

import bisect
import json
import statistics
import sys


def main(path: str, lat: float = 2.0) -> None:
    ts, bs = [], []
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            i = raw.find('"block": ')
            j = raw.find('"t": ')
            if i < 0 or j < 0:
                continue
            t = float(raw[j + 5: raw.index(",", j)])
            b = raw[i + 9: raw.index(",", i)]
            if b == "null":
                continue
            ts.append(t)
            bs.append(int(b))
    n = len(ts)
    repeats = sum(1 for k in range(1, n) if bs[k] == bs[k - 1])
    changes = [ts[k] for k in range(1, n) if bs[k] > bs[k - 1]]
    gaps = [b - a for a, b in zip(changes, changes[1:])]
    waits = []
    for k in range(0, n, 7):  # every 7th row as a decision
        t0, b0 = ts[k], bs[k]
        j = bisect.bisect_left(ts, t0 + lat)
        while j < n and bs[j] <= b0:
            if ts[j] - (t0 + lat) > 60:
                j = n
                break
            j += 1
        if j < n:
            waits.append(ts[j] - t0)
    waits.sort()
    q = lambda p: waits[int(p * (len(waits) - 1))]  # noqa: E731
    print(json.dumps({
        "file": path, "rows": n, "repeat_frac": round(repeats / max(1, n - 1), 4),
        "block_change_interval_s": {"median": round(statistics.median(gaps), 2),
                                    "mean": round(statistics.mean(gaps), 2), "max": round(max(gaps), 2)},
        "landing_wait_s_with_latency": lat,
        "wait_p10_p50_mean_p90_max": [round(q(0.1), 2), round(q(0.5), 2), round(statistics.mean(waits), 2),
                                      round(q(0.9), 2), round(waits[-1], 2)],
        "first_block": bs[0], "last_block": bs[-1],
    }, indent=1))


if __name__ == "__main__":
    main(sys.argv[1], float(sys.argv[2]) if len(sys.argv) > 2 else 2.0)
