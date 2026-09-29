"""Realism table for selected routes of one recording's replay: what a real bot
could plausibly capture.

    venv/Scripts/python.exe audit4/analysis/realism.py audit4/results/b2_full_v3.json \
        --turnover audit4/data/turnover_b2.json [--variant REAL] [--min-net 0] [--out file.md]

Per route with a positive net in the variant: trades, net, share of the day's
net made in the best 10 minutes, hedges left unfilled, swaps reverted, the
replay's traded notional as a share of the whole exchange market's turnover in
that coin over the window (public 1-minute candles), token inventory
mark-to-market range, closability class, transfer status, and the other routes
sharing its exchange book or its pool.
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path


def money(x):
    s = f"{abs(x):,.2f}"
    return f"-${s}" if x < 0 else f"${s}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("result")
    ap.add_argument("--turnover", default=None)
    ap.add_argument("--variant", default="REAL")
    ap.add_argument("--min-net", type=float, default=0.0)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    d = json.loads(Path(a.result).read_text(encoding="utf-8"))["routes"]
    cl = {}
    cp = Path(a.result + ".closability.json")
    if cp.exists():
        cl = json.loads(cp.read_text(encoding="utf-8"))
    tv = {}
    if a.turnover and Path(a.turnover).exists():
        tv = json.loads(Path(a.turnover).read_text(encoding="utf-8"))["markets"]
    by_book = defaultdict(list)
    by_pool = defaultdict(list)
    for rid, r in d.items():
        if "cells" not in r:
            continue
        by_book[(r["venue"], r["symbol"])].append(rid)
        by_pool[(r["chain"], (r.get("pool") or "").lower())].append(rid)
    rows = []
    for rid, r in d.items():
        c = (r.get("cells") or {}).get(a.variant)
        if not c or "error" in c or c["trades"] == 0 or c["net"] <= a.min_net:
            continue
        t = tv.get(f"{r['venue']}|{r['symbol']}")
        share = (c["notional"] / t["quote_volume"]) if t and t.get("quote_volume") else None
        k = cl.get(rid, {})
        shared = sorted(set(by_book[(r["venue"], r["symbol"])] + by_pool[(r["chain"], (r.get("pool") or "").lower())])
                        - {rid})
        rows.append({
            "route": rid, "venue": r["venue"], "chain": r["chain"], "trades": c["trades"], "net": c["net"],
            "decided": c["decided"], "best10": c["best10"] / c["net"] if c["net"] > 0 else None,
            "unfilled": c["unfilled_trades"], "reverted": c["reverted"], "turnover_share": share,
            "venue_turnover": t["quote_volume"] if t else None, "notional": c["notional"],
            "mtm": c.get("mtm"), "classes": k.get("classes"), "transfers": k.get("transfers"),
            "shared": shared, "hours": c["hours"],
        })
    rows.sort(key=lambda x: -x["net"])
    out = [f"# Realism, {a.result}, variant {a.variant}\n",
           "| route | trades | net | best 10 min | unfilled / reverted | notional / venue turnover | token MTM lo..hi | class | transfers (dep, wd) | shares book/pool with |",
           "|---|---|---|---|---|---|---|---|---|---|"]
    for x in rows:
        sh = "-" if x["turnover_share"] is None else f"{100 * x['turnover_share']:.1f}% of {money(x['venue_turnover'])}"
        mt = "-" if not x["mtm"] else f"{money(x['mtm'][0])}..{money(x['mtm'][1])}"
        b10 = "-" if x["best10"] is None else f"{100 * x['best10']:.0f}%"
        out.append(f"| {x['route'][:55]} | {x['trades']} | {money(x['net'])} | {b10} | {x['unfilled']} / {x['reverted']} | "
                   f"{sh} | {mt} | {','.join(x['classes'] or [])} | {x['transfers']} | {len(x['shared'])} |")
    text = "\n".join(out)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")
        Path(a.out).with_suffix(".json").write_text(json.dumps(rows, indent=0), encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
