"""How much of runs/real1's cost was the assumed gas table, and what the
measured gas would have changed.  Reads only; writes nothing under runs/.

Usage: ./venv/Scripts/python.exe audit2/review/amm-depth-gas/real1_gas_effect.py
"""
from __future__ import annotations

import collections
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from arbsim.core.costs import CHAIN_GAS_USD  # noqa: E402  (the *current* table)

TRADES = ROOT / "runs" / "real1" / "trades.jsonl"

# Gas per swap the run actually charged (the table at the time, from the
# trade records themselves) versus the table on main today, which carries the
# 2026-09-23 chain measurements for ethereum/bsc/arbitrum/base.
rows = [json.loads(line) for line in TRADES.open(encoding="utf-8")]

per_chain = collections.defaultdict(lambda: {"n": 0, "charged": 0.0, "profit": 0.0, "notional": 0.0})
for row in rows:
    chain = row["route_id"].split("|")[2].split(":")[0]
    entry = per_chain[chain]
    entry["n"] += 1
    entry["charged"] += row["costs"]["gas_usd"]
    entry["profit"] += row["profit_usd"]
    entry["notional"] += row["notional_usd"]

total_charged = 0.0
total_measured = 0.0
print(f"{'chain':10} {'trades':>6} {'gas charged':>12} {'per swap':>9} {'table now':>10} {'at table now':>13} {'overcharge':>11}")
for chain, entry in sorted(per_chain.items(), key=lambda kv: -kv[1]["charged"]):
    per_swap = entry["charged"] / entry["n"]
    now = CHAIN_GAS_USD.get(chain, 0.5)
    at_now = now * entry["n"]
    total_charged += entry["charged"]
    total_measured += at_now
    print(f"{chain:10} {entry['n']:6d} {entry['charged']:12.2f} {per_swap:9.4f} {now:10.4f} {at_now:13.2f} {entry['charged'] - at_now:11.2f}")
print(f"{'total':10} {len(rows):6d} {total_charged:12.2f} {'':9} {'':10} {total_measured:13.2f} {total_charged - total_measured:11.2f}")
gross = sum(r["profit_usd"] for r in rows)
print()
print(f"real1 booked gross profit: ${gross:.2f} on {len(rows)} trades")
print(f"gas charged: ${total_charged:.2f}; at the measured table: ${total_measured:.2f}; "
      f"difference ${total_charged - total_measured:.2f} ({(total_charged - total_measured) / gross * 100:.0f}% of gross)")
print(f"gross re-stated at measured gas: ${gross + total_charged - total_measured:.2f}")

# Break-even effect on POP, the only route the project still quotes: gas
# amortised over the median POP notional.
pop = [r for r in rows if r["token"] == "POP"]
notionals = sorted(r["notional_usd"] for r in pop)
median = notionals[len(notionals) // 2]
print()
print(f"POP: {len(pop)} trades, median notional ${median:.2f}")
print(f"  gas in break-even at $0.15:   {0.15 / median * 1e4:.1f} bps")
print(f"  gas in break-even at $0.0057: {0.0057 / median * 1e4:.1f} bps")
print(f"  economic floor (gas / 2%):    ${0.15 / 0.02:.2f} then, ${0.0057 / 0.02:.2f} now")
pop_gas = sum(r["costs"]["gas_usd"] for r in pop)
print(f"  POP gas charged ${pop_gas:.2f} vs ${0.0057 * len(pop):.2f} measured: POP gross ${sum(r['profit_usd'] for r in pop):.2f} -> "
      f"${sum(r['profit_usd'] for r in pop) + pop_gas - 0.0057 * len(pop):.2f}")

# DEX slippage charged by the synthetic model on V3 pools, for scale.
slip = collections.defaultdict(float)
fees = collections.defaultdict(float)
for row in rows:
    slip[row["token"]] += row["costs"]["dex_slippage_usd"]
    fees[row["token"]] += row["costs"]["dex_fees_usd"]
print()
print("DEX slippage charged (synthetic model) and DEX fee, by token:")
for token, value in sorted(slip.items(), key=lambda kv: -kv[1]):
    print(f"  {token:9} slippage ${value:6.2f}  fee ${fees[token]:6.2f}")
print(f"  total DEX slippage ${sum(slip.values()):.2f}")
