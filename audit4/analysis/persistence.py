"""Day-to-day persistence and the pre-registered out-of-sample rules (audit4/NOTES.md,
'PRE-REGISTERED EVALUATION RULES FOR THE WEEK').

    venv/Scripts/python.exe audit4/analysis/persistence.py \
        sun=audit4/results/b1_full_v3.json mon=audit4/results/b2_full_v3.json day1=... \
        [--variants REAL,colo,...] [--first-eval day1] [--out audit4/analysis/persistence.md]

Each results file may have <file>.closability.json beside it (audit4/analysis/closability.py);
a route classed standing, venue_off or pool_off in a recording is 'not closable' there.
Per variant:
* per recording: all traded routes; not closable; closable; closable with one route per exchange
  book and per pool (the route with most trades kept);
* rules, each evaluated on recording d using only recordings before d:
    prev_day     closable net > 0 on the previous recording;
    cumulative   pooled closable net > 0 over all previous recordings;
    cumulative2  as cumulative, and traded (closable) on >= 2 previous recordings;
    top20        the 20 highest pooled closable net per previous recording traded;
  reported per recording from --first-eval on, and summed;
* the route table: net per recording ('.' = no trade, 'x' = not closable), pooled closable net,
  recordings traded / positive.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

BAD = {"standing", "venue_off", "pool_off"}


def money(x: float) -> str:
    s = f"{abs(x):,.2f}"
    return f"-${s}" if x < 0 else f"${s}"


def dedup(items, routes):
    """items: list of (rid, cell). Keep one route per exchange book and per pool (most trades)."""
    items = sorted(items, key=lambda x: -x[1]["trades"])
    books, pools, out = set(), set(), []
    for rid, c in items:
        r = routes[rid]
        b = (r["venue"], r["symbol"])
        p = (r["chain"], (r.get("pool") or "").lower())
        if b in books or p in pools:
            continue
        books.add(b)
        pools.add(p)
        out.append((rid, c))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("recs", nargs="+", help="label=path")
    ap.add_argument("--variants", default="REAL,colo,fee_half,inv_2000,transfer_fast,rem_patient,depth_inrange,"
                                         "mev_worst,X_instant,ENGINE_LIKE,LOOSE,X_cex_first")
    ap.add_argument("--first-eval", default=None, help="first label the rules are scored on (default: the 2nd)")
    ap.add_argument("--top", type=int, default=40)
    ap.add_argument("--out", default=None)
    ap.add_argument("--json", default=None)
    a = ap.parse_args()
    labels, docs, cls = [], [], []
    for spec in a.recs:
        lab, path = spec.split("=", 1)
        labels.append(lab)
        docs.append(json.loads(Path(path).read_text(encoding="utf-8"))["routes"])
        cp = Path(path + ".closability.json")
        cls.append(json.loads(cp.read_text(encoding="utf-8")) if cp.exists() else {})
    first = labels.index(a.first_eval) if a.first_eval else 1
    lines = []
    p = lines.append
    hours = []
    for d in docs:
        hs = [r["cells"]["REAL"]["hours"] for r in d.values() if "cells" in r and "hours" in r["cells"].get("REAL", {})]
        hours.append(max(hs) if hs else 0.0)
    p("# Persistence across recordings\n")
    p("Recordings: " + ", ".join(f"{l} ({h:.1f} h)" for l, h in zip(labels, hours)) + "\n")
    summary = {}
    for v in a.variants.split(","):
        net = defaultdict(dict)       # rid -> label -> closable net
        notc = defaultdict(set)       # rid -> labels where not closable
        meta = {}
        per = []
        for lab, d, cl in zip(labels, docs, cls):
            allt, bad, good = [], [], []
            for rid, r in d.items():
                c = (r.get("cells") or {}).get(v)
                if not c or "error" in c or c["trades"] == 0:
                    continue
                meta[rid] = r
                allt.append((rid, c))
                if set((cl.get(rid) or {}).get("classes") or []) & BAD:
                    bad.append((rid, c))
                    notc[rid].add(lab)
                else:
                    good.append((rid, c))
                    net[rid][lab] = c["net"]
            dd = dedup(good, d)
            per.append((lab, allt, bad, good, dd))
        p(f"## {v}\n")
        p("| recording | all traded routes | not closable | closable | closable, one per book and pool | closable KuCoin | closable other exchanges |")
        p("|---|---|---|---|---|---|---|")
        for lab, allt, bad, good, dd in per:
            s = lambda xs: sum(c["net"] for _, c in xs)  # noqa: E731
            ku = [(r, c) for r, c in good if meta[r]["venue"] == "kucoin"]
            ot = [(r, c) for r, c in good if meta[r]["venue"] != "kucoin"]
            p(f"| {lab} | {len(allt)} {money(s(allt))} | {len(bad)} {money(s(bad))} | {len(good)} {money(s(good))} | "
              f"{len(dd)} {money(s(dd))} | {len(ku)} {money(s(ku))} | {len(ot)} {money(s(ot))} |")
        p("\n| rule | " + " | ".join(labels[first:]) + " | total | selected route-days | days positive |")
        p("|---|" + "---|" * (len(labels) - first) + "---|---|---|")
        vsum = {}
        for rule in ("prev_day", "cumulative", "cumulative2", "top20"):
            cells, tot, nsel, dpos = [], 0.0, 0, 0
            for k in range(first, len(labels)):
                prev = labels[:k]
                lab = labels[k]
                if rule == "prev_day":
                    sel = [r for r, x in net.items() if x.get(labels[k - 1], 0.0) > 0]
                elif rule == "cumulative":
                    sel = [r for r, x in net.items() if sum(x.get(l2, 0.0) for l2 in prev) > 0]
                elif rule == "cumulative2":
                    sel = [r for r, x in net.items() if sum(x.get(l2, 0.0) for l2 in prev) > 0
                           and sum(1 for l2 in prev if l2 in x) >= 2]
                else:
                    sc = []
                    for r, x in net.items():
                        n = sum(1 for l2 in prev if l2 in x)
                        if n:
                            sc.append((sum(x.get(l2, 0.0) for l2 in prev) / n, r))
                    sel = [r for s_, r in sorted(sc, reverse=True)[:20] if s_ > 0]
                # a selected route that is not closable on day d is traded anyway (the operator cannot know)
                made = 0.0
                d = docs[k]
                for r in sel:
                    c = ((d.get(r) or {}).get("cells") or {}).get(v)
                    if c and "error" not in c:
                        made += c["net"]
                cells.append(f"{money(made)} ({len(sel)})")
                tot += made
                nsel += len(sel)
                dpos += made > 0
            vsum[rule] = {"total": tot, "route_days": nsel, "days_positive": dpos}
            p(f"| {rule} | " + " | ".join(cells) + f" | {money(tot)} | {nsel} | {dpos} of {len(labels) - first} |")
        summary[v] = {"per": [{"label": lab, "all": sum(c['net'] for _, c in allt), "closable": sum(c['net'] for _, c in good),
                               "closable_dedup": sum(c['net'] for _, c in dd), "not_closable": sum(c['net'] for _, c in bad)}
                              for lab, allt, bad, good, dd in per], "rules": vsum}
        pooled = sorted(net.items(), key=lambda kv: -sum(kv[1].values()))
        p(f"\n| route | venue | " + " | ".join(labels) + " | pooled closable | traded | positive |")
        p("|---|---|" + "---|" * len(labels) + "---|---|---|")
        show = pooled[: a.top] + ([] if len(pooled) <= 2 * a.top else pooled[-10:])
        for rid, x in show:
            cols = []
            for l in labels:
                if l in x:
                    cols.append(money(x[l]))
                elif l in notc[rid]:
                    cols.append("x")
                else:
                    cols.append(".")
            p(f"| {rid[:58]} | {meta[rid]['venue']} | " + " | ".join(cols) +
              f" | {money(sum(x.values()))} | {len(x)} | {sum(1 for n in x.values() if n > 0)} |")
        p("")
    text = "\n".join(lines)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")
    if a.json:
        Path(a.json).write_text(json.dumps(summary, indent=1), encoding="utf-8")
    sys.stdout.write(text + "\n")


if __name__ == "__main__":
    main()
