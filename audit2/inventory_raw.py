"""Phase 0: inventory every raw recording. Row counts, time ranges, gaps, duplicates, schema.

Writes audit2/raw_inventory.json and prints a summary. Reads only; never writes to out/ or runs/.
"""
import json
import os
import sys
import time
from collections import Counter, defaultdict

FILES = [
    "out/taker_reality_1.jsonl",
    "out/taker_reality_final.jsonl",
    "out/taker_reality_pop_day2.jsonl",
    "out/blocks_final.jsonl",
    "out/venues_day1.jsonl",
    "out/persist2.jsonl",
    "out/dc_universe.jsonl",
    "out/dc_confirmed.jsonl",
]


def iso(t):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t))


def inventory(path):
    res = {"path": path, "bytes": os.path.getsize(path)}
    n = 0
    bad = 0
    keys = Counter()
    types = Counter()
    routes = Counter()
    t_min = None
    t_max = None
    prev_t = None
    gap_hist = Counter()  # bucketed gaps between successive distinct timestamps
    max_gap = 0.0
    max_gap_at = None
    per_route_seq_dups = Counter()
    per_route_rows = Counter()
    per_route_t = defaultdict(lambda: [None, None])
    dup_exact = 0
    seen_line_hash = set()
    blocks = set()
    block_min = block_max = None
    per_route_last_seq = {}
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.rstrip("\n")
            if not line:
                continue
            n += 1
            try:
                rec = json.loads(line)
            except Exception:
                bad += 1
                continue
            h = hash(line)
            if h in seen_line_hash:
                dup_exact += 1
            else:
                seen_line_hash.add(h)
            for k in rec:
                keys[k] += 1
            types[rec.get("type", "-")] += 1
            r = rec.get("route")
            if r:
                routes[r] += 1
            t = rec.get("t") or rec.get("ts")
            if isinstance(t, (int, float)):
                if t_min is None or t < t_min:
                    t_min = t
                if t_max is None or t > t_max:
                    t_max = t
                if prev_t is not None and t != prev_t:
                    g = t - prev_t
                    if g < 0:
                        gap_hist["negative"] += 1
                    elif g <= 1.5:
                        gap_hist["<=1.5s"] += 1
                    elif g <= 10:
                        gap_hist["1.5-10s"] += 1
                    elif g <= 60:
                        gap_hist["10-60s"] += 1
                    elif g <= 600:
                        gap_hist["60-600s"] += 1
                    else:
                        gap_hist[">600s"] += 1
                    if g > max_gap:
                        max_gap = g
                        max_gap_at = prev_t
                prev_t = t
                if r:
                    pr = per_route_t[r]
                    if pr[0] is None or t < pr[0]:
                        pr[0] = t
                    if pr[1] is None or t > pr[1]:
                        pr[1] = t
            if r:
                per_route_rows[r] += 1
                seq = rec.get("sequence")
                if seq is not None:
                    if per_route_last_seq.get(r) == seq:
                        per_route_seq_dups[r] += 1
                    per_route_last_seq[r] = seq
            b = rec.get("block")
            if isinstance(b, int):
                blocks.add(b)
                block_min = b if block_min is None else min(block_min, b)
                block_max = b if block_max is None else max(block_max, b)
    res.update(
        rows=n,
        bad_json=bad,
        exact_duplicate_lines=dup_exact,
        keys=dict(keys),
        types=dict(types),
        t_min=t_min,
        t_max=t_max,
        t_min_iso=iso(t_min) if t_min else None,
        t_max_iso=iso(t_max) if t_max else None,
        span_hours=((t_max - t_min) / 3600.0) if (t_min and t_max) else None,
        gap_hist=dict(gap_hist),
        max_gap_s=max_gap,
        max_gap_at_iso=iso(max_gap_at) if max_gap_at else None,
        routes=len(routes),
        top_routes=routes.most_common(12),
        per_route_rows=dict(per_route_rows),
        per_route_span={k: [iso(v[0]), iso(v[1])] for k, v in per_route_t.items()} if len(per_route_t) <= 12 else None,
        per_route_same_seq_as_prev=dict(per_route_seq_dups),
    )
    if blocks:
        missing = (block_max - block_min + 1) - len(blocks)
        res.update(block_min=block_min, block_max=block_max, distinct_blocks=len(blocks), missing_blocks=missing)
    return res


def main():
    out = []
    for f in FILES:
        if not os.path.exists(f):
            out.append({"path": f, "missing": True})
            print(f, "MISSING")
            continue
        t0 = time.time()
        r = inventory(f)
        out.append(r)
        print(f"{f}: rows={r['rows']} bad={r['bad_json']} dup_lines={r['exact_duplicate_lines']} "
              f"span={r['t_min_iso']}..{r['t_max_iso']} ({(r['span_hours'] or 0):.2f} h) "
              f"routes={r['routes']} max_gap={r['max_gap_s']:.1f}s at {r['max_gap_at_iso']} gaps={r['gap_hist']} "
              f"[{time.time()-t0:.0f}s]")
        if "block_min" in r:
            print(f"   blocks {r['block_min']}..{r['block_max']} distinct={r['distinct_blocks']} missing={r['missing_blocks']}")
        print("   keys:", sorted(r["keys"].keys()))
        print("   per-route rows:", r["per_route_rows"] if len(r["per_route_rows"]) <= 12 else f"{len(r['per_route_rows'])} routes")
        if r["per_route_same_seq_as_prev"]:
            print("   same-sequence-as-previous per route:", r["per_route_same_seq_as_prev"])
    with open("audit2/raw_inventory.json", "w", encoding="utf-8") as fh:
        json.dump(out, fh, indent=1, default=str)


if __name__ == "__main__":
    main()
