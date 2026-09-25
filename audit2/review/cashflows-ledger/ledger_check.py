"""Recompute every runs/real1 trade from its legs and check C1.

Read-only over runs/real1. Writes a per-trade CSV next to this file.
"""
from __future__ import annotations

import csv
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
TRADES = ROOT / "runs/real1/trades.jsonl"
TICKERS = HERE / "allTickers.json"

EXPECTED_LEGS = {
    ("two_point", "buy_dex_sell_cex"): ["dex_buy_token", "cex_market_sell_token"],
    ("two_point", "buy_cex_sell_dex"): ["cex_market_buy_token", "gas", "dex_sell_token"],
    ("triangular", "buy_dex_sell_cex"): ["gas", "dex_buy_token", "cex_market_sell_token", "cex_market_buy_bridge"],
    ("triangular", "buy_cex_sell_dex"): ["cex_market_buy_token", "gas", "dex_sell_token", "cex_market_sell_bridge"],
}
ADJ_LEGS = {"execution drift", "own impact"}
REAL1_GAS = {"bsc": 0.15, "avalanche": 0.05, "ethereum": 2.5, "arbitrum": 0.05, "base": 0.02}
# today's rules: BSC measured $0.0057 (task); others from audit2/engine_run chain reads (median)
TODAY_GAS = {"bsc": 0.0057, "avalanche": 0.0008, "ethereum": 0.60, "arbitrum": 0.031, "base": 0.023}
BASE_RATE, KCS = 0.001, 0.8

rows = [json.loads(l) for l in open(TRADES)]
tick = {x["symbol"]: x for x in json.load(open(TICKERS))["data"]["ticker"]}


def today_class(symbol):
    x = tick.get(symbol)
    return int(x["takerCoefficient"]) if x else None


def implied_class(rate):
    """Fee rate paid -> class it implies at 10 bps x class x 0.8."""
    return rate / (BASE_RATE * KCS)


out_rows = []
mism_profit = []
mism_legs = []
fee_off = []
booked_above_legs = []
per_token = defaultdict(lambda: Counter())
tot = Counter()
class_seen = defaultdict(set)

for i, r in enumerate(rows, 1):
    key = (r["strategy"], r["side"])
    names = [l["leg"] for l in r["legs"]]
    core = [n for n in names if n not in ADJ_LEGS]
    if core != EXPECTED_LEGS[key]:
        mism_legs.append((i, r["token"], key, names))
    usd_in = sum(l.get("usd_in", 0.0) for l in r["legs"])
    usd_out = sum(l.get("usd_out", 0.0) for l in r["legs"])
    drift = sum(l.get("usd", 0.0) for l in r["legs"] if l["leg"] == "execution drift")
    legs_profit = usd_in - usd_out  # execution legs only
    booked = r["profit_usd"]
    if abs(booked - (legs_profit + drift)) > 2e-6:
        mism_profit.append((i, r["token"], booked, legs_profit + drift))
    if booked - legs_profit > 1e-6:
        booked_above_legs.append((i, r["token"], r["side"], booked, legs_profit, drift))
    # fees
    token_sym = r["route_id"].split("|")[-1].split("+")[0]
    bridge_sym = r["route_id"].split("+")[1] if "+" in r["route_id"] else ""
    fee_today = fee_paid = 0.0
    for l in r["legs"]:
        f = l.get("fee_usd")
        if f is None:
            continue
        gross = (l["usd_in"] + f) if "usd_in" in l else (l["usd_out"] - f)
        rate = f / gross
        is_bridge = "bridge" in l["leg"]
        sym = bridge_sym if is_bridge else token_sym
        cls_today = today_class(sym)
        cls_paid = implied_class(rate)
        class_seen[sym].add(round(cls_paid, 3))
        if abs(cls_paid - round(cls_paid)) > 0.02 or round(cls_paid) not in (1, 2, 3):
            fee_off.append((i, r["token"], l["leg"], rate * 1e4))
        fee_paid += f
        fee_today += gross * BASE_RATE * (cls_today or round(cls_paid)) * KCS
    # gas
    chain = r["route_id"].split("|")[2].split(":")[0]
    gas_booked = r["costs"]["gas_usd"]
    if abs(gas_booked - REAL1_GAS[chain]) > 1e-9:
        fee_off.append((i, r["token"], "gas", gas_booked))
    # today's value: today's class fees, today's gas, favourable drift removed
    fav = max(drift, 0.0)
    today = booked - (fee_today - fee_paid) - (TODAY_GAS[chain] - gas_booked) - fav
    # sanity on the counterfactual block
    cf = r["counterfactual"]
    cf_ok = abs(cf["cex_fees_paid_usd"] - fee_paid) < 2e-6 and abs(cf["drift_usd"] - drift) < 2e-6
    t = per_token[r["token"]]
    t["n"] += 1
    t["profit"] += booked
    t["legs"] += legs_profit
    t["drift"] += drift
    t["fav"] += fav
    t["adv"] += min(drift, 0.0)
    t["fees_paid"] += fee_paid
    t["fees_today"] += fee_today
    t["gas"] += gas_booked
    t["gas_today"] += TODAY_GAS[chain]
    t["today"] += today
    t["conv_fee"] += sum(l.get("conversion_usd", 0.0) for l in r["legs"])
    t["withdrawal"] += r["costs"]["withdrawal_usd"] + r["costs"]["wrapping_usd"]
    out_rows.append(dict(i=i, token=r["token"], strategy=r["strategy"], side=r["side"], chain=chain,
                         notional=r["notional_usd"], booked=round(booked, 6), legs=round(legs_profit, 6),
                         drift=round(drift, 6), fees_paid=round(fee_paid, 6), fees_today=round(fee_today, 6),
                         gas=gas_booked, gas_today=TODAY_GAS[chain], today=round(today, 6), cf_ok=cf_ok))

