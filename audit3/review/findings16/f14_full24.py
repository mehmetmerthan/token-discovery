"""F14 correction: runs/full24's trades.jsonl and report.json do not reconcile (read only).

The run was killed after its last interim snapshot (cycle 9,582), so report.json/report.txt/trades.csv
describe the snapshot while trades.jsonl kept growing to cycle 10,088; run.lock was never removed.
"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
RUN = ROOT / "runs" / "full24"

trades = [json.loads(l) for l in (RUN / "trades.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
ticks = [json.loads(l) for l in (RUN / "ticks.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
report = json.loads((RUN / "report.json").read_text(encoding="utf-8"))
csv_rows = len((RUN / "trades.csv").read_text(encoding="utf-8").splitlines()) - 1
cut = next(t["timestamp"] for t in ticks if t["index"] == report["ticks"] - 1)
upto = [t for t in trades if t["timestamp"] <= cut + 0.5]
print(f"report.json: {report['total_trades']} trades, ${report['total_profit_usd']:.2f}, {report['ticks']} ticks, "
      f"generated {report['generated_at']}")
print(f"trades.jsonl: {len(trades)} trades, ${sum(t['profit_usd'] for t in trades):.2f}; ticks.jsonl last index "
      f"{ticks[-1]['index']}; trades.csv rows {csv_rows}")
print(f"trades.jsonl up to the snapshot tick: {len(upto)} trades, ${sum(t['profit_usd'] for t in upto):.2f}; after it: "
      f"{len(trades) - len(upto)} trades, ${sum(t['profit_usd'] for t in trades) - sum(t['profit_usd'] for t in upto):.2f}")
print(f"run.lock still present: {(RUN / 'run.lock').exists()} -> {(RUN / 'run.lock').read_text().strip()}")
