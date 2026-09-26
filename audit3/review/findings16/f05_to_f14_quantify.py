"""Dollar effects for findings 5, 6, 9, 10, 11, 13 and 14 from the evidence on disk (read only).

runs/real1 (24 h, real1 build) and audit2/engine_run (2 h, current build).
"""
from __future__ import annotations

import collections
import json
import math
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
RUNS = {"runs/real1": ROOT / "runs/real1", "audit2/engine_run": ROOT / "audit2/engine_run"}


def load(run: Path):
    trades = [json.loads(l) for l in (run / "trades.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    report = json.loads((run / "report.json").read_text(encoding="utf-8"))
    routes = {r["route_id"]: r for tok in report["tokens"] for r in tok["all_routes"]}
    return trades, report, routes


def cex_token_price(t):
    for leg in t["legs"]:
        name = leg.get("leg", "")
        if name.startswith("cex_") and name.endswith("_token") and leg.get("average_price"):
            return leg["average_price"]
    return None


def bridge_price(t):
    for leg in t["legs"]:
        if leg.get("leg", "").endswith("_bridge") and leg.get("average_price"):
            return leg["average_price"]
    return None


def f5(name, trades):
    print(f"\n== F5 mark-to-market of inventory never booked: {name}")
    by_route = collections.defaultdict(list)
    for t in sorted(trades, key=lambda x: x["timestamp"]):
        by_route[t["route_id"]].append(t)
    token_total = bridge_total = gross_total = 0.0
    rows = []
    for rid, ts in by_route.items():
        tri = ts[0]["strategy"] == "triangular"
        token_usd = 500.0 / 3.0 + 250.0 if tri else 500.0   # initial_inventory(): cex_token + dex_token
        bridge_usd = 500.0 / 3.0 + 250.0 if tri else 0.0     # cex_bridge + dex_quote (bridge asset)
        prices = [p for p in (cex_token_price(t) for t in ts) if p]
        bprices = [p for p in (bridge_price(t) for t in ts) if p] if tri else []
        if len(prices) < 1:
            continue
        mtm_token = token_usd * (prices[-1] / prices[0] - 1.0)
        mtm_bridge = bridge_usd * (bprices[-1] / bprices[0] - 1.0) if len(bprices) >= 1 else 0.0
        gross = sum(t["profit_usd"] for t in ts)
        hours = (ts[-1]["timestamp"] - ts[0]["timestamp"]) / 3600.0
        rows.append((ts[0]["token"], "tri" if tri else "2pt", hours, mtm_token, mtm_bridge, gross))
        token_total += mtm_token
        bridge_total += mtm_bridge
        gross_total += gross
    for token, kind, hours, mt, mb, g in sorted(rows, key=lambda r: -abs(r[3])):
        print(f"  {token:9s} {kind} {hours:5.1f} h  token MTM {mt:+9.2f}  bridge MTM {mb:+7.2f}  booked gross {g:+7.2f}")
    print(f"  total over traded routes: token {token_total:+.2f}, bridge {bridge_total:+.2f}, booked gross {gross_total:+.2f}")
    print("  (first-to-last fill; the inventory is held from the run start, so the true holding period is longer)")


def f6(name, trades, routes):
    print(f"\n== F6 own impact forgotten on a same-direction move: {name}")
    rec = sum(r.get("own_impact_reconciled", 0) for r in routes.values())
    exp = sum(r.get("own_impact_expired", 0) for r in routes.values())
    charged = sum(t["counterfactual"].get("own_impact_cost_usd", 0.0) for t in trades)
    legs = sum(1 for t in trades for l in t["legs"] if l.get("leg") == "own impact")
    print(f"  trades {len(trades)}, own-impact legs {legs}, charged ${charged:.2f}; reconciled {rec}, expired {exp}")
    half = 2_000.0
    by_route = collections.defaultdict(list)
    for t in sorted(trades, key=lambda x: x["timestamp"]):
        by_route[t["route_id"]].append(t)
    extra = 0.0
    affected = 0
    for rid, ts in by_route.items():
        for j, tj in enumerate(ts):
            side_j = "sell" if tj["side"] in ("buy_cex_sell_dex", "bid") else "buy"
            residual = 0.0
            for ti in ts[:j]:
                side_i = "sell" if ti["side"] in ("buy_cex_sell_dex", "bid") else "buy"
                if side_i != side_j:
                    continue
                dt = tj["timestamp"] - ti["timestamp"]
                if dt > 10 * half:
                    continue
                slip = next((l.get("slippage_bps", 0.0) for l in ti["legs"] if l.get("leg", "").startswith("dex_")), 0.0)
                residual += 2.0 * slip * 0.5 ** (dt / half)  # CPMM: spot moves ~2x the average slippage
            cost = residual * tj["notional_usd"] / 1e4 - tj["counterfactual"].get("own_impact_cost_usd", 0.0)
            if cost > 0:
                extra += cost
                affected += 1
    print(f"  upper bound if no swap were ever reconciled (decay only, same-direction trades): "
          f"+${extra:.2f} of cost on {affected} trades")


def f9(name, routes):
    stale = sum(r.get("rejected_stale_repeat", 0) for r in routes.values())
    top = sorted(((r.get("rejected_stale_repeat", 0), r["token"], r.get("trades", 0)) for r in routes.values()),
                 reverse=True)[:5]
    print(f"\n== F9 stale-repeat refusals (screen and evaluate mixed, not split by the report): {name}: {stale}")
    print("  top routes (refusals, token, trades):", top)


def implied_gross_bps(t):
    cost = t["costs"]["total_usd"] / t["notional_usd"] * 1e4 if t["notional_usd"] > 0 else 0.0
    return t["realised_spread_bps"] + cost


def f10(name, trades, routes):
    print(f"\n== F10 believability ceiling lifted by an implausible screen reading / thin favourable draws: {name}")
    flagged = []
    for t in trades:
        r = routes.get(t["route_id"])
        if not r or not r.get("rejected_implausible_edge"):
            continue
        g = r["edge_max_bps"] / 1e4
        ceiling = (g / (1 - g) * 1e4) if t["side"] == "buy_cex_sell_dex" and g < 1 else r["edge_max_bps"]
        if implied_gross_bps(t) > ceiling + 0.01:
            flagged.append((t["token"], round(implied_gross_bps(t), 1), round(ceiling, 1), t["profit_usd"]))
    routes_polluted = [(r["token"], r["rejected_implausible_edge"], r["edge_max_bps"], r.get("trades", 0))
                       for r in routes.values() if r.get("rejected_implausible_edge")]
    print(f"  routes with an implausible screen reading: {routes_polluted}")
    print(f"  trades whose implied gap exceeds the route's plausible max (admitted only by the lifted ceiling): "
          f"{len(flagged)}, ${sum(f[3] for f in flagged):.2f} {flagged[:5]}")
    fav = [l["usd"] for t in trades for l in t["legs"] if l.get("leg") == "execution drift" and l.get("usd", 0) > 0]
    print(f"  favourable drift legs: {len(fav)}, ${sum(fav):.2f}")


def f11(name, routes):
    dep = collections.Counter()
    for r in routes.values():
        n = (r.get("rotations") or 0) - r["costs"].get("withdrawal_count", 0)
        if n:
            dep[r["route_id"].split("|")[2].split(":")[0]] += n
    trade_gas = collections.defaultdict(float)
    return dep


def main():
    data = {k: load(v) for k, v in RUNS.items()}
    for name, (trades, report, routes) in data.items():
        f5(name, trades)
    for name, (trades, report, routes) in data.items():
        f6(name, trades, routes)
    for name, (trades, report, routes) in data.items():
        f9(name, routes)
    for name, (trades, report, routes) in data.items():
        f10(name, trades, routes)

    print("\n== F11 deposit gas at swap gas (150k) instead of a transfer (~65k)")
    for name, (trades, report, routes) in data.items():
        trade_gas = collections.defaultdict(float)
        for t in trades:
            trade_gas[t["route_id"]] += t["costs"]["gas_usd"]
        deposit_gas = sum(r["costs"]["gas_usd"] - trade_gas.get(rid, 0.0) for rid, r in routes.items())
        deposits = sum((r.get("rotations") or 0) - r["costs"].get("withdrawal_count", 0) for r in routes.values())
        print(f"  {name}: {deposits} deposits, deposit gas ${deposit_gas:.2f}; at 65k gas ${deposit_gas * 65 / 150:.2f} "
              f"(over-charge ${deposit_gas * 85 / 150:.2f}); at 21k (native coin) ${deposit_gas * 21 / 150:.2f}")
    print("  now: BSC $0.0058 a swap -> $0.0033 over-charged per deposit")

    print("\n== F13 KuCoin withdrawFeeRate (saved /api/v3/currencies snapshot, 2026-09-25)")
    snap = json.loads((ROOT / "audit2/review/inventory-transfers/kucoin_currencies_snapshot.json").read_text(encoding="utf-8"))
    rates = [(c["currency"], ch["chainId"], float(ch.get("withdrawFeeRate") or 0), float(ch.get("withdrawalMinFee") or 0),
              ch.get("isWithdrawEnabled")) for c in snap for ch in (c.get("chains") or [])
             if float(ch.get("withdrawFeeRate") or 0) > 0]
    print(f"  chain entries with a nonzero rate: {len(rates)} of {sum(len(c.get('chains') or []) for c in snap)}")
    for cur, chain, rate, minfee, enabled in rates:
        extra_add = rate * 250.0
        extra_max = max(0.0, rate * 250.0 - minfee)
        print(f"    {cur:7s} {chain:5s} rate {rate:.4f} min fee {minfee:>10g} withdraw {enabled}: on a $250 rotation "
              f"+${extra_add:.2f} if additive, +${extra_max:.2f} if max(min, rate x amount)")

    print("\n== F14 evidence directories: trades.jsonl lines vs report.json total_trades")
    for run in sorted((ROOT / "runs").iterdir()) + [ROOT / "audit2/engine_run"]:
        tj, rj = run / "trades.jsonl", run / "report.json"
        if not (tj.exists() and rj.exists()):
            continue
        lines = sum(1 for l in tj.read_text(encoding="utf-8").splitlines() if l.strip())
        try:
            total = json.loads(rj.read_text(encoding="utf-8")).get("total_trades")
        except Exception as exc:  # noqa: BLE001
            total = f"unreadable ({exc.__class__.__name__})"
        flag = "" if lines == total else "   <-- MISMATCH"
        print(f"  {run.relative_to(ROOT)}: {lines} lines, report {total}{flag}")


if __name__ == "__main__":
    main()
