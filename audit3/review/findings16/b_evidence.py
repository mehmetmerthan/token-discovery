"""Evidence on disk for the Task B defects (read only): runs/real1, audit2/engine_run, saved KuCoin snapshots."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from arbsim.core.costs import CHAIN_GAS_USD  # noqa: E402

RUNS = ("runs/real1", "audit2/engine_run")
READABLE = {("pancakeswap", ("v3",)), ("uniswap", ("v3",)), ("uniswap", ("v2",)), ("pancakeswap", ("v2",))}


def routes_of(run):
    report = json.loads((ROOT / run / "report.json").read_text(encoding="utf-8"))
    return report, [(tok, r) for tok in report["tokens"] for r in tok["all_routes"]]


def main():
    print("== B5: tokens the verdict lists as 'EXCLUDED: pool cannot be read on chain' whose pools are readable")
    for run in RUNS:
        report, rows = routes_of(run)
        listed, readable = 0, []
        for tok in report["tokens"]:
            routes = tok["all_routes"]
            tradeable = any(r["ticks"] <= 0 or r["chain_confirmed_cycles"] > 0 or r["trades"] > 0 for r in routes)
            if tradeable or tok["edge_p90_bps"] <= 0:
                continue
            for r in routes:
                listed += 1
                key = (r["pool"]["dex"], tuple(r["pool"]["labels"]))
                if key in READABLE:
                    readable.append(f"{tok['token']}({r['pool']['chain']} {r['pool']['dex']} {'/'.join(r['pool']['labels'])})")
        print(f"  {run}: {listed} routes under the EXCLUDED line; engine-unreadable count "
              f"{report['chain_confirmation'].get('routes_with_unreadable_pools')}; readable pool families among them: "
              f"{len(readable)}: {', '.join(readable)}")

    print("\n== B11: CAP$ (capacity_usd) above the router-measured ceiling (max_notional_usd)")
    for run in RUNS:
        _, rows = routes_of(run)
        for tok, r in rows:
            if r.get("max_notional_usd") is not None and r["capacity_usd"] > r["max_notional_usd"] + 0.01:
                print(f"  {run}: {r['route_id'][:50]} max_notional ${r['max_notional_usd']:.0f}, CAP$ ${r['capacity_usd']:.0f}")

    print("\n== B12: two 'travel' fields per route in report.json disagree (deposit gas sits in costs.gas_usd)")
    for run in RUNS:
        _, rows = routes_of(run)
        for tok, r in rows:
            if r.get("travel_cost_usd", 0) > 0 and abs(r["travel_cost_usd"] - r["costs"]["travel_costs_usd"]) > 0.001:
                print(f"  {run}: {r['route_id'][:44]} travel_cost_usd ${r['travel_cost_usd']:.2f} vs "
                      f"costs.travel_costs_usd ${r['costs']['travel_costs_usd']:.2f} (costs.gas_usd ${r['costs']['gas_usd']:.2f})")

    print("\n== B4: routes whose quote is a liquid-staking token mapped to ETH")
    for run in RUNS:
        _, rows = routes_of(run)
        for tok, r in rows:
            quote = r["pool"]["pair"].split("/")[1].upper()
            if quote in ("WSTETH", "WEETH", "CBBTC", "WBTC"):
                print(f"  {run}: {r['route_id'][:52]} pair {r['pool']['pair']} bridge {r['bridge_symbol']} "
                      f"reference mismatches {r['rejected_reference_mismatch']} of {r['ticks']} ticks, trades {r['trades']}")

    print("\n== B8 (info): non-USDT stable quotes: charged 1 bp conversion at par; KuCoin market (saved 09-25 tickers)")
    snap = json.loads((ROOT / "audit2/review/trade-ledger/allTickers_2026-09-25.json").read_text(encoding="utf-8"))
    by = {t["symbol"]: t for t in snap["data"]["ticker"]}
    for sym in ("USDC-USDT", "USD1-USDT", "USDE-USDT", "PYUSD-USDT", "TUSD-USDT", "USDD-USDT"):
        t = by.get(sym)
        if not t:
            continue
        bid, ask = float(t["buy"]), float(t["sell"])
        fee = float(t["takerFeeRate"]) * float(t["takerCoefficient"]) * 0.8 * 1e4
        print(f"  {sym:10s} mid {0.5 * (bid + ask):.5f} (par error {(0.5 * (bid + ask) - 1) * 1e4:+.1f} bps), "
              f"half-spread {(ask - bid) / (ask + bid) * 1e4:.1f} bps, taker fee with KCS {fee:.0f} bps vs 1 bp charged")
    for run in RUNS:
        _, rows = routes_of(run)
        traded = [(r["route_id"], r["trades"]) for tok, r in rows if r.get("needs_stable_conversion") and r["trades"]]
        print(f"  {run}: stable-converted routes that traded: {traded}")

    print("\n== B9 (info): the fallback gas table vs the 2026-09-25 chain readings (audit2/engine_run)")
    readings = json.loads((ROOT / "audit2/engine_run/report.json").read_text(encoding="utf-8"))["chain_confirmation"]["gas_readings"]
    for chain, reading in sorted(readings.items()):
        table = CHAIN_GAS_USD.get(chain)
        print(f"  {chain:10s} chain ${reading['gas_usd']:.4f} ({reading['gas_price_gwei']} gwei) vs table ${table:.4f} "
              f"-> table is x{table / reading['gas_usd']:.2f}")


if __name__ == "__main__":
    main()