with open(HERE / "real1_ledger.csv", "w", newline="") as fh:
    w = csv.DictWriter(fh, fieldnames=list(out_rows[0].keys()))
    w.writeheader()
    w.writerows(out_rows)

print(f"trades {len(rows)}")
print(f"profit != legs+drift (>2e-6): {len(mism_profit)}", mism_profit[:5])
print(f"leg-set mismatches: {len(mism_legs)}", mism_legs[:5])
print(f"fee/gas legs off the class grid: {len(fee_off)}", fee_off[:10])
print(f"counterfactual block disagrees: {sum(1 for o in out_rows if not o['cf_ok'])}")
print(f"trades booked above their execution legs (favourable drift): {len(booked_above_legs)}, "
      f"sum of excess ${sum(b - l for _, _, _, b, l, _ in booked_above_legs):.2f}")
for x in booked_above_legs:
    print("   ", x[0], x[1], x[2], f"booked {x[3]:.4f} legs {x[4]:.4f} drift +{x[5]:.4f}")
print("\nfee class paid per symbol (implied from fee/gross):")
for s, v in sorted(class_seen.items()):
    print(f"   {s:10s} paid {sorted(v)}  today's coefficient {today_class(s)}")

print("\nper token: n, booked, legs-only, drift(fav/adv), fees paid, fees today, gas, gas today, today's value")
cols = ["n", "profit", "legs", "fav", "adv", "fees_paid", "fees_today", "gas", "gas_today", "today"]
for tok, t in sorted(per_token.items(), key=lambda kv: -kv[1]["profit"]):
    print(f"   {tok:9s}" + "".join(f"{t[c]:9.2f}" if c != 'n' else f"{t[c]:4d}" for c in cols))
    for c in cols:
        tot[c] += t[c]
print(f"   {'TOTAL':9s}" + "".join(f"{tot[c]:9.2f}" if c != 'n' else f"{tot[c]:4d}" for c in cols))
print(f"\nconversion fees inside legs ${sum(t['conv_fee'] for t in per_token.values()):.4f}; "
      f"withdrawal/wrapping inside trades ${sum(t['withdrawal'] for t in per_token.values()):.4f}")
print(f"sum profit_usd = ${tot['profit']:.4f}; legs-only = ${tot['legs']:.4f}; drift = ${tot['fav'] + tot['adv']:+.4f}")
print(f"C1: gross {tot['profit']:.2f}; transfers 39.76 (report line); net {tot['profit'] - 39.76:.2f}")
print("adverse bps per trade on notional that would zero today's value: "
      f"{tot['today'] / sum(r['notional_usd'] for r in rows) * 1e4:.1f} bps; notional sum ${sum(r['notional_usd'] for r in rows):.2f}")
