"""Per route: what the replay's model promised on a trigger, and what executable
Jupiter quotes said at that moment (jupiter_triggered.py output).

    python audit3/replay/analyse_triggered.py audit3/replay/results/jupiter_triggered.jsonl \
        [--results audit3/replay/results/b1.json] [--out audit3/replay/results/triggered_summary.json]

``exe``: the exchange leg on the book at the trigger, the pool leg at the
executable quote; ``after``: the exchange leg on the book when the quote came
back (the live design's order: swap first, hedge after). Triggers are sampled
at most once per route per 20 s (2 min for routes that stay open), so sums are
over the sampled openings, not a day's profit; the mean per trigger and the
share positive are the measure. The pre-set rule (audit3/NOTES.md, 2026-09-27
~16:45 UTC): a Solana route passes only if its executable profit is positive
over >= 10 triggers.
"""

from __future__ import annotations

import argparse
import collections
import json
import statistics
from pathlib import Path


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("triggers")
    ap.add_argument("--results", default=None, help="batch replay results: marks the routes that passed the gate")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    rows = [json.loads(l) for l in open(args.triggers, encoding="utf-8") if l.strip()]
    gate = set()
    if args.results:
        res = json.loads(Path(args.results).read_text())["routes"]
        gate = {rid for rid, r in res.items() if r["cells"].get("engine", {}).get("pass")}
    by = collections.defaultdict(list)
    for r in rows:
        if r.get("exe_profit") is not None:
            by[r["route"]].append(r)
    t0 = min(r["t"] for r in rows)
    t1 = max(r["t"] for r in rows)
    print(f"{len(rows)} triggers over {(t1 - t0) / 3600:.1f} h, {len(by)} routes with executable quotes")
    out = {}
    lines = []
    for rid, rs in by.items():
        exe = [r["exe_profit"] for r in rs]
        after = [r["exe_profit_hedge_after"] for r in rs if r.get("exe_profit_hedge_after") is not None]
        model = [r["model_profit"] for r in rs]
        rec = {
            "triggers": len(rs), "model_sum": sum(model), "exe_sum": sum(exe),
            "after_sum": sum(after) if after else None,
            "exe_mean": statistics.mean(exe), "exe_median": statistics.median(exe),
            "exe_positive_share": sum(1 for x in exe if x > 0) / len(exe),
            "buy_cex": sum(1 for r in rs if r["direction"] == "buy_cex"),
            "gate_b1": rid in gate,
            "passes_rule": len(rs) >= 10 and sum(exe) > 0,
        }
        out[rid] = rec
        lines.append((rec["gate_b1"], rec["exe_sum"], rid, rec))
    lines.sort(key=lambda x: (not x[0], -x[1]))
    print(f"{'route':44} {'gate b1':7} {'n':>5} {'model $':>9} {'exe $':>9} {'after $':>9} {'mean':>7} {'>0':>5}  rule")
    for g, _, rid, r in lines:
        print(f"{rid[:44]:44} {'yes' if g else '':7} {r['triggers']:5d} {r['model_sum']:9.2f} {r['exe_sum']:9.2f} "
              f"{(r['after_sum'] if r['after_sum'] is not None else float('nan')):9.2f} {r['exe_mean']:7.3f} "
              f"{r['exe_positive_share']:5.0%}  {'PASS' if r['passes_rule'] else 'fail'}")
    if args.out:
        Path(args.out).write_text(json.dumps({"window_h": (t1 - t0) / 3600, "routes": out}, indent=1))


if __name__ == "__main__":
    main()
