"""Summaries of audit4 replay results (one or more recordings).

    venv/Scripts/python.exe audit4/analysis/summarize.py audit4/results/b2_full_v1.json [...] \
        [--variants REAL,LOOSE,...] [--top 30] [--out report.md]

For each recording and variant: routes that traded, system total over every
route that traded (net of transfers), positive/negative split, KuCoin vs other
exchanges, and a total with at most one route per exchange book (routes on one
book compete for the same orders; the one with most trades is kept). Then the
ablation table (each one-change variant against REAL), then per-route rows.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path


def money(x: float) -> str:
    s = f"{abs(x):,.2f}"
    return f"-${s}" if x < 0 else f"${s}"


def load(path):
    d = json.loads(Path(path).read_text(encoding="utf-8"))
    return d


def cell(r, v):
    c = (r.get("cells") or {}).get(v)
    if not c or "error" in c:
        return None
    return c


def totals(routes, v, dedup=False):
    items = []
    for rid, r in routes.items():
        c = cell(r, v)
        if c and c["trades"] > 0:
            items.append((rid, r, c))
    if dedup:
        best = {}
        for rid, r, c in items:
            k = (r["venue"], r["symbol"])
            if k not in best or c["trades"] > best[k][2]["trades"]:
                best[k] = (rid, r, c)
        items = list(best.values())
    out = {"routes": len(items), "net": 0.0, "pos_n": 0, "pos": 0.0, "neg_n": 0, "neg": 0.0,
           "trades": 0, "notional": 0.0, "kucoin_n": 0, "kucoin": 0.0, "other_n": 0, "other": 0.0,
           "gate_n": 0, "gate_net": 0.0, "transfer_cost": 0.0}
    for rid, r, c in items:
        n = c["net"]
        out["net"] += n
        out["trades"] += c["trades"]
        out["notional"] += c["notional"]
        out["transfer_cost"] += c["transfer_cost"]
        if n > 0:
            out["pos_n"] += 1
            out["pos"] += n
        else:
            out["neg_n"] += 1
            out["neg"] += n
        if r["venue"] == "kucoin":
            out["kucoin_n"] += 1
            out["kucoin"] += n
        else:
            out["other_n"] += 1
            out["other"] += n
        if c.get("gate"):
            out["gate_n"] += 1
            out["gate_net"] += n
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="+")
    ap.add_argument("--variants", default=None)
    ap.add_argument("--top", type=int, default=25)
    ap.add_argument("--route-variants", default="REAL,X_cex_first,LOOSE,LOOSE_cex_first,X_instant,ENGINE_LIKE")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    lines = []
    p = lines.append
    for f in a.files:
        d = load(f)
        routes = {k: v for k, v in d["routes"].items() if "cells" in v}
        errs = {k: v.get("error") for k, v in d["routes"].items() if "cells" not in v}
        hours = [r["cells"]["REAL"]["hours"] for r in routes.values() if cell(r, "REAL")]
        hmax = max(hours) if hours else 0.0
        variants = a.variants.split(",") if a.variants else list(d["variants"])
        p(f"# {f}\n")
        p(f"recording {d['recording']}; {len(routes)} routes replayed ({len(errs)} not: "
          f"{dict((e, sum(1 for x in errs.values() if x == e)) for e in set(errs.values()))}); window up to {hmax:.1f} h\n")
        p("| variant | routes traded | trades | notional | net (all traded routes) | positive routes | negative routes | KuCoin | other exchanges | one route per book | gate passes (net) |")
        p("|---|---|---|---|---|---|---|---|---|---|---|")
        base = totals(routes, "REAL")
        for v in variants:
            t = totals(routes, v)
            dd = totals(routes, v, dedup=True)
            p(f"| {v} | {t['routes']} | {t['trades']:,} | {money(t['notional'])} | {money(t['net'])} | "
              f"{t['pos_n']} {money(t['pos'])} | {t['neg_n']} {money(t['neg'])} | {t['kucoin_n']} {money(t['kucoin'])} | "
              f"{t['other_n']} {money(t['other'])} | {dd['routes']} {money(dd['net'])} | {t['gate_n']} ({money(t['gate_net'])}) |")
        p("")
        # per-route table for the reference variants
        rv = [v for v in a.route_variants.split(",") if v in d["variants"]]
        ranked = sorted(routes.items(), key=lambda kv: -max(((cell(kv[1], v) or {}).get("net", -1e9) for v in rv),
                                                             default=-1e9))
        p(f"## Routes, best {a.top} by the best of {', '.join(rv)}\n")
        p("| route | venue | chain | " + " | ".join(f"{v}: trades / net" for v in rv) + " | REAL: decided, still6, gate, unfilled, reverted, best 10 min | tax |")
        p("|" + "---|" * (4 + len(rv)) + "---|")
        for rid, r in ranked[: a.top]:
            cols = []
            for v in rv:
                c = cell(r, v)
                cols.append(f"{c['trades']} / {money(c['net'])}" if c else "-")
            c = cell(r, "REAL") or {}
            extra = (f"{money(c.get('decided', 0.0))}, {c.get('still6') if c.get('still6') is None else round(c['still6'], 2)}, "
                     f"{c.get('gate')}, {c.get('unfilled_trades')}, {c.get('reverted')}, {money(c.get('best10', 0.0))}")
            p(f"| {rid[:60]} | {r['venue']} | {r['chain']} | " + " | ".join(cols) + f" | {extra} | {r.get('tax')} |")
        p("")
    text = "\n".join(lines)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")
    sys.stdout.write(text + "\n")


if __name__ == "__main__":
    main()
