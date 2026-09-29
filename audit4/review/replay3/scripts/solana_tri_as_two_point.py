"""Solana routes whose id says |triangular| but whose rows say two_point
(bridge 1.0, bridge fee 0): replay3 as run_batch runs them (triangular, bridge
fee 0 -> 10 bps, 1 bp bridge half spread, 5 buckets) vs as recorded (two-point).
venv/Scripts/python.exe audit4/review/replay3/scripts/solana_tri_as_two_point.py"""
import json, sys
from dataclasses import replace
from pathlib import Path
ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "audit3/replay"))
import replay3 as R  # noqa: E402
from run_replay import CELLS, safe_name  # noqa: E402
b = json.loads((ROOT / "audit3/replay/results/b1.json").read_text())["routes"]
tot = {"tri": 0.0, "two": 0.0}
for rid, r in b.items():
    if r["chain"] != "solana" or "|triangular|" not in rid or not r["cells"].get("engine", {}).get("trades"):
        continue
    rows = R.load(ROOT / "audit3/recordings/b1/rows" / f"{safe_name(rid)}.jsonl")[rid]
    xb, xs = r.get("dex_extra_buy_bps") or 0.0, r.get("dex_extra_sell_bps") or 0.0
    c = replace(CELLS["live_ioc_inv1000"], tax_buy=r["tax_buy"] + xb / 1e4, tax_sell=r["tax_sell"] + xs / 1e4)
    ev = None
    evf = ROOT / "audit3/recordings/b1/events" / f"{safe_name(r['symbol'])}.jsonl"
    if evf.exists():
        ev = R.load_events(evf).get(r["symbol"])
    a = R.replay(rows, True, c, events=ev)
    t = R.replay(rows, False, c, events=ev)
    tot["tri"] += a["net"]
    tot["two"] += t["net"]
    print(f"{rid[:58]:58} as triangular net ${a['net']:7.2f} ({a['trades']} tr) | as recorded (two-point) ${t['net']:7.2f} ({t['trades']} tr)")
print({k: round(v, 2) for k, v in tot.items()})
