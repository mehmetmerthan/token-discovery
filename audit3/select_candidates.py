"""Phase 2(b): every route that showed a positive net edge, from the engine
run and the venue scan, merged and split into what can be recorded.

    python audit3/select_candidates.py --engine audit3/engine_full \
        --scan audit3/venues_full.jsonl --out audit3/candidates

Engine source: every route with at least one positive net probe at the touch
(audit_ticks.jsonl ``net_pos``) or one priced taker cycle with decided profit
above zero (audit_cycles.jsonl). Scan source: every route-direction open in
at least one sample. No selection by name. Writes:

    engine_ids.txt      engine route ids to record (KuCoin, EVM)
    scan_ids.txt        scan route ids to record (EVM pools not already
                        covered by an engine route on the same pool)
    candidates.csv      one row per route-direction with its evidence
    blind_spots.txt     candidates that cannot be recorded, and why
"""

from __future__ import annotations

import argparse
import csv
import json
import statistics
from collections import defaultdict
from pathlib import Path

RECORDABLE_CHAINS = {"bsc", "ethereum", "base", "arbitrum", "optimism", "avalanche"}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", default="audit3/engine_full")
    ap.add_argument("--scan", default="audit3/venues_full.jsonl")
    ap.add_argument("--out", default="audit3/candidates")
    args = ap.parse_args(argv)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    eng = Path(args.engine)
    routes = {json.loads(l)["route_id"]: json.loads(l) for l in open(eng / "routes_at_start.jsonl")}

    # -- engine evidence -------------------------------------------------------
    probe = defaultdict(list)
    ticks = 0
    with open(eng / "audit_ticks.jsonl") as fh:
        for line in fh:
            t = json.loads(line)
            ticks += 1
            for rid, direction, notional, profit, bps, gap in t.get("net_pos", []):
                probe[(rid, direction)].append((notional, profit, bps))
    cyc = defaultdict(list)
    for line in open(eng / "audit_cycles.jsonl"):
        c = json.loads(line)
        if c["decided_profit"] > 0:
            cyc[(c["route"], c["dir"])].append(c)
    rows = []
    engine_pools = {}
    for key in sorted(set(probe) | set(cyc)):
        rid, direction = key
        r = routes[rid]
        p = probe.get(key, [])
        cs = cyc.get(key, [])
        engine_pools[(r["pool"]["chain"], r["pool"]["pair_address"].lower())] = rid
        rows.append({
            "source": "engine", "route": rid, "direction": direction, "venue": "kucoin",
            "chain": r["pool"]["chain"], "pool": r["pool"]["pair_address"],
            "evidence_ticks": len(p), "share": round(len(p) / ticks, 4) if ticks else 0,
            "median_net_usd": round(statistics.median([x[1] for x in p]), 4) if p else None,
            "median_notional": round(statistics.median([x[0] for x in p]), 2) if p else None,
            "median_net_bps": round(statistics.median([x[2] for x in p]), 2) if p else None,
            "priced_cycles_positive": len(cs),
            "labels": "",
        })

    # -- scan evidence ----------------------------------------------------------
    opened = defaultdict(list)
    samples = set()
    with open(args.scan, encoding="utf-8") as fh:
        for line in fh:
            if '"route"' not in line[:30]:
                continue
            r = json.loads(line)
            if r.get("type") != "route":
                continue
            samples.add(r["sample"])
            if r.get("open"):
                opened[(r["route_id"], r["direction"])].append(r)
    n = len(samples)
    scan_ids, blind = [], []
    for (rid, direction), rs in sorted(opened.items()):
        last = rs[-1]
        labels = []
        if last.get("transfers") != "on":
            labels.append(f"transfers:{last.get('transfers')}")
        if not str(last.get("identity") or "").startswith("contract"):
            labels.append(f"identity:{last.get('identity')}")
        if any(not str(x.get("dex_price_source") or "").startswith(("chain_quote", "jupiter")) for x in rs):
            labels.append("unquoted-depth")
        same_pool = engine_pools.get((last["chain"], str(last.get("pool") or "").lower()))
        if last["venue"] == "kucoin" and same_pool:
            labels.append(f"same pool as engine route {same_pool}")
        rows.append({
            "source": "scan", "route": rid, "direction": direction, "venue": last["venue"],
            "chain": last["chain"], "pool": last.get("pool"),
            "evidence_ticks": len(rs), "share": round(len(rs) / n, 4) if n else 0,
            "median_net_usd": round(statistics.median(x["best_net_usd"] for x in rs), 4),
            "median_notional": statistics.median(float(x["best_size"]) for x in rs),
            "median_net_bps": round(statistics.median(x["best_net_bps"] for x in rs), 2),
            "priced_cycles_positive": None, "labels": ";".join(labels),
        })
        if last["chain"] not in RECORDABLE_CHAINS:
            blind.append(f"{rid}\t{direction}\tchain {last['chain']} not readable at 1 s by the recorder"
                         f" (Solana needs Jupiter, 0.5 req/s keyless)")
        elif not str(last.get("pool") or "").startswith("0x") or len(str(last.get("pool"))) != 42:
            blind.append(f"{rid}\t{direction}\tpool id {last.get('pool')} is not a pair contract (V4/Curve)")
        elif not (last["venue"] == "kucoin" and same_pool):
            scan_ids.append(rid)
    engine_ids = sorted({r["route"] for r in rows if r["source"] == "engine"})
    scan_ids = sorted(set(scan_ids))
    (out / "engine_ids.txt").write_text("\n".join(engine_ids) + "\n", encoding="utf-8")
    (out / "scan_ids.txt").write_text("\n".join(scan_ids) + "\n", encoding="utf-8")
    (out / "blind_spots.txt").write_text("\n".join(sorted(set(blind))) + "\n", encoding="utf-8")
    with open(out / "candidates.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        for r in rows:
            w.writerow(r)
    by_venue = defaultdict(int)
    for rid in scan_ids:
        by_venue[rid.split(":")[0]] += 1
    print(f"engine: {len(engine_ids)} routes ({sum(1 for r in rows if r['source'] == 'engine')} route-directions) "
          f"over {ticks:,} ticks; scan: {len(opened)} open route-directions over {n} samples -> "
          f"{len(scan_ids)} scan routes to record {dict(by_venue)}; {len(set(blind))} blind spots")


if __name__ == "__main__":
    main()
