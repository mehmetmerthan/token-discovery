"""C1 decomposition from runs/real1/report.json (read only).

gross = sum of trade profit_usd; transfers = route-level travel_cost_usd =
withdrawal fees (costs.withdrawal_usd) + deposit gas (costs.gas_usd minus
the gas inside the trades); sent takers vs booked trades.
"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
d = json.load(open(ROOT / "runs/real1/report.json"))
trades = [json.loads(l) for l in open(ROOT / "runs/real1/trades.jsonl")]
routes = [r for t in d["tokens"] for r in t["all_routes"]]
S = lambda k: sum(r.get(k, 0) or 0 for r in routes)
C = lambda k: sum(r["costs"].get(k, 0) for r in routes)

gross = sum(t["profit_usd"] for t in trades)
trade_gas = sum(t["costs"]["gas_usd"] for t in trades)
route_gas = C("gas_usd")
withdrawals = C("withdrawal_usd") + C("wrapping_usd")
travel = S("travel_cost_usd")
deposit_gas = route_gas - trade_gas
print(f"headline in report.txt: 'simulated net profit ${d['total_profit_usd']:.4f}'")
print(f"sum of trade profit_usd (gross)      ${gross:.2f} on {len(trades)} trades")
print(f"route travel_cost_usd (transfers)    ${travel:.2f} over {S('rotations')} rotations")
print(f"  = withdrawal fees ${withdrawals:.2f} ({C('withdrawal_count')} withdrawals)"
      f" + deposit gas ${deposit_gas:.2f} ({S('rotations') - C('withdrawal_count')} deposits)"
      f"  check: {withdrawals + deposit_gas:.2f}")
print(f"net = gross - transfers              ${gross - travel:.2f}")
print(f"taker_executions {S('taker_executions')} vs booked trades {S('trades')}: "
      f"{S('taker_executions') - S('trades')} sent cycles never booked")
print(f"drifted_trades {S('drifted_trades')} vs drift legs in ledger "
      f"{sum(1 for t in trades for l in t['legs'] if l['leg'] == 'execution drift')}; "
      f"drift cost ${S('drift_cost_usd'):.2f} vs ledger adverse "
      f"${-sum(l['usd'] for t in trades for l in t['legs'] if l['leg'] == 'execution drift' and l['usd'] < 0):.2f}")
print(f"impacted_trades {S('impacted_trades')} vs own-impact legs "
      f"{sum(1 for t in trades for l in t['legs'] if l['leg'] == 'own impact')}")
# deposits at today's gas: BSC 0.0057, avalanche 0.0008, ethereum 0.60
old = {"bsc": 0.15, "avalanche": 0.05, "ethereum": 2.5, "arbitrum": 0.05, "base": 0.02}
new = {"bsc": 0.0057, "avalanche": 0.0008, "ethereum": 0.60, "arbitrum": 0.031, "base": 0.023}
dep_today = 0.0
for t in d["tokens"]:
    for r in t["all_routes"]:
        chain = r["route_id"].split("|")[2].split(":")[0]
        n_dep = (r.get("rotations", 0) or 0) - r["costs"].get("withdrawal_count", 0)
        if n_dep > 0:
            dep_today += n_dep * new[chain]
print(f"deposit gas at today's gas          ${dep_today:.2f}; transfers today ~${withdrawals + dep_today:.2f}")
