"""Openers of the fresh scan not already covered by the prior selection.

    venv/Scripts/python.exe audit4/candidates/select_fresh.py --scan audit4/scan_fresh.jsonl

A route counts as an opener if it is 'open' in at least one sample (the
scanner's own flag, any size). Covered = same venue, symbol, chain and pool as
a route in prior_evm_specs.json / prior_solana_specs.json. Writes
fresh_ids_evm.txt, fresh_ids_solana.txt and fresh_openers.csv (per route:
samples open, directions, best net at any size, transfers, tax).
"""

from __future__ import annotations

import argparse
import csv
import json
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
RECORDABLE = {"bsc", "ethereum", "base", "arbitrum", "optimism", "avalanche"}


def key(venue, symbol, chain, pool):
    return (venue, symbol, chain, (pool or "").lower())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--scan", default="audit4/scan_fresh.jsonl")
    a = ap.parse_args()
    covered = set()
    for f in ("prior_evm_specs.json", "prior_solana_specs.json"):
        for s in json.loads((HERE / f).read_text(encoding="utf-8")):
            covered.add(key(s["venue"], s["symbol"], s["chain"], s["pool"]))
    info = {}
    opens = defaultdict(int)
    dirs = defaultdict(set)
    best = defaultdict(float)
    samples = set()
    with open(a.scan, encoding="utf-8") as fh:
        for line in fh:
            if '"route"' not in line:
                continue
            r = json.loads(line)
            if r.get("type") != "route":
                continue
            samples.add(r.get("sample"))
            rid = r["route_id"]
            info[rid] = r
            if r.get("open"):
                opens[rid] += 1
                dirs[rid].add(r.get("direction"))
                best[rid] = max(best[rid], float(r.get("best_net_usd") or 0.0))
    evm, sol, rows = [], [], []
    for rid, n in sorted(opens.items(), key=lambda x: -x[1]):
        r = info[rid]
        k = key(r["venue"], r["symbol"], r["chain"], r.get("pool"))
        is_cov = k in covered
        rows.append([rid, r["venue"], r["chain"], n, "|".join(sorted(dirs[rid])), round(best[rid], 2),
                     r.get("transfers"), r.get("tax_buy"), r.get("tax_sell"), r.get("tax_source"), is_cov])
        if is_cov:
            continue
        if r["chain"] in RECORDABLE:
            evm.append(rid)
        elif r["chain"] == "solana":
            sol.append(rid)
    (HERE / "fresh_ids_evm.txt").write_text("\n".join(evm) + "\n", encoding="utf-8")
    (HERE / "fresh_ids_solana.txt").write_text("\n".join(sol) + "\n", encoding="utf-8")
    with open(HERE / "fresh_openers.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["route_id", "venue", "chain", "samples_open", "directions", "best_net_usd", "transfers",
                    "tax_buy", "tax_sell", "tax_source", "covered_by_prior"])
        w.writerows(rows)
    print(f"{len(samples)} samples, {len(info)} routes seen, {len(opens)} ever open; "
          f"{sum(1 for r in rows if r[-1])} already covered; new: {len(evm)} EVM, {len(sol)} Solana")


if __name__ == "__main__":
    main()
