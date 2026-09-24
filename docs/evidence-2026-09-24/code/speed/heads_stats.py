import json, sys
from collections import defaultdict
from statistics import median

OFF = float(sys.argv[2]) if len(sys.argv) > 2 else 0.43
rows = [json.loads(l) for l in open(sys.argv[1])]
by = defaultdict(list)
for r in rows:
    if "block" in r:
        by[r["ep"]].append(r)
for ep, rs in by.items():
    lag = sorted((r["rt"] + OFF) * 1000 - r["block_ms"] for r in rs)
    gaps = [b["block"] - a["block"] for a, b in zip(rs, rs[1:])]
    n = len(lag)
    print(f"{ep}: {n} new heads seen, skipped heads {sum(g - 1 for g in gaps)}; "
          f"seen after header time: p10 {lag[n // 10]:.0f} ms, median {median(lag):.0f} ms, p90 {lag[9 * n // 10]:.0f} ms")
bt = sorted({r["block"]: r["block_ms"] for r in rows if "block" in r}.items())
d = [(b2[1] - b1[1]) / (b2[0] - b1[0]) for b1, b2 in zip(bt, bt[1:]) if b2[0] > b1[0]]
print(f"block interval median {median(d):.0f} ms over {len(bt)} blocks; errors {sum(1 for r in rows if 'err' in r)}")
