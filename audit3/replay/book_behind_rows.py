"""The book behind a route's replayed trades, from the 1-second rows (any venue).

    python audit3/replay/book_behind_rows.py audit3/recordings/b1 --route "mexc:NOCKUSDT:base" \
        --trades audit3/replay/trades/b1_mexc_NOCKUSDT_base_trade_log_live.jsonl

book_behind.py works on KuCoin's event log (every book change and every
public print); other venues were recorded only as 1-second snapshots. For
each level a trade took (price, quantity at the decision), from the rows:
how long the same price had shown at least that quantity before the
decision, and after it: when the price disappeared, shrank below the
quantity, or was still there 60 s later. Without prints it cannot tell a
take from a cancel.
"""

from __future__ import annotations

import argparse
import bisect
import json
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from run_replay import safe_name  # noqa: E402


def size_at(levels, price):
    for p, s in levels:
        if abs(p - price) <= 1e-12 * max(1.0, abs(price)):
            return s
    return 0.0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("recording")
    ap.add_argument("--route", required=True)
    ap.add_argument("--trades", required=True)
    ap.add_argument("--horizon", type=float, default=60.0)
    args = ap.parse_args()
    rows = []
    with open(Path(args.recording) / "rows" / f"{safe_name(args.route)}.jsonl", encoding="utf-8") as fh:
        for raw in fh:
            try:
                r = json.loads(raw)
            except json.JSONDecodeError:
                continue
            rows.append((float(r["t"]), [(float(p), float(s)) for p, s in r.get("bids") or []],
                         [(float(p), float(s)) for p, s in r.get("asks") or []]))
    rows.sort(key=lambda x: x[0])
    times = [r[0] for r in rows]
    trades = [json.loads(l) for l in open(args.trades, encoding="utf-8") if l.strip()]
    stood, left_after, how = [], [], {"gone": 0, "shrank": 0, "still there": 0}
    levels = 0
    for t in trades:
        side = 2 if t["direction"] == "buy_cex" else 1  # asks taken when buying on the exchange
        k = bisect.bisect_right(times, t["t"]) - 1
        if k < 0:
            continue
        for p, q in t.get("consumed") or []:
            levels += 1
            j = k
            while j - 1 >= 0 and size_at(rows[j - 1][side], p) >= q * (1 - 1e-9) and times[k] - times[j - 1] < 3600:
                j -= 1
            stood.append(times[k] - times[j])
            outcome, dt = "still there", None
            m = k + 1
            while m < len(rows) and times[m] - times[k] <= args.horizon:
                s = size_at(rows[m][side], p)
                if s <= 0:
                    outcome, dt = "gone", times[m] - times[k]
                    break
                if s < q * (1 - 1e-9):
                    outcome, dt = "shrank", times[m] - times[k]
                    break
                m += 1
            how[outcome] += 1
            if dt is not None:
                left_after.append(dt)
    if not levels:
        print("no taken levels")
        return
    print(f"{args.route}: {len(trades)} trades, {levels} taken levels (1 s snapshots)")
    print(f"  stood before the decision (same price, >= the quantity): median {statistics.median(stood):.0f} s, "
          f"under 2 s {sum(1 for x in stood if x < 2) / len(stood):.0%}, over 60 s {sum(1 for x in stood if x > 60) / len(stood):.0%}")
    if left_after:
        print(f"  left after the decision: median {statistics.median(left_after):.0f} s; within 2 s "
              f"{sum(1 for x in left_after if x <= 2) / levels:.0%} of all taken levels, within 6 s "
              f"{sum(1 for x in left_after if x <= 6) / levels:.0%}")
    print("  " + ", ".join(f"{k} {v} ({v / levels:.0%})" for k, v in how.items()) + f" within {args.horizon:.0f} s")


if __name__ == "__main__":
    main()
