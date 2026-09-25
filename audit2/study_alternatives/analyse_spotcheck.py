"""Analyse spotcheck_books.jsonl: per ordered route (sell on A at the bid, buy
on B at the ask), the top-of-book gap net of both VIP0 taker fees and the
notional that can be walked through both books while the marginal net gap is
still positive.  Writes spotcheck_summary.json.

Fees (bps, taker, VIP0, no platform-token discount, as reports 26/27 used):
HTX 20, Gate 20 (pair 'fee' field = 0.2), KuCoin class 2 = 20 for XCH and BAL
(takerCoefficient 2 in allTickers, 2026-09-25).
"""
import json
import os
import statistics as st
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "spotcheck_books.jsonl")
FEES = {"htx": 20.0, "gate": 20.0, "kucoin": 20.0}


def walk(bids, asks, fa, fb):
    """Sell into bids on A (fee fa), buy from asks on B (fee fb).  Returns
    (notional_usd_bought, profit_usd, levels_used) while marginal net > 0."""
    i = j = 0
    bids = [list(x) for x in bids]
    asks = [list(x) for x in asks]
    notional = profit = 0.0
    used = 0
    while i < len(bids) and j < len(asks):
        bp, bq = bids[i]
        ap, aq = asks[j]
        edge = bp * (1 - fa) - ap * (1 + fb)
        if edge <= 0:
            break
        q = min(bq, aq)
        notional += q * ap
        profit += q * edge
        used += 1
        bids[i][1] -= q
        asks[j][1] -= q
        if bids[i][1] <= 1e-12:
            i += 1
        if asks[j][1] <= 1e-12:
            j += 1
    return notional, profit, used


samples = defaultdict(dict)
errors = defaultdict(int)
for line in open(SRC, encoding="utf-8"):
    r = json.loads(line)
    k = (r["venue"], r["symbol"])
    if "error" in r:
        errors[k] += 1
        continue
    if not r["bids"] or not r["asks"]:
        errors[k] += 1
        continue
    samples[r["sample"]][k] = r

n_samples = len(samples)
first = min(samples[s][k]["iso"] for s in samples for k in samples[s])
last = max(samples[s][k]["iso"] for s in samples for k in samples[s])

# per book: spread and depth
book_stats = {}
for k in sorted({k for s in samples.values() for k in s}):
    spreads, depth_bid, depth_ask, lat = [], [], [], []
    for s in samples.values():
        r = s.get(k)
        if not r:
            continue
        b0, a0 = r["bids"][0][0], r["asks"][0][0]
        spreads.append(1e4 * (a0 - b0) / ((a0 + b0) / 2))
        depth_bid.append(sum(p * q for p, q in r["bids"]))
        depth_ask.append(sum(p * q for p, q in r["asks"]))
        lat.append(r["latency_s"])
    book_stats[f"{k[0]}:{k[1]}"] = {
        "samples": len(spreads), "errors": errors.get(k, 0),
        "spread_bps_median": round(st.median(spreads), 1),
        "spread_bps_max": round(max(spreads), 1),
        "usd_in_top20_bids_median": round(st.median(depth_bid), 0),
        "usd_in_top20_asks_median": round(st.median(depth_ask), 0),
        "latency_s_median": round(st.median(lat), 2),
    }

routes = {}
for sym in ("XCH", "BAL"):
    venues = sorted({k[0] for s in samples.values() for k in s if k[1] == sym})
    for a in venues:
        for b in venues:
            if a == b:
                continue
            fa, fb = FEES[a] / 1e4, FEES[b] / 1e4
            gross, net, notionals, profits, gross_pos = [], [], [], [], 0
            for sid in sorted(samples):
                ra, rb = samples[sid].get((a, sym)), samples[sid].get((b, sym))
                if not ra or not rb:
                    continue
                bid, ask = ra["bids"][0][0], rb["asks"][0][0]
                g = 1e4 * (bid / ask - 1)
                nn = 1e4 * (bid * (1 - fa) / (ask * (1 + fb)) - 1)
                gross.append(g)
                net.append(nn)
                if g > 0:
                    gross_pos += 1
                if nn > 0:
                    no, pr, _ = walk(ra["bids"], rb["asks"], fa, fb)
                    notionals.append(no)
                    profits.append(pr)
            if not gross:
                continue
            routes[f"{sym} sell@{a} buy@{b}"] = {
                "samples": len(gross),
                "gross_gap_bps_median": round(st.median(gross), 1),
                "gross_gap_bps_max": round(max(gross), 1),
                "net_gap_bps_median": round(st.median(net), 1),
                "net_gap_bps_max": round(max(net), 1),
                "samples_gross_positive": gross_pos,
                "samples_net_positive": len(profits),
                "notional_inside_gap_usd_median": round(st.median(notionals), 2) if notionals else 0.0,
                "notional_inside_gap_usd_max": round(max(notionals), 2) if notionals else 0.0,
                "profit_inside_gap_usd_median": round(st.median(profits), 2) if profits else 0.0,
                "profit_inside_gap_usd_max": round(max(profits), 2) if profits else 0.0,
                "profit_if_taken_every_sample_usd": round(sum(profits), 2),
            }

out = {"source": SRC, "samples": n_samples, "first_iso": first, "last_iso": last,
       "fees_bps": FEES, "books": book_stats, "routes": routes}
with open(os.path.join(HERE, "spotcheck_summary.json"), "w", encoding="utf-8") as f:
    json.dump(out, f, indent=1)

print(f"{n_samples} samples, {first} .. {last}")
print("books:")
for k, v in book_stats.items():
    print(f"  {k:12s} n={v['samples']:3d} err={v['errors']:2d} spread med {v['spread_bps_median']:7.1f} max {v['spread_bps_max']:7.1f} bps; "
          f"top-20 depth bids ${v['usd_in_top20_bids_median']:,.0f} asks ${v['usd_in_top20_asks_median']:,.0f}; latency {v['latency_s_median']}s")
print("routes (sell at A's bid, buy at B's ask; net of 20+20 bps taker fees):")
for k, v in routes.items():
    print(f"  {k:26s} n={v['samples']:3d} gross med {v['gross_gap_bps_median']:7.1f} max {v['gross_gap_bps_max']:7.1f} | net med {v['net_gap_bps_median']:7.1f} max {v['net_gap_bps_max']:7.1f} | "
          f"net>0 in {v['samples_net_positive']:3d} samples; notional inside gap med ${v['notional_inside_gap_usd_median']:.2f} max ${v['notional_inside_gap_usd_max']:.2f}; "
          f"profit med ${v['profit_inside_gap_usd_median']:.2f} max ${v['profit_inside_gap_usd_max']:.2f}; sum if taken every sample ${v['profit_if_taken_every_sample_usd']:.2f}")
