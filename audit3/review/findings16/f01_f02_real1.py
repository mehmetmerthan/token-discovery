"""Findings 1 and 2, re-derived from runs/real1 (read only) without the previous audit's code.

F1: the real1 headline "simulated net profit" is the sum of the trades (gross), transfers never taken out.
F2: real1 charged the static gas table; what the same booked trades and transfers cost at measured gas.

Reads: runs/real1/{report.txt,report.json,trades.jsonl}, audit2/engine_run/report.json (gas readings of
2026-09-25, read only), and the real1-era source via `git show 70b9397:...` (read only).
Writes nothing but its stdout.
"""
from __future__ import annotations

import collections
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
RUN = ROOT / "runs" / "real1"


def chain_of(route_id: str) -> str:
    return route_id.split("|")[2].split(":")[0]


def main() -> None:
    text = (RUN / "report.txt").read_text(encoding="utf-8").splitlines()
    report = json.loads((RUN / "report.json").read_text(encoding="utf-8"))
    trades = [json.loads(l) for l in (RUN / "trades.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]

    print("== F1: what the real1 headline sums")
    print("report.txt line 9:", repr(text[8].strip()))
    gross = sum(t["profit_usd"] for t in trades)
    print(f"trades in trades.jsonl: {len(trades)}; sum profit_usd = ${gross:.4f}")
    print(f"report.json total_profit_usd = ${report['total_profit_usd']:.4f}; total_trades = {report['total_trades']}")
    # Every trade's profit from its own legs: sum(usd_in) - sum(usd_out) + drift legs ('usd').
    worst = 0.0
    for t in trades:
        legs = t["legs"]
        value = sum(l.get("usd_in", 0.0) for l in legs) - sum(l.get("usd_out", 0.0) for l in legs)
        value += sum(l.get("usd", 0.0) for l in legs if l.get("leg") == "execution drift")
        worst = max(worst, abs(value - t["profit_usd"]))
    print(f"max |profit_usd - legs| over all trades = {worst:.2e} (trades carry no transfer legs)")
    print("trades with nonzero costs.travel_costs_usd:", sum(1 for t in trades if t["costs"].get("travel_costs_usd", 0) != 0))

    routes = [r for tok in report["tokens"] for r in tok["all_routes"]]
    by_route = collections.defaultdict(float)
    for t in trades:
        by_route[t["route_id"]] += t["profit_usd"]
    mismatch = [(r["route_id"], r["profit_usd"], by_route.get(r["route_id"], 0.0)) for r in routes
                if abs(r["profit_usd"] - by_route.get(r["route_id"], 0.0)) > 1e-3]
    travel = sum(r.get("travel_cost_usd", 0.0) for r in routes)
    print(f"routes in report.json: {len(routes)}; routes whose profit_usd != sum of their trades: {len(mismatch)}")
    print(f"sum route travel_cost_usd = ${travel:.2f}  -> real net = ${gross - travel:.2f}")
    # travel split: withdrawal fees vs deposit gas (route ledger gas minus the gas inside its trades)
    trade_gas_by_route = collections.defaultdict(float)
    for t in trades:
        trade_gas_by_route[t["route_id"]] += t["costs"]["gas_usd"]
    withdrawals = sum(r["costs"]["withdrawal_usd"] + r["costs"]["wrapping_usd"] for r in routes)
    deposit_gas = sum(r["costs"]["gas_usd"] - trade_gas_by_route.get(r["route_id"], 0.0) for r in routes)
    print(f"  withdrawal fees ${withdrawals:.2f} + deposit gas ${deposit_gas:.2f} = ${withdrawals + deposit_gas:.2f}")
    code = subprocess.run(["git", "show", "70b9397:arbsim/report/aggregate.py"], cwd=ROOT,
                          capture_output=True, text=True).stdout.splitlines()
    render = subprocess.run(["git", "show", "70b9397:arbsim/report/render.py"], cwd=ROOT,
                            capture_output=True, text=True).stdout.splitlines()
    print("real1 build (70b9397, last commit before the 09-21 18:00 UTC start):")
    for i, line in enumerate(code, 1):
        if "summary.profit_usd =" in line or "return sum(token.profit_usd" in line:
            print(f"  aggregate.py:{i}: {line.strip()}")
    for i, line in enumerate(render, 1):
        if "simulated net profit" in line or "taken from profit" in line:
            print(f"  render.py:{i}: {line.strip()}")

    print("\n== F2: gas charged in real1 vs measured gas")
    swaps = collections.Counter()
    charged = collections.defaultdict(float)
    for t in trades:
        c = chain_of(t["route_id"])
        # One swap per cycle. (A two-point buy-DEX cycle folds its gas into the
        # dex_buy_token spend rather than a separate "gas" leg, so legs undercount.)
        swaps[c] += 1
        charged[c] += t["costs"]["gas_usd"]
    per_swap_charged = {c: charged[c] / swaps[c] for c in swaps}
    deposits = collections.Counter()
    for r in routes:
        n = (r.get("rotations") or 0) - r["costs"].get("withdrawal_count", 0)
        if n:
            deposits[chain_of(r["route_id"])] += n
    gas_readings = json.loads((ROOT / "audit2/engine_run/report.json").read_text(encoding="utf-8"))[
        "chain_confirmation"]["gas_readings"]
    measured = {c: v["gas_usd"] for c, v in gas_readings.items()}
    import sys  # current fallback table, for a second scenario
    sys.path.insert(0, str(ROOT))
    from arbsim.core.costs import CHAIN_GAS_USD as table_now
    print(f"{'chain':10s} {'swaps':>5s} {'charged$':>9s} {'per swap':>9s} {'deposits':>8s} {'measured 09-25':>14s} {'table now':>9s}")
    for c in sorted(swaps, key=lambda k: -charged[k]):
        print(f"{c:10s} {swaps[c]:5d} {charged[c]:9.2f} {per_swap_charged[c]:9.4f} {deposits.get(c, 0):8d} "
              f"{measured.get(c, float('nan')):14.4f} {table_now.get(c, float('nan')):9.4f}")
    swap_gas_charged = sum(charged.values())
    dep_charged = sum(deposits[c] * per_swap_charged.get(c, 0.0) for c in deposits)
    for label, gas in (("measured 2026-09-25 (engine chain reads)", measured), ("current fallback table", table_now)):
        swap_new = sum(swaps[c] * gas.get(c, per_swap_charged[c]) for c in swaps)
        dep_new_swapgas = sum(deposits[c] * gas.get(c, per_swap_charged.get(c, 0.0)) for c in deposits)
        dep_new_transfer = dep_new_swapgas * 65_000 / 150_000
        g2 = gross + (swap_gas_charged - swap_new)
        print(f"\nscenario: {label}")
        print(f"  swap gas: charged ${swap_gas_charged:.2f} -> ${swap_new:.2f}; gross ${gross:.2f} -> ${g2:.2f}")
        print(f"  deposit gas: charged ${deposit_gas:.2f} (recomputed from counts ${dep_charged:.2f}) -> "
              f"${dep_new_swapgas:.2f} at 150k gas, ${dep_new_transfer:.2f} at 65k (a token transfer)")
        print(f"  net: reported-as-net ${gross:.2f}, true net then ${gross - travel:.2f}; at this gas "
              f"${g2 - withdrawals - dep_new_swapgas:.2f} (150k deposits) / ${g2 - withdrawals - dep_new_transfer:.2f} (65k deposits)")
    print("\nCaveat: static re-pricing of the trades that were booked. Cheaper gas would also have admitted")
    print("cycles the run refused on gas (report: 'too small to carry its own gas 61', 'priced out unprofitable 321')")
    print("and changed rotation timing, so this is not a bound in either direction for a re-run.")


if __name__ == "__main__":
    main()
