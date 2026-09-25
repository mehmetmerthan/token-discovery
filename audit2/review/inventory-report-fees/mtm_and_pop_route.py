"""Token inventory is carried at cost, never marked to market.

Each route starts with $500 (two-point: $250 at the CEX + $250 on chain) or
$333.33 (triangular) of the token; a bid moves token from the chain bucket
to the CEX bucket and an ask the reverse, so the token *quantity* held is
constant and only its USD label (the starting price) is booked.  This
values that quantity at the first and last CEX fill price of each token in
the run, from the legs in trades.jsonl, and prints the POP route summary.
"""
import json
import sys

ROOT = "C:/Projects/Finance/token-discovery"


def cex_price(d):
    for leg in d["legs"]:
        if leg.get("leg", "").startswith("cex_") and "token" in leg.get("leg", "") and leg.get("average_price"):
            return leg["average_price"]
    return None


for run in ("runs/real1", "audit2/engine_run"):
    first, last, strat = {}, {}, {}
    for line in open(f"{ROOT}/{run}/trades.jsonl"):
        d = json.loads(line)
        px = cex_price(d)
        if px is None:
            continue
        key = d["route_id"]
        strat[key] = (d["token"], d["strategy"])
        first.setdefault(key, (d["timestamp"], px))
        last[key] = (d["timestamp"], px)
    rep = json.load(open(f"{ROOT}/{run}/report.json"))
    gross = {t["token"]: t.get("gross_profit_usd", t["profit_usd"]) for t in rep["tokens"]}
    print(f"== {run}: token inventory carried at cost; MTM over each route's first->last fill")
    total = 0.0
    rows = []
    for key in first:
        tok, st = strat[key]
        exposure = 500.0 if st == "two_point" else 1000.0 / 3.0
        p0, p1 = first[key][1], last[key][1]
        hours = (last[key][0] - first[key][0]) / 3600.0
        mtm = exposure * (p1 / p0 - 1.0)
        total += mtm
        rows.append((mtm, tok, st, p0, p1, hours, gross.get(tok, 0.0)))
    for mtm, tok, st, p0, p1, hours, g in sorted(rows):
        print(f"  {tok:9s} {st:10s} {hours:5.1f}h  price {p0:.6g} -> {p1:.6g} ({(p1/p0-1)*100:+.1f}%)  MTM on held token {mtm:+8.2f}  vs token gross {g:+.2f}")
    print(f"  sum MTM over routes with >=1 trade: ${total:+.2f}  (run gross ${sum(gross.values()):.2f}); inventory exposure ignored by every figure in the report")

rep = json.load(open(f"{ROOT}/runs/real1/report.json"))
for t in rep["tokens"]:
    if t["token"] == "POP":
        r = t["all_routes"][0]
        keys = ["route_id", "gas_usd", "cex_taker_fee_bps", "cex_fee_source", "max_notional_usd", "withdrawal_fee_token",
                "trades", "profit_usd", "notional_usd", "rotations", "travel_cost_usd", "rotations_refused",
                "declined_no_inventory", "capacity_usd", "breakeven_bps"]
        print("real1 POP route:", {k: r.get(k) for k in keys})
        print("real1 POP ledger:", r["costs"])
