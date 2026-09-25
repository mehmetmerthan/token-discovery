"""Recompute runs/real1 trade by trade from its own legs.

Independent of arbsim: reads runs/real1/trades.jsonl and report.json only,
plus a saved copy of KuCoin's public allTickers response for today's fee
classes.  Nothing under runs/ or out/ is written.

Checks per trade
  1. profit_usd == sum(usd_in) - sum(usd_out) + execution-drift usd
  2. every leg the topology/direction needs is present, quantities conserve
  3. each CEX fee == gross x class fee x 0.8 (KCS), class from the route's
     own fee field in report.json (what the engine saw) and from today's ticker
  4. gas per chain == the table the run used (ethereum 2.50, bsc 0.15, ...)
  5. drift sign: positive drift_usd is a favourable credit
  6. per-token and total sums against report.json / report.txt
Then re-prices the same 174 trades under today's rules.
"""
from __future__ import annotations

import csv
import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(r"C:\Projects\Finance\token-discovery")
RUN = ROOT / "runs" / "real1"
OUT = ROOT / "audit2" / "review" / "trade-ledger"
TICKERS = OUT / "allTickers_2026-09-25.json"

# CHAIN_GAS_USD at commit 70b9397 (the build that wrote runs/real1)
GAS_RUN = {"ethereum": 2.50, "bsc": 0.15, "arbitrum": 0.05, "avalanche": 0.05, "base": 0.02}
# today's rules: BSC gas measured 2026-09-24
GAS_TODAY = dict(GAS_RUN, bsc=0.0057)
KCS = 0.8
BASE_FEE = 0.001  # class 1 before discount
TOL = 2e-6

TOPOLOGY = {
    ("two_point", "buy_cex_sell_dex"): ["cex_market_buy_token", "gas", "dex_sell_token"],
    ("two_point", "buy_dex_sell_cex"): ["dex_buy_token", "cex_market_sell_token"],
    ("triangular", "buy_cex_sell_dex"): [
        "cex_market_buy_token", "gas", "dex_sell_token", "cex_market_sell_bridge",
    ],
    ("triangular", "buy_dex_sell_cex"): [
        "gas", "dex_buy_token", "cex_market_sell_token", "cex_market_buy_bridge",
    ],
}
EXTRA_LEGS = {"execution drift", "own impact"}


def load():
    trades = [json.loads(line) for line in (RUN / "trades.jsonl").open(encoding="utf-8")]
    report = json.load((RUN / "report.json").open(encoding="utf-8"))
    tickers = json.load(TICKERS.open(encoding="utf-8"))["data"]["ticker"]
    coef_today = {
        t["symbol"]: float(t.get("takerCoefficient") or 1) for t in tickers
    }
    routes = {}
    for tok in report["tokens"]:
        for r in tok["all_routes"]:
            routes[r["route_id"]] = r
    return trades, report, routes, coef_today


def chain_of(route_id: str) -> str:
    return route_id.split("|")[2].split(":")[0]


