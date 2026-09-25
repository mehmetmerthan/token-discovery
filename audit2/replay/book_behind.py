"""What sits behind a route's replayed trades: the KuCoin levels taken, their sizes,
how long they had stood, whether they were still there 1 s and 6 s later, per hour.

    venv\\Scripts\\python.exe audit2/replay/book_behind.py <recording.jsonl> <ROUTE> <trades.jsonl>
"""
import bisect
import json
import sys
import time
from collections import Counter, defaultdict

sys.path.insert(0, "audit2/replay")
import replay as R  # noqa: E402

sys.modules["__main__"].Row = R.Row  # the cache was pickled by replay.py run as __main__


def main() -> None:
    path, token, trades_path = sys.argv[1], sys.argv[2], sys.argv[3]
    routes = R.load(path)
    rows = next(v for k, v in routes.items() if k.split("|")[0] == token)
    times = [r.t for r in rows]
    trades = [json.loads(l) for l in open(trades_path, encoding="utf-8")]
    # dwell: how long each (price,size) pair had been present before the trade
    sizes = Counter()
    size_prices = defaultdict(set)
    size_usd = Counter()
    dwell = []
    still1 = still6 = total = 0.0
    per_hour = defaultdict(lambda: [0, 0.0, 0.0, 0.0])
    for tr in trades:
        i = bisect.bisect_left(times, tr["t"])
        row = rows[i]
        side_levels = row.asks if tr["side"] == "bid" else row.bids
        size_at = {p: s for p, s in side_levels}
        later1 = R._first_at_or_after(times, rows, tr["t"] + 1.0)
        later6 = R._first_at_or_after(times, rows, tr["t"] + 6.0)
        s1 = {p: s for p, s in ((later1.asks if tr["side"] == "bid" else later1.bids) if later1 else [])}
        s6 = {p: s for p, s in ((later6.asks if tr["side"] == "bid" else later6.bids) if later6 else [])}
        h = time.strftime("%H", time.gmtime(tr["t"]))
        per_hour[h][0] += 1
        per_hour[h][1] += tr["decided"]
        per_hour[h][2] += tr["delivered"]
        per_hour[h][3] += tr["notional"]
        for p, q in tr["consumed"]:
            raw = size_at.get(p, q)
            key = round(raw, 1)
            sizes[key] += 1
            size_prices[key].add(p)
            size_usd[key] += p * q
            # dwell: walk back while (p, raw) present
            j = i
            while j > 0:
                prev = rows[j - 1]
                lv = prev.asks if tr["side"] == "bid" else prev.bids
                if any(abs(pp - p) < 1e-15 and abs(ss - raw) < 1e-9 for pp, ss in lv):
                    j -= 1
                else:
                    break
            dwell.append(tr["t"] - rows[j].t)
            total += p * q
            still1 += p * min(q, s1.get(p, 0.0))
            still6 += p * min(q, s6.get(p, 0.0))
    dwell.sort()
    n = len(dwell)
    print(f"{token}: {len(trades)} trades, {n} levels taken, notional ${sum(t['notional'] for t in trades):,.2f}")
    if n:
        print(f"  dwell before take: p25 {dwell[n//4]:.1f}s  median {dwell[n//2]:.1f}s  p75 {dwell[3*n//4]:.1f}s; {sum(1 for d in dwell if d < 2)/n:.0%} under 2 s, {sum(1 for d in dwell if d >= 60)/n:.0%} over 60 s")
        print(f"  still at the same price: {still1/total:.0%} of taken notional 1 s later, {still6/total:.0%} 6 s later")
    print("  most-taken sizes (size, times taken, distinct prices, $ taken):")
    for sz, c in sizes.most_common(12):
        print(f"    {sz:>12,.1f}  x{c:<4} at {len(size_prices[sz]):>3} prices  ${size_usd[sz]:,.2f}")
    print(f"  distinct sizes: {len(sizes)}; share of $ from sizes taken 3+ times: {sum(size_usd[s] for s, c in sizes.items() if c >= 3)/max(total,1e-9):.0%}")
    print("  per UTC hour: trades / decided / delivered / KuCoin notional")
    for h in sorted(per_hour):
        c, dec, dl, nt = per_hour[h]
        print(f"    {h}h  {c:4}  ${dec:7.2f}  ${dl:7.2f}  ${nt:9,.2f}")


if __name__ == "__main__":
    main()
