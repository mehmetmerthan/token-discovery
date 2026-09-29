"""Closability facts per route from its rows (no trading): how often and how long
the gap is open net of fees, and one-minute series of the exchange mid and the
pool's dollar price for cross-venue comparison in the analysis.

A gap open in one direction for most of the window, in one unbroken run of an
hour or more, is a standing gap: either nobody can close it (transfers shut, a
tax, another asset under the same ticker) or the recording is wrong. Whether it
is the venue that is off is decided against other venues listing the same
contract (audit4/analysis/closability.py).
"""

from __future__ import annotations

import math

from market import Costs, Pool, marginal_edge


def route_forensics(rows, meta, spec, tax=(0.0, 0.0)):
    tri = (meta.get("strategy") or spec.get("strategy")) == "triangular"
    disc = float(meta.get("kcs_discount") if meta.get("kcs_discount") is not None else 0.2)
    fee_c = float(meta.get("cex_taker_fee_bps") or 10.0) * (1 - disc) / 1e4
    fee_b = float(meta.get("bridge_taker_fee_bps") or 0.0) * (1 - disc) / 1e4 if tri else 0.0
    conv = 1e-4 if spec.get("needs_stable_conversion") else 0.0
    n = len(rows)
    if n == 0:
        return None
    open_n = {"buy_cex": 0, "buy_dex": 0}
    run = {"buy_cex": 0.0, "buy_dex": 0.0}
    longest = {"buy_cex": 0.0, "buy_dex": 0.0}
    edges = {"buy_cex": [], "buy_dex": []}
    prev_t = None
    mid_1m, pool_1m, gap_1m = {}, {}, {}
    t0 = rows[0].t
    c = Costs(fee_c, fee_b, conv, 0.0, tax[0], tax[1])
    for r in rows:
        pool = Pool(r.rb, r.rq, r.fee)
        bb = (r.bbids[0][0] if r.bbids else r.bmid) if tri else 1.0
        ba = (r.basks[0][0] if r.basks else r.bmid) if tri else 1.0
        dt = (r.t - prev_t) if prev_t is not None else 1.0
        gap_ok = dt <= 5.0   # a hole in the recording breaks a run
        for d in ("buy_cex", "buy_dex"):
            e = marginal_edge(d, r.bids, r.asks, pool, c, tri, bb, ba)
            if e > 0:
                open_n[d] += 1
                edges[d].append(e * 1e4)
                run[d] = run[d] + dt if gap_ok else 1.0
                longest[d] = max(longest[d], run[d])
            else:
                run[d] = 0.0
        prev_t = r.t
        m = int((r.t - t0) // 60)
        mid = 0.5 * (r.bids[0][0] + r.asks[0][0])
        mid_1m[m] = mid
        pool_1m[m] = r.ref
        gap_1m[m] = math.log(mid / r.ref) * 1e4 if r.ref > 0 else None
    med = {d: (sorted(edges[d])[len(edges[d]) // 2] if edges[d] else None) for d in edges}
    return {
        "rows": n, "t0": t0,
        "open_frac": {d: open_n[d] / n for d in open_n},
        "longest_min": {d: longest[d] / 60 for d in longest},
        "median_edge_open_bps": med,
        "mid_1m": mid_1m, "pool_1m": pool_1m, "gap_1m": gap_1m,
    }