def check_trade(t, routes, coef_today):
    """Return a flat dict of recomputed figures and a list of anomalies."""
    a = []
    legs = t["legs"]
    names = [l["leg"] for l in legs]
    key = (t["strategy"], t["side"])
    expected = TOPOLOGY[key]
    core = [n for n in names if n not in EXTRA_LEGS]
    if core != expected:
        a.append(f"legs {core} != expected {expected}")

    usd_in = sum(float(l.get("usd_in", 0.0)) for l in legs)
    usd_out = sum(float(l.get("usd_out", 0.0)) for l in legs)
    drift = sum(float(l.get("usd", 0.0)) for l in legs if l["leg"] == "execution drift")
    drift_bps = sum(float(l.get("bps", 0.0)) for l in legs if l["leg"] == "execution drift")
    impact_bps = sum(float(l.get("bps", 0.0)) for l in legs if l["leg"] == "own impact")
    legs_profit = usd_in - usd_out
    booked = float(t["profit_usd"])
    if abs(legs_profit + drift - booked) > TOL:
        a.append(f"profit {booked:.6f} != legs {legs_profit:.6f} + drift {drift:.6f}")
    if abs(drift - float(t["drift_usd"])) > TOL:
        a.append(f"drift leg {drift} != drift_usd {t['drift_usd']}")
    if drift_bps and abs(t["notional_usd"] * drift_bps / 1e4 - drift) > 0.01 * abs(drift) + 1e-4:
        a.append(f"drift bps {drift_bps} inconsistent with usd {drift}")

    # quantities conserved across the cycle
    by = {l["leg"]: l for l in legs if l["leg"] not in EXTRA_LEGS}
    tok_out = tok_in = None
    if "cex_market_buy_token" in by:
        tok_out = by["cex_market_buy_token"]["token_out"]
    if "dex_buy_token" in by:
        tok_out = by["dex_buy_token"]["token_out"]
    if "cex_market_sell_token" in by:
        tok_in = by["cex_market_sell_token"]["token_in"]
    if "dex_sell_token" in by:
        tok_in = by["dex_sell_token"]["token_in"]
    if tok_out is None or tok_in is None:
        a.append("token quantity missing on a leg")
    elif abs(tok_out - tok_in) > 1e-9 * max(1.0, abs(tok_out)):
        a.append(f"token bought {tok_out} != token sold {tok_in}")
    if t["strategy"] == "triangular":
        if t["side"] == "buy_cex_sell_dex":
            b_out = by.get("dex_sell_token", {}).get("bridge_out")
            b_in = by.get("cex_market_sell_bridge", {}).get("bridge_in")
        else:
            b_out = by.get("cex_market_buy_bridge", {}).get("bridge_out")
            b_in = by.get("dex_buy_token", {}).get("bridge_in")
        if b_out is None or b_in is None:
            a.append("bridge quantity missing on a leg")
        elif abs(b_out - b_in) > 1e-9 * max(1.0, abs(b_out)):
            a.append(f"bridge {b_out} != {b_in}")

    # fees on every CEX leg
    route = routes[t["route_id"]]
    token_rate_run = float(route["cex_taker_fee_bps"]) / 1e4 * KCS
    bridge_rate_run = (float(route["bridge_taker_fee_bps"]) or 10.0) / 1e4 * KCS
    token_rate_today = coef_today.get(route["cex_symbol"], 1.0) * BASE_FEE * KCS
    bridge_rate_today = coef_today.get(route.get("bridge_symbol") or "", 1.0) * BASE_FEE * KCS
    fee_paid = 0.0
    fee_today = 0.0
    fee_flat = 0.0
    for l in legs:
        if "fee_usd" not in l:
            continue
        fee = float(l["fee_usd"])
        if "usd_in" in l:
            gross = float(l["usd_in"]) + fee
            qty_key = "token_in" if "token" in l["leg"] else "bridge_in"
        else:
            gross = float(l["usd_out"]) - fee
            qty_key = "token_out" if "token" in l["leg"] else "bridge_out"
        is_bridge = l["leg"].endswith("_bridge")
        rate_run = bridge_rate_run if is_bridge else token_rate_run
        rate_today = bridge_rate_today if is_bridge else token_rate_today
        if abs(fee - gross * rate_run) > 1e-6 + 1e-6 * gross:
            a.append(
                f"{l['leg']} fee {fee:.6f} != gross {gross:.4f} x {rate_run*1e4:.1f}bps"
            )
        # fee is charged on the walked notional: qty x average price
        if "average_price" in l and qty_key in l:
            walked = float(l[qty_key]) * float(l["average_price"])
            if abs(walked - gross) > 1e-6 + 2e-6 * gross:
                a.append(f"{l['leg']} gross {gross:.6f} != qty x avg {walked:.6f}")
        fee_paid += fee
        fee_today += gross * rate_today
        fee_flat += gross * BASE_FEE * KCS
    cf = t["counterfactual"]
    if abs(fee_paid - cf["cex_fees_paid_usd"]) > 1e-5:
        a.append(f"fees paid {fee_paid:.6f} != counterfactual {cf['cex_fees_paid_usd']}")
    if abs(fee_flat - cf["cex_fees_flat_usd"]) > 1e-5:
        a.append(f"flat fees {fee_flat:.6f} != counterfactual {cf['cex_fees_flat_usd']}")
    conversion = sum(float(l.get("conversion_usd", 0.0)) for l in legs)
    if abs(fee_paid + conversion - t["costs"]["cex_fees_usd"]) > 6e-5:
        a.append(f"cex_fees_usd {t['costs']['cex_fees_usd']} != legs {fee_paid + conversion:.6f}")

    # gas per chain
    chain = chain_of(t["route_id"])
    gas_legs = [l for l in legs if l["leg"] == "gas"]
    gas_booked = 0.0
    if gas_legs:
        for l in gas_legs:
            gas_booked += float(l["usd_out"])
            if l.get("chain") != chain:
                a.append(f"gas chain {l.get('chain')} != route chain {chain}")
    else:
        # two-point buy-DEX folds gas (and, on a USDC-quoted pool, the
        # 1 bp stable conversion) into the dex_buy_token spend with no key
        dl = by.get("dex_buy_token")
        if dl is not None and "usd_out" in dl:
            conv = float(t["notional_usd"]) * 0.0001 if route.get("needs_stable_conversion") else 0.0
            conversion += conv
            gas_booked = float(dl["usd_out"]) - float(dl["quote_in"]) - conv
            if abs(fee_paid + conversion - t["costs"]["cex_fees_usd"]) > 6e-5:
                a.append(f"cex_fees_usd {t['costs']['cex_fees_usd']} != legs+conversion {fee_paid + conversion:.6f}")
            else:
                a[:] = [x for x in a if not x.startswith("cex_fees_usd")]
    if abs(gas_booked - GAS_RUN[chain]) > 1e-6:
        a.append(f"gas {gas_booked} != table {GAS_RUN[chain]} for {chain}")
    if abs(t["costs"]["gas_usd"] - gas_booked) > 6e-5:
        a.append(f"costs.gas_usd {t['costs']['gas_usd']} != gas leg {gas_booked}")
    if abs(float(route["gas_usd"]) - GAS_RUN[chain]) > 1e-9:
        a.append(f"route gas_usd {route['gas_usd']} != table")

    # floor: a taker cycle is only sent when pre-drift profit >= $0.10
    if legs_profit < 0.10 - 1e-9:
        a.append(f"pre-drift profit {legs_profit:.4f} below the $0.10 send floor")
    if 0 < booked < 0.10:
        a.append(f"booked {booked:.4f} inside the (0, 0.10) discard band")

    gas_today = GAS_TODAY[chain]
    row = {
        "token": t["token"],
        "route_id": t["route_id"],
        "strategy": t["strategy"],
        "side": t["side"],
        "timestamp": t["timestamp"],
        "notional_usd": t["notional_usd"],
        "profit_booked": booked,
        "profit_from_legs": round(legs_profit, 6),
        "drift_usd": round(drift, 6),
        "drift_bps": drift_bps,
        "own_impact_bps": impact_bps,
        "usd_in": round(usd_in, 6),
        "usd_out": round(usd_out, 6),
        "cex_fee_paid": round(fee_paid, 6),
        "cex_fee_today_class": round(fee_today, 6),
        "token_class_run": round(float(route["cex_taker_fee_bps"]) / 10),
        "token_class_today": coef_today.get(route["cex_symbol"]),
        "gas_booked": round(gas_booked, 6),
        "gas_today": gas_today,
        "chain": chain,
        "flat_fee_profit_cf": cf["flat_fee_profit_usd"],
        "anomalies": "; ".join(a),
    }
    return row, a


