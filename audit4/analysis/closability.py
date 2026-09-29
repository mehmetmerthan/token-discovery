"""Can a route's gap be closed? Standing gaps and cross-venue agreement.

    venv/Scripts/python.exe audit4/analysis/closability.py audit4/results/b2_full.json [--status STATUS.json]

Per route (from the replay's forensics block): the share of seconds the gap is
open net of fees in each direction and the longest unbroken open run; and,
against every other venue in the same recording listing the same contract, the
median deviation (bps) of this venue's mid from the other venues' median mid,
and of the pool's price from it, over the minutes this route was open.

Classes:
  standing      open >= 50% of the window in one direction with a run >= 60 min;
  venue_off     this venue's mid differs from the other venues' by >= 100 bps
                while the pool agrees with them within 50 bps (the venue, not the
                pool, is off: typical of suspended deposits/withdrawals or a
                different asset under the ticker);
  pool_off      the pool differs from every venue by >= 100 bps while the
                venues agree (an illiquid, stale or different pool);
  no_reference  no other venue lists the contract in the recording.
Transfer status (public: KuCoin, HTX, Gate) is attached where a snapshot is given.
Writes JSON next to the input: <input>.closability.json
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
from collections import defaultdict
from pathlib import Path


def med(xs):
    xs = [x for x in xs if x is not None and math.isfinite(x)]
    return statistics.median(xs) if xs else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("result")
    ap.add_argument("--status", default="audit4/data/withdraw_fees.json")
    a = ap.parse_args()
    d = json.loads(Path(a.result).read_text(encoding="utf-8"))
    routes = {k: v for k, v in d["routes"].items() if isinstance(v.get("forensics"), dict)
              and "mid_1m" in v["forensics"]}
    status = {}
    if a.status and Path(a.status).exists():
        for r in json.loads(Path(a.status).read_text(encoding="utf-8")):
            status[(r["venue"], (r["asset"] or "").upper(), r["chain"])] = (r.get("deposit"), r.get("withdraw"))
    by_token = defaultdict(list)
    for rid, r in routes.items():
        by_token[(r["chain"], (r.get("base_address") or "").lower())].append(rid)
    # absolute minute index across routes of one recording
    out = {}
    for rid, r in routes.items():
        f = r["forensics"]
        t0 = f["t0"]
        mids = {int(t0 // 60) + int(m): v for m, v in f["mid_1m"].items()}
        pools = {int(t0 // 60) + int(m): v for m, v in f["pool_1m"].items()}
        others = [o for o in by_token[(r["chain"], (r.get("base_address") or "").lower())]
                  if o != rid and routes[o]["venue"] != r["venue"]]
        other_mid = defaultdict(list)
        for o in others:
            fo = routes[o]["forensics"]
            for m, v in fo["mid_1m"].items():
                other_mid[int(fo["t0"] // 60) + int(m)].append(v)
        dev_v, dev_p, dev_vp = [], [], []
        for m, v in mids.items():
            if m in other_mid and pools.get(m):
                ref = statistics.median(other_mid[m])
                dev_v.append(math.log(v / ref) * 1e4)
                dev_p.append(math.log(pools[m] / ref) * 1e4)
            if pools.get(m):
                dev_vp.append(math.log(v / pools[m]) * 1e4)
        of = f["open_frac"]
        lm = f["longest_min"]
        side = "buy_cex" if of["buy_cex"] >= of["buy_dex"] else "buy_dex"
        standing = of[side] >= 0.5 and lm[side] >= 60
        mv, mp = med(dev_v), med(dev_p)
        cls = []
        if standing:
            cls.append("standing")
        if mv is None:
            cls.append("no_reference")
        else:
            if abs(mv) >= 100 and abs(mp) < 50:
                cls.append("venue_off")
            if abs(mp) >= 100 and abs(mv) < 50:
                cls.append("pool_off")
        st = status.get((r["venue"], (r.get("token") or "").upper(), r["chain"]))
        out[rid] = {"venue": r["venue"], "chain": r["chain"], "token": r.get("token"),
                    "open_frac": of, "longest_min": lm, "median_edge_open_bps": f.get("median_edge_open_bps"),
                    "venue_vs_others_bps": mv, "pool_vs_others_bps": mp, "venue_vs_pool_bps": med(dev_vp),
                    "other_venues": sorted({routes[o]["venue"] for o in others}),
                    "transfers": st, "classes": cls}
    Path(a.result + ".closability.json").write_text(json.dumps(out, indent=0), encoding="utf-8")
    cnt = defaultdict(int)
    for v in out.values():
        for c in v["classes"]:
            cnt[c] += 1
    print(f"{len(out)} routes; " + ", ".join(f"{k} {n}" for k, n in sorted(cnt.items())))


if __name__ == "__main__":
    main()
