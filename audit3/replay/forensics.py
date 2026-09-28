"""Is a passing route's gap one anyone could close?

    python audit3/replay/forensics.py audit3/recordings/b1 --results audit3/replay/results/b1.json \
        [--routes id1,id2] [--out audit3/replay/results/b1_forensics.json]

For each route (default: every route passing the gate in the engine or an
inventory cell of ``--results``), from the recording alone:

* the gap between the venue's touch and the pool, in bps: buy-DEX side
  (bid over pool) and buy-CEX side (pool over ask); share of samples where
  either side exceeds the recorded break-even, the median gap, and the
  longest unbroken stretch the same side stays open. A gap that stays open
  for hours on one side while the venue has market makers is the signature
  of a route nobody can close: transfers suspended (COQ), a different token
  under the same ticker, or a pool price the market does not trade at.
* every other venue in the recording that lists the same contract on the
  same chain: its mid against this venue's mid and against the pool. If
  the other venues agree with the pool and this one does not, the gap is
  this venue's own (transfers or identity); if they agree with this venue,
  the pool is the odd one out (stale or thin pool, or a feed price that is
  not executable -- Solana routes are priced from Jupiter's aggregate).
"""

from __future__ import annotations

import argparse
import bisect
import json
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from run_replay import safe_name  # noqa: E402


def read(path: Path):
    out = []
    with path.open(encoding="utf-8") as fh:
        for raw in fh:
            try:
                r = json.loads(raw)
            except json.JSONDecodeError:
                continue
            bid, ask, ref = r.get("bid"), r.get("ask"), r.get("reference")
            if not bid or not ask or not ref or bid >= ask:
                continue
            out.append((float(r["t"]), float(bid), float(ask), float(ref),
                        float(r.get("breakeven_bps") or 0.0), r.get("price_age_s")))
    out.sort()
    return out


def runs(flags, times):
    """Longest unbroken stretch (seconds) of True, allowing 5 s gaps between samples."""
    best = cur = 0.0
    start = None
    last = None
    for f, t in zip(flags, times):
        if f and start is not None and last is not None and t - last <= 5.0:
            cur = t - start
        elif f:
            start, cur = t, 0.0
        else:
            start = None
        last = t
        best = max(best, cur)
    return best


def read_all(recs, rid: str):
    """Rows of one route from every directory of a (restarted) recording, in time order."""
    out = []
    for r in recs:
        f = r / "rows" / f"{safe_name(rid)}.jsonl"
        if f.exists():
            out.extend(read(f))
    out.sort()
    return out


def study(recs, rid: str, spec: dict, by_contract: dict) -> dict:
    rows = read_all(recs, rid)
    if len(rows) < 60:
        return {"route": rid, "rows": len(rows)}
    t = [r[0] for r in rows]
    buy_dex = [(r[1] / r[3] - 1.0) * 1e4 for r in rows]  # sell at bid, bought in pool
    buy_cex = [(r[3] / r[2] - 1.0) * 1e4 for r in rows]  # bought at ask, sold in pool
    be = [r[4] for r in rows]
    open_dex = [g > b for g, b in zip(buy_dex, be)]
    open_cex = [g > b for g, b in zip(buy_cex, be)]
    hours = (t[-1] - t[0]) / 3600.0
    out = {
        "route": rid, "venue": spec["venue"], "chain": spec["chain"], "rows": len(rows),
        "hours": round(hours, 2),
        "median_gap_buy_dex_bps": round(statistics.median(buy_dex), 1),
        "median_gap_buy_cex_bps": round(statistics.median(buy_cex), 1),
        "median_breakeven_bps": round(statistics.median(be), 1),
        "open_share_buy_dex": round(sum(open_dex) / len(rows), 3),
        "open_share_buy_cex": round(sum(open_cex) / len(rows), 3),
        "longest_open_buy_dex_min": round(runs(open_dex, t) / 60.0, 1),
        "longest_open_buy_cex_min": round(runs(open_cex, t) / 60.0, 1),
        "others": [],
    }
    key = (spec["chain"], (spec.get("base_address") or "").lower())
    mids = [(r[1] + r[2]) / 2.0 for r in rows]
    for orid in by_contract.get(key, []):
        if orid == rid:
            continue
        o = read_all(recs, orid)
        if len(o) < 60:
            continue
        ot = [r[0] for r in o]
        diffs, pool_diffs = [], []
        for ti, m, r in zip(t, mids, rows):
            k = bisect.bisect_left(ot, ti)
            best = None
            for j in (k - 1, k):
                if 0 <= j < len(o) and abs(ot[j] - ti) <= 2.0:
                    if best is None or abs(ot[j] - ti) < abs(ot[best] - ti):
                        best = j
            if best is None:
                continue
            om = (o[best][1] + o[best][2]) / 2.0
            diffs.append((m / om - 1.0) * 1e4)
            pool_diffs.append((om / r[3] - 1.0) * 1e4)
        if len(diffs) >= 60:
            out["others"].append({
                "route": orid,
                "median_this_mid_vs_other_mid_bps": round(statistics.median(diffs), 1),
                "median_other_mid_vs_pool_bps": round(statistics.median(pool_diffs), 1),
                "samples": len(diffs),
            })
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("recording")
    ap.add_argument("--results", default=None)
    ap.add_argument("--routes", default=None)
    ap.add_argument("--out", default=None)
    args = ap.parse_args(argv)
    recs = [Path(p) for p in args.recording.split(",")]  # several directories: one recording split by a restart
    specs = {s["route_id"]: s for s in json.loads((recs[0] / "specs.json").read_text())}
    by_contract: dict = {}
    for rid, s in specs.items():
        key = (s["chain"], (s.get("base_address") or "").lower())
        by_contract.setdefault(key, []).append(rid)
    if args.routes:
        wanted = args.routes.split(",")
    else:
        res = json.loads(Path(args.results).read_text())["routes"]
        wanted = [rid for rid, r in res.items()
                  if any((r["cells"].get(c) or {}).get("pass") for c in ("engine", "inv_1000", "arrive"))]
    out = []
    for rid in wanted:
        if rid not in specs:
            continue
        s = study(recs, rid, specs[rid], by_contract)
        out.append(s)
        if "others" not in s:
            print(f"{rid[:50]:50} too few rows")
            continue
        oth = "; ".join(f"{o['route'].split(':')[0] if ':' in o['route'] else o['route'][:12]} "
                        f"this-vs-it {o['median_this_mid_vs_other_mid_bps']:+.0f} it-vs-pool "
                        f"{o['median_other_mid_vs_pool_bps']:+.0f}" for o in s["others"])
        print(f"{rid[:46]:46} {s['hours']:4.1f} h gap dex {s['median_gap_buy_dex_bps']:+7.0f} "
              f"cex {s['median_gap_buy_cex_bps']:+7.0f} be {s['median_breakeven_bps']:5.0f} "
              f"open {s['open_share_buy_dex']:.2f}/{s['open_share_buy_cex']:.2f} "
              f"longest {s['longest_open_buy_dex_min']:.0f}/{s['longest_open_buy_cex_min']:.0f} min | {oth}",
              flush=True)
    if args.out:
        Path(args.out).write_text(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
