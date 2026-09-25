"""Quantify drift, book-memory and own-impact effects on the two evidence runs.

Reads runs/real1/trades.jsonl and audit2/engine_run/trades.jsonl (read only)
and prints, per token and chain: trades whose drift draw was exactly zero
(no 'execution drift' leg), the profit booked on them, the drifted trades'
total drift, and the route profit.  Also the zero-draw count the report
does not print (conditional draws minus displaced trades).
"""

from __future__ import annotations

import collections
import json
import os
import sys

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))


def load(path):
    with open(os.path.join(REPO, path), encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def main() -> None:
    for path in ("audit2/engine_run/trades.jsonl", "runs/real1/trades.jsonl"):
        rows = load(path)
        print(f"== {path}: {len(rows)} trades, profit sum ${sum(r['profit_usd'] for r in rows):.2f}")
        by = collections.defaultdict(lambda: [0, 0.0, 0, 0.0, 0.0])
        drift_values = collections.defaultdict(list)
        for r in rows:
            chain = r["route_id"].split("|")[2].split(":")[0]
            legs = [l for l in r["legs"] if l.get("leg") == "execution drift"]
            key = (r["token"], chain)
            if legs:
                by[key][2] += 1
                by[key][3] += legs[0]["usd"]
                drift_values[key].append(legs[0]["bps"])
            else:
                by[key][0] += 1
                by[key][1] += r["profit_usd"]
            by[key][4] += r["profit_usd"]
        for key, v in sorted(by.items(), key=lambda kv: kv[0][1]):
            print(
                "  %-9s %-9s zero-drift n=%2d booked=$%8.2f | drifted n=%2d drift=$%8.2f | route profit $%8.2f"
                % (key[0], key[1], v[0], v[1], v[2], v[3], v[4])
            )
        for key, values in drift_values.items():
            repeated = {v: c for v, c in collections.Counter(values).items() if c > 1}
            if repeated:
                print(f"  repeated identical charges on {key[0]} ({key[1]}): {repeated}")
        impacted = [r for r in rows if r["counterfactual"]["own_impact_bps"] != 0]
        print(
            f"  own impact: {len(impacted)} trades, cost ${sum(r['counterfactual']['own_impact_cost_usd'] for r in impacted):.2f}"
        )
    rep = json.load(open(os.path.join(REPO, "audit2/engine_run/report.json"), encoding="utf-8"))
    draws = displaced = reconciled = expired = 0
    for token in rep["tokens"]:
        for route in token.get("all_routes", []):
            draws += route.get("conditional_drift_draws", 0)
            displaced += route.get("drifted_trades", 0)
            reconciled += route.get("own_impact_reconciled", 0)
            expired += route.get("own_impact_expired", 0)
    print(
        f"== engine_run report.json: conditional draws {draws}, trades displaced {displaced}, "
        f"zero draws (not printed anywhere) {draws - displaced}; own impact reconciled {reconciled}, expired {expired}"
    )


if __name__ == "__main__":
    main()
