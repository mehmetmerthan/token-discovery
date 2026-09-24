"""Who lands the first swap in the direction of a KuCoin jump, and where in the block."""
import bisect, json, os, sys
from collections import Counter
from statistics import median

HERE = os.path.dirname(os.path.abspath(__file__))
META = json.load(open(os.path.join(HERE, "meta.json")))
d = json.load(open(os.path.join(sys.argv[1], "collected.json")))
OFF = float(sys.argv[3]) * 1000
THR = {"AKE": 20, "MUBARAK": 45, "POP": 20, "HANA": 20, "UB": 15}
swaps, blocks, txs, code = d["swaps"], d["blocks"], d["txs"], d["code"]
bk = sorted((int(k), v["ms"]) for k, v in blocks.items())
bn = [b for b, _ in bk]


def bms(b):
    i = bisect.bisect_left(bn, b)
    if i < len(bn) and bn[i] == b:
        return bk[i][1]
    i = min(max(i, 1), len(bk) - 1)
    (b0, t0), (b1, t1) = bk[i - 1], bk[i]
    return t0 + (b - b0) * (t1 - t0) / max(1, b1 - b0)


def block_at(ms):
    lo, hi = bn[0] - 3000, bn[-1] + 3000
    while lo < hi:
        m = (lo + hi) // 2
        if bms(m) < ms:
            lo = m + 1
        else:
            hi = m
    return lo


cex = {}
for line in open(sys.argv[2]):
    r = json.loads(line)
    if r.get("kind") == "tick":
        cex.setdefault(r["sym"].split("-")[0], []).append((r["rt"] * 1000 + OFF, (r["bid"] + r["ask"]) / 2))


def px(sym, sqrtP):
    m = META[sym]
    p = (sqrtP / 2 ** 96) ** 2
    return p if m["base_is_token0"] else 1 / p


prev_px = {}
for s in swaps:
    s["px"] = px(s["sym"], s["sqrtP"])
    s["dpx"] = (s["px"] / prev_px[s["sym"]] - 1) if s["sym"] in prev_px else 0.0
    prev_px[s["sym"]] = s["px"]

allwho = Counter()
for sym in ["AKE", "MUBARAK", "POP", "HANA", "UB"]:
    S = [s for s in swaps if s["sym"] == sym]
    c = cex[sym]
    ts = [x[0] for x in c]
    jumps, last = [], -1e18
    for i in range(1, len(c)):
        t, mid = c[i]
        j = bisect.bisect_left(ts, t - 1000)
        mv = (mid / c[j][1] - 1) * 1e4
        if abs(mv) >= THR[sym] and t - last > 5000 and bn[0] < block_at(t) < bn[-1]:
            jumps.append((t, mv))
            last = t
    rows = []
    for t, mv in jumps:
        b = block_at(t)
        sign = 1 if mv > 0 else -1
        first = next((s for s in S if b <= s["block"] <= b + 2 and s["dpx"] * sign > 0), None)
        if first:
            tx = txs.get(first["tx"], {})
            rows.append((first["block"] - b, first["txi"], blocks[str(first["block"])]["ntx"], tx.get("to", "?"), tx.get("from", "?"), tx.get("gasPrice", 0) / 1e9,
                         abs(first["dpx"]) * 1e4, abs(mv), bms(first["block"]) - t))
    print(f"\n{sym}: {len(jumps)} KuCoin jumps >= {THR[sym]} bps in 1 s; first pool swap in that direction within 2 blocks: {len(rows)}")
    if rows:
        who = Counter(r[3] for r in rows)
        allwho.update(who)
        print(f"  block offset {Counter(r[0] for r in rows)}; tx index median {median(r[1] for r in rows)} (0-3: {sum(1 for r in rows if r[1] <= 3)}/{len(rows)}); "
              f"distinct responders (tx.to) {len(who)}; responders' pool move median {median(r[6] for r in rows):.0f} bps vs KuCoin jump {median(r[7] for r in rows):.0f} bps; "
              f"header time minus our KuCoin receipt median {median(r[8] for r in rows):.0f} ms")
        for a, n in who.most_common(5):
            mine = [r for r in rows if r[3] == a]
            print(f"    {a} x{n}: idx {sorted(r[1] for r in mine)}, gas {sorted(set(round(r[5], 4) for r in mine))}, EOAs {len(set(r[4] for r in mine))}")
print("\nresponders across pools:", allwho.most_common(8))