def main() -> int:
    trades, report, routes, coef_today = load()
    rows = []
    anomalies = 0
    for t in trades:
        row, a = check_trade(t, routes, coef_today)
        rows.append(row)
        anomalies += bool(a)

    # --- sums ---------------------------------------------------------
    per_token = defaultdict(lambda: {"n": 0, "profit": 0.0, "legs": 0.0, "drift": 0.0,
                                     "fav_drift": 0.0, "adv_drift": 0.0})
    for r in rows:
        p = per_token[r["token"]]
        p["n"] += 1
        p["profit"] += r["profit_booked"]
        p["legs"] += r["profit_from_legs"]
        p["drift"] += r["drift_usd"]
        if r["drift_usd"] > 0:
            p["fav_drift"] += r["drift_usd"]
        else:
            p["adv_drift"] += r["drift_usd"]
    rep_tok = {t["token"]: t for t in report["tokens"]}
    travel = {t["token"]: sum(x.get("travel_cost_usd", 0.0) for x in t["all_routes"])
              for t in report["tokens"]}
    gross = sum(r["profit_booked"] for r in rows)
    travel_total = sum(travel.values())
    print(f"trades: {len(rows)}   trades with anomalies: {anomalies}")
    print(f"sum profit_usd (booked)      = ${gross:.4f}   report.json total_profit_usd = ${report['total_profit_usd']:.4f}")
    print(f"sum profit from legs (no drift) = ${sum(r['profit_from_legs'] for r in rows):.4f}")
    print(f"sum drift_usd                = ${sum(r['drift_usd'] for r in rows):+.4f}"
          f"  (favourable {sum(r['drift_usd'] for r in rows if r['drift_usd']>0):+.4f},"
          f" adverse {sum(r['drift_usd'] for r in rows if r['drift_usd']<0):+.4f})")
    print(f"travel (report.json routes)  = ${travel_total:.4f}")
    print(f"net = gross - travel         = ${gross - travel_total:.4f}")
    print()
    print(f"{'TOKEN':9}{'N':>4}{'BOOKED':>10}{'REPORT':>10}{'LEGS':>10}{'DRIFT':>9}{'FAV':>8}{'ADV':>8}{'TRAVEL':>9}{'NET':>9}")
    for tok, p in sorted(per_token.items(), key=lambda kv: -kv[1]["profit"]):
        rp = rep_tok[tok]["profit_usd"]
        flag = "" if abs(rp - p["profit"]) < 1e-3 and rep_tok[tok]["trades"] == p["n"] else "  <-- MISMATCH"
        print(f"{tok:9}{p['n']:>4}{p['profit']:>10.4f}{rp:>10.4f}{p['legs']:>10.4f}{p['drift']:>+9.4f}"
              f"{p['fav_drift']:>+8.4f}{p['adv_drift']:>+8.4f}{travel[tok]:>9.4f}{p['profit']-travel[tok]:>9.4f}{flag}")

    # --- trades booked above what their legs imply -------------------
    print()
    over = [r for r in rows if r["profit_booked"] > r["profit_from_legs"] + 1e-9]
    print(f"trades whose booked profit exceeds legs (favourable drift credit): {len(over)}, "
          f"total credit ${sum(r['profit_booked']-r['profit_from_legs'] for r in over):.4f}")
    for r in sorted(over, key=lambda r: -(r["profit_booked"] - r["profit_from_legs"])):
        print(f"  {r['token']:9} {r['side']:17} ts={r['timestamp']:.0f} notional=${r['notional_usd']:.2f} "
              f"legs=${r['profit_from_legs']:.4f} booked=${r['profit_booked']:.4f} drift={r['drift_bps']:+.2f}bps")
    losses = [r for r in rows if r["profit_booked"] < 0]
    print(f"\nlosses booked: {len(losses)}")
    for r in losses:
        print(f"  {r['token']} ts={r['timestamp']:.0f} legs=${r['profit_from_legs']:.4f} drift=${r['drift_usd']:.4f} booked=${r['profit_booked']:.4f}")
    print("\nanomalies:")
    for r in rows:
        if r["anomalies"]:
            print(f"  {r['token']} ts={r['timestamp']:.0f}: {r['anomalies']}")
    if not anomalies:
        print("  none")

    # --- today's rules -----------------------------------------------
    print("\nTODAY'S RULES on the same 174 trades")
    fee_delta = sum(r["cex_fee_today_class"] - r["cex_fee_paid"] for r in rows)
    gas_delta = sum(r["gas_booked"] - r["gas_today"] for r in rows)
    fav_removed = sum(r["drift_usd"] for r in rows if r["drift_usd"] > 0)
    today_a = gross - fee_delta + gas_delta - fav_removed
    print(f"  fee reclass (today's ticker classes): {-fee_delta:+.4f}")
    print(f"  BSC gas 0.15 -> 0.0057:              {gas_delta:+.4f}")
    print(f"  favourable drift removed:             {-fav_removed:+.4f}")
    print(f"  gross under today's fee/gas, adverse-only drift = ${today_a:.4f}; net of ${travel_total:.2f} travel = ${today_a - travel_total:.4f}")
    per_tok_today = defaultdict(float)
    for r in rows:
        per_tok_today[r["token"]] += (r["profit_booked"] - (r["cex_fee_today_class"] - r["cex_fee_paid"])
                                      + (r["gas_booked"] - r["gas_today"]) - max(0.0, r["drift_usd"]))
    for tok, v in sorted(per_tok_today.items(), key=lambda kv: -kv[1]):
        print(f"    {tok:9} ${v:8.4f}  (booked ${per_token[tok]['profit']:.4f}, travel ${travel[tok]:.2f})")

    with (OUT / "ledger_recompute.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    summary = {
        "trades": len(rows),
        "gross_booked": round(gross, 4),
        "gross_from_legs_no_drift": round(sum(r["profit_from_legs"] for r in rows), 4),
        "drift_total": round(sum(r["drift_usd"] for r in rows), 4),
        "favourable_drift": round(fav_removed, 4),
        "travel": round(travel_total, 4),
        "net": round(gross - travel_total, 4),
        "today_fee_delta": round(fee_delta, 4),
        "today_gas_delta": round(gas_delta, 4),
        "today_gross_adverse_only": round(today_a, 4),
        "today_net_adverse_only": round(today_a - travel_total, 4),
        "trades_with_anomalies": anomalies,
        "trades_booked_above_legs": len(over),
    }
    (OUT / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
