"""Phase 2(b): every route the venue scan saw with a positive net edge.

    python audit3/analyse_scan.py audit3/venues_full.jsonl [--csv out.csv] > audit3/venues_full_analysis.txt

A scan row exists when a route's raw gap cleared its screen (taker fee +
pool fee + 10 bps margin + tax); ``open`` means the best of the evaluated
sizes nets more than zero after the venue's taker fee, the pool fee, gas and
tax, on a chain-confirmed (or Jupiter-quoted) pool price, not blocked by a
tax and not pending confirmation. This lists every route-direction that was
open in at least one sample, with how often, at what size, net of what, and
the labels that decide whether it is real: transfer status, how the token's
identity was established, the price source, the gap against other venues.
"""

from __future__ import annotations

import argparse
import csv
import json
import statistics
from collections import defaultdict
from datetime import datetime, timezone


def utc(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%m-%d %H:%M")


def main(argv=None):
    import sys
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("file")
    ap.add_argument("--csv", default=None)
    args = ap.parse_args(argv)
    samples = set()
    universe_routes = {}
    seen = defaultdict(int)  # route-direction -> screened rows
    opened = defaultdict(list)
    errors = 0
    first = last = None
    with open(args.file) as fh:
        for line in fh:
            r = json.loads(line)
            typ = r.get("type")
            if typ == "universe":
                universe_routes[r.get("version")] = r.get("routes")
                continue
            if typ == "sample":
                if r.get("error"):
                    errors += 1
                continue
            if typ != "route":
                continue
            samples.add(r["sample"])
            first = r["ts"] if first is None else min(first, r["ts"])
            last = r["ts"] if last is None else max(last, r["ts"])
            key = (r["route_id"], r["direction"])
            seen[key] += 1
            if r.get("open"):
                opened[key].append(r)
    n = len(samples)
    hours = (last - first) / 3600 if first else 0
    print(f"SCAN {args.file}: {n} samples with rows, {utc(first)} -> {utc(last)} UTC ({hours:.2f} h), "
          f"{errors} samples lost to errors; {len(seen)} route-directions screened, {len(opened)} ever open")
    rows = []
    for key, rs in opened.items():
        rid, direction = key
        last_row = rs[-1]
        nets = [x["best_net_usd"] for x in rs]
        sizes = [float(x["best_size"]) for x in rs]
        gaps = [x.get("raw_gap_bps_book") or x.get("raw_gap_bps") or 0 for x in rs]
        other = [x.get("cex_vs_other_venues_bps") for x in rs if x.get("cex_vs_other_venues_bps") is not None]
        venue = last_row["venue"]
        suspicious = []
        if statistics.median(gaps) > 500:
            suspicious.append("gap>500bps")
        if last_row.get("transfers") != "on":
            suspicious.append(f"transfers:{last_row.get('transfers')}")
        if other and abs(statistics.median(other)) > 300:
            suspicious.append("off-other-venues")
        srcs = {x.get("dex_price_source") or "" for x in rs}
        if any(not (src.startswith("chain_quote") or src.startswith("jupiter")) for src in srcs):
            # the router/Jupiter quote failed and the scanner fell back to the
            # spot price with half-TVL depth: ROBO/ethereum quotes 0 USDC for any
            # sell (no liquidity below the tick) while booked open at $11 a trade
            suspicious.append("unquoted-depth")
        if (last_row.get("identity") or "").startswith("contract") is False:
            suspicious.append(f"identity:{last_row.get('identity')}")
        rows.append({
            "route": rid, "direction": direction, "venue": venue, "chain": last_row["chain"],
            "symbol": last_row["symbol"], "samples_open": len(rs), "samples_screened": seen[key],
            "share_of_samples": len(rs) / n if n else 0.0,
            "median_net_usd": statistics.median(nets), "max_net_usd": max(nets),
            "sum_net_usd": sum(nets), "median_size": statistics.median(sizes),
            "median_net_bps": statistics.median(x["best_net_bps"] for x in rs),
            "median_gap_bps": statistics.median(gaps), "taker_fee_bps": last_row.get("taker_fee_bps"),
            "dex_fee_bps": last_row.get("dex_fee_bps"), "gas_usd": last_row.get("gas_usd"),
            "tax": (last_row.get("tax_buy"), last_row.get("tax_sell")),
            "transfers": last_row.get("transfers"), "identity": last_row.get("identity"),
            "price_source": last_row.get("dex_price_source"), "liquidity_usd": last_row.get("liquidity_usd"),
            "vs_other_venues_bps": statistics.median(other) if other else None,
            "first_open": utc(rs[0]["ts"]), "last_open": utc(rs[-1]["ts"]),
            "labels": ",".join(suspicious) or "clean",
        })
    rows.sort(key=lambda x: -x["sum_net_usd"])
    print(f"\n{'route':42} {'dir':7} {'open':>5} {'share':>6} {'med$':>7} {'max$':>8} {'size':>6} "
          f"{'bps':>6} {'gap':>6} {'fee':>5} {'pool':>5} {'xfer':>8} labels")
    for x in rows:
        print(f"{x['route'][:42]:42} {x['direction'][:7]:7} {x['samples_open']:5d} {x['share_of_samples']:6.3f} "
              f"{x['median_net_usd']:7.2f} {x['max_net_usd']:8.2f} {x['median_size']:6.0f} "
              f"{x['median_net_bps']:6.0f} {x['median_gap_bps']:6.0f} {x['taker_fee_bps'] or 0:5.1f} "
              f"{x['dex_fee_bps'] or 0:5.0f} {str(x['transfers'])[:8]:>8} {x['labels']}")
    clean = [x for x in rows if x["labels"] == "clean"]
    print(f"\n{len(rows)} route-directions ever open; {len(clean)} clean (transfers on, contract identity, "
          f"gap under 500 bps, within 300 bps of other venues)")
    by_venue = defaultdict(int)
    for x in rows:
        by_venue[x["venue"]] += 1
    print("by venue:", dict(sorted(by_venue.items(), key=lambda kv: -kv[1])))
    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()) if rows else ["route"])
            w.writeheader()
            for x in rows:
                w.writerow(x)


if __name__ == "__main__":
    main()
