"""Phase 2(d): the book behind a route's replayed trades.

    python audit3/replay/book_behind.py --events audit3/recordings/b1_events.jsonl \
        --trades audit3/replay/trades/b1_POP_engine.jsonl --symbol POP-USDT

For every level a replayed trade took, from the recorder's event log (every
KuCoin book change, top 10, and every public trade print):

* how long the same order (same price, same size) had stood before the
  decision;
* how it left afterwards and when: taken (another taker's print at that
  price and side accounts for the drop), moved (the same size reappears at
  another price in the same update), reduced, grown, or cancelled;
* the quantity other takers printed at that price while it stood after the
  decision.

Timestamps are this machine's receive times (KuCoin's clock ran 0.66 s
ahead); only differences are used.
"""

from __future__ import annotations

import argparse
import bisect
import json
import statistics
from collections import Counter


def load(events_path: str, symbol: str):
    times, bids, asks, prints = [], [], [], []
    with open(events_path, encoding="utf-8") as fh:
        for raw in fh:
            if f'"s":"{symbol}"' not in raw:
                continue
            e = json.loads(raw)
            if e.get("k") == "t":
                prints.append((float(e["rx"]), float(e["p"]), float(e["q"]), e.get("side")))
                continue
            times.append(float(e["rx"]))
            bids.append({float(p): float(s) for p, s in e["b"]})
            asks.append({float(p): float(s) for p, s in e["a"]})
    return times, bids, asks, prints


def near(d: dict, price: float):
    for p, s in d.items():
        if abs(p - price) <= abs(price) * 1e-12:
            return s
    return None


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--events", required=True)
    ap.add_argument("--trades", required=True)
    ap.add_argument("--symbol", required=True)
    ap.add_argument("--horizon", type=float, default=120.0)
    args = ap.parse_args(argv)
    times, bids, asks, prints = load(args.events, args.symbol)
    print_times = [p[0] for p in prints]
    trades = [json.loads(l) for l in open(args.trades)]
    stood, left_after, outcome, others_q, taken_q = [], [], Counter(), 0.0, 0.0
    detail = []
    for tr in trades:
        t = tr["t"]
        side_books = asks if tr["direction"] == "buy_cex" else bids
        taker_side = "buy" if tr["direction"] == "buy_cex" else "sell"
        i0 = bisect.bisect_right(times, t) - 1
        if i0 < 0:
            continue
        for price, qty in tr.get("consumed") or []:
            size0 = near(side_books[i0], price)
            taken_q += qty
            if size0 is None:
                outcome["not in top 10 at decision"] += 1
                continue
            # back: how long had this exact order (price and size) stood?
            j = i0
            while j > 0 and near(side_books[j - 1], price) == size0:
                j -= 1
            stood.append(t - times[j])
            # forward: when and how did it change?
            k = i0 + 1
            while k < len(times) and times[k] - t <= args.horizon and near(side_books[k], price) == size0:
                k += 1
            if k >= len(times) or times[k] - t > args.horizon:
                outcome["still there at horizon"] += 1
                continue
            dt = times[k] - t
            left_after.append(dt)
            size1 = near(side_books[k], price)
            a = bisect.bisect_left(print_times, t)
            b = bisect.bisect_right(print_times, times[k] + 0.5)
            printed = sum(q for tt, p, q, s in prints[a:b]
                          if abs(p - price) <= abs(price) * 1e-12 and s == taker_side)
            others_q += printed
            if size1 is None:
                moved = any(abs(s - size0) <= size0 * 1e-9 for p, s in side_books[k].items())
                if printed >= size0 * 0.999:
                    how = "taken by another taker"
                elif moved:
                    how = "moved (same size, other price)"
                else:
                    how = "cancelled or refilled elsewhere" if printed <= 0 else "partly taken, rest pulled"
            elif size1 < size0:
                how = "reduced (taken)" if printed > 0 else "reduced (cancelled part)"
            else:
                how = "grew"
            outcome[how] += 1
            detail.append({"t": t, "price": price, "qty": qty, "size": size0, "stood_s": round(t - times[j], 2),
                           "left_after_s": round(dt, 2), "how": how, "others_printed": printed})
    n = sum(outcome.values())
    print(f"{args.symbol}: {len(trades)} replayed trades, {n} taken levels, {len(times):,} book updates, "
          f"{len(prints):,} public prints")
    if stood:
        print(f"  the order had stood (same price and size) before the decision: median {statistics.median(stood):.1f} s, "
              f"under 2 s {sum(1 for x in stood if x < 2) / len(stood):.0%}, over 30 s "
              f"{sum(1 for x in stood if x > 30) / len(stood):.0%}")
    if left_after:
        print(f"  it changed after the decision: median {statistics.median(left_after):.1f} s; within 0.5 s "
              f"{sum(1 for x in left_after if x <= 0.5) / len(left_after):.0%}, within 2 s "
              f"{sum(1 for x in left_after if x <= 2) / len(left_after):.0%}")
    for how, c in outcome.most_common():
        print(f"    {how:36} {c:5d}  ({c / n:.0%})")
    print(f"  other takers printed {others_q:,.2f} at the taken prices while those orders stood "
          f"(the replay took {taken_q:,.2f})")
    return detail


if __name__ == "__main__":
    main()
