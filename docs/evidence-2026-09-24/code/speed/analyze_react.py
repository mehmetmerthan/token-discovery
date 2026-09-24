"""Who closes CEX-led gaps, and how fast.

Joins the pools' Swap events (price after each swap from sqrtPriceX96, block time
in ms from header timestamp + mixHash) with KuCoin's level-1 stream (local receive
time corrected to true time). Usage: python analyze_react.py COLLECTED_DIR KUCOIN_JSONL [offset_s]
"""
import bisect, json, os, sys
from collections import Counter, defaultdict
from statistics import median

HERE = os.path.dirname(os.path.abspath(__file__))
META = json.load(open(os.path.join(HERE, "meta.json")))
d = json.load(open(os.path.join(sys.argv[1], "collected.json")))
OFFSET_MS = float(sys.argv[3]) * 1000 if len(sys.argv) > 3 else 430.0  # true = local + offset
THRESH = {"AKE": 45, "MUBARAK": 64, "POP": 40, "HANA": 36, "UB": 24}  # engine break-evens (blocks_final rows)
SYMS = ["AKE", "MUBARAK", "POP", "HANA", "UB"]
if len(sys.argv) > 4 and sys.argv[4] == "low":  # what a VIP-fee competitor would act on
    THRESH = {"AKE": 20, "MUBARAK": 45, "POP": 20, "HANA": 20, "UB": 15}

swaps, blocks, txs, code = d["swaps"], d["blocks"], d["txs"], d["code"]

# --- block time interpolation
bk = sorted((int(k), v["ms"]) for k, v in blocks.items())
bnums = [b for b, _ in bk]


def block_ms(b):
    i = bisect.bisect_left(bnums, b)
    if i < len(bnums) and bnums[i] == b:
        return bk[i][1]
    i = min(max(i, 1), len(bk) - 1)
    (b0, t0), (b1, t1) = bk[i - 1], bk[i]
    return t0 + (b - b0) * (t1 - t0) / max(1, b1 - b0)


def block_at(ms):
    # the first block whose header time is >= ms
    lo, hi = bnums[0] - 2000, bnums[-1] + 2000
    while lo < hi:
        m = (lo + hi) // 2
        if block_ms(m) < ms:
            lo = m + 1
        else:
            hi = m
    return lo


# --- KuCoin series
cex = defaultdict(list)  # sym -> [(true_ms, mid, bid, ask)]
for line in open(sys.argv[2]):
    r = json.loads(line)
    if r.get("kind") != "tick":
        continue
    sym = r["sym"].split("-")[0]
    t = r["rt"] * 1000 + OFFSET_MS
    cex[sym].append((t, (r["bid"] + r["ask"]) / 2, r["bid"], r["ask"]))
for v in cex.values():
    v.sort()


def cex_at(sym, ms):
    s = cex[sym]
    i = bisect.bisect_right(s, (ms, float("inf"))) - 1
    return s[i] if i >= 0 else None


def pool_px(sym, sqrtP):
    m = META[sym]
    p = (sqrtP / 2 ** 96) ** 2 * 10 ** (m["d0"] - m["d1"])  # token1 per token0
    return p if m["base_is_token0"] else 1.0 / p


def label(a):
    c = code.get(a, {})
    if c.get("len", 0) == 0:
        return "EOA"
    if str(c.get("prefix", "")).startswith("0xef0100"):
        return "7702"
    return "C"


to_users = defaultdict(set)
for t in txs.values():
    to_users[t["to"]].add(t["from"])

tmin = max(min(v[0][0] for v in cex.values()), bk[0][1])
tmax = min(max(v[-1][0] for v in cex.values()), bk[-1][1])
print(f"window {(tmax - tmin) / 60000:.1f} min, blocks {block_at(tmin)}..{block_at(tmax)}")

for sym in SYMS:
    S = [s for s in swaps if s["sym"] == sym]
    for s in S:
        s["ms"] = block_ms(s["block"])
        s["px"] = pool_px(sym, s["sqrtP"])
    S = [s for s in S if tmin <= s["ms"] <= tmax]
    usd = (lambda s_px, ms: s_px * cex_at("BNB", ms)[1]) if META[sym]["quote"] == "WBNB" else (lambda s_px, ms: s_px)
    # timeline events: ('c', ms) CEX tick, ('p', ms, swap) pool swap
    ev = [(t, 0, None) for (t, *_rest) in cex[sym] if tmin <= t <= tmax]
    if META[sym]["quote"] == "WBNB":
        ev += [(t, 0, None) for (t, *_r) in cex["BNB"] if tmin <= t <= tmax]
    ev += [(s["ms"], 1, s) for s in S]
    ev.sort(key=lambda e: (e[0], e[1], (e[2]["txi"], e[2]["logi"]) if e[2] else (0, 0)))
    T = THRESH[sym]
    pool = None
    prev_gap = 0.0
    opens = []  # dicts
    cur = None
    gaps_sampled = []
    for t, kind, s in ev:
        if kind == 1:
            before = pool
            pool = s["px"]
        if pool is None:
            continue
        c = cex_at(sym, t)
        if c is None:
            continue
        g = (usd(pool, t) / c[1] - 1) * 1e4
        if kind == 1:
            s["gap_before"] = prev_gap
            s["gap_after"] = g
        if cur is None and abs(g) >= T:
            cur = {"t": t, "gap": g, "by": "pool" if kind == 1 else "cex", "block": block_at(t), "swap": s}
        elif cur is not None:
            if kind == 1 and abs(g) < abs(prev_gap) - 1 and "first_toward" not in cur:
                cur["first_toward"] = s
            if abs(g) < T / 2 or (g * cur["gap"] < 0):
                cur["close_t"] = t
                cur["close_by"] = "pool" if kind == 1 else "cex"
                cur["close_swap"] = s
                opens.append(cur)
                cur = None
        prev_gap = g
    cex_opens = [o for o in opens if o["by"] == "cex"]
    pool_opens = [o for o in opens if o["by"] == "pool"]
    print(f"\n=== {sym} (pool fee {META[sym]['fee_ppm'] / 100:.2f} bps, threshold {T} bps): {len(S)} swaps in window")
    for name, group in (("CEX-led", cex_opens), ("pool-led", pool_opens)):
        if not group:
            print(f"  {name}: 0 openings")
            continue
        by_pool = [o for o in group if o["close_by"] == "pool"]
        by_cex = [o for o in group if o["close_by"] == "cex"]
        dur = [o["close_t"] - o["t"] for o in group]
        print(f"  {name}: {len(group)} openings; closed by a swap {len(by_pool)}, by KuCoin moving back {len(by_cex)}; "
              f"duration median {median(dur):.0f} ms")
        ft = [o for o in group if "first_toward" in o]
        if ft:
            lag_b = [o["first_toward"]["block"] - o["block"] for o in ft]
            lag_ms = [o["first_toward"]["ms"] - o["t"] for o in ft]
            idx = [o["first_toward"]["txi"] for o in ft]
            print(f"    first swap toward KuCoin: blocks after opening: " +
                  ", ".join(f"{k}:{v}" for k, v in sorted(Counter(min(x, 10) for x in lag_b).items())) +
                  f"; median {median(lag_ms):.0f} ms; tx index 0-3 {sum(1 for i in idx if i <= 3) / len(idx):.0%}")
        if by_pool:
            who = Counter(txs.get(o["close_swap"]["tx"], {}).get("from", "?") for o in by_pool)
            whoto = Counter(txs.get(o["close_swap"]["tx"], {}).get("to", "?") for o in by_pool)
            lag_b = [o["close_swap"]["block"] - o["block"] for o in by_pool]
            print(f"    closing swap: blocks after opening " +
                  ", ".join(f"{k}:{v}" for k, v in sorted(Counter(min(x, 10) for x in lag_b).items())) +
                  f"; closers {len(who)} distinct; top: " +
                  "; ".join(f"{a[:10]}x{c}" for a, c in who.most_common(4)) +
                  " | via " + "; ".join(f"{a[:10]}({label(a)},users={len(to_users[a])})x{c}" for a, c in whoto.most_common(3)))
        big = sorted(group, key=lambda o: -abs(o["gap"]))[:3]
        for o in big:
            cs = o.get("close_swap") if o["close_by"] == "pool" else None
            tx = txs.get(cs["tx"], {}) if cs else {}
            print(f"    e.g. gap {o['gap']:+.0f} bps at block {o['block']}, closed by {o['close_by']} after {o['close_t'] - o['t']:.0f} ms"
                  + (f" in block +{cs['block'] - o['block']} idx {cs['txi']} from {tx.get('from', '?')[:10]} to {tx.get('to', '?')[:10]} gas {tx.get('gasPrice', 0) / 1e9:.3f}" if cs else ""))
    # per actor (tx.to): do its swaps close the KuCoin gap?
    act = defaultdict(list)
    for s in S:
        if "gap_after" in s and s["tx"] in txs:
            act[txs[s["tx"]]["to"]].append(s)
    tot_close = sum(max(0.0, abs(s["gap_before"]) - abs(s["gap_after"])) for v in act.values() for s in v) or 1.0
    print(f"  actors ranked by gap closed (sum of bps of |gap| removed; total {tot_close:.0f} bps):")
    ranked = sorted(act.items(), key=lambda kv: -sum(max(0.0, abs(s["gap_before"]) - abs(s["gap_after"])) for s in kv[1]))
    for a, v in ranked[:6]:
        closed = sum(max(0.0, abs(s["gap_before"]) - abs(s["gap_after"])) for s in v)
        toward = sum(1 for s in v if abs(s["gap_after"]) < abs(s["gap_before"]))
        gb = median(abs(s["gap_before"]) for s in v)
        big = [s for s in v if abs(s["gap_before"]) >= T / 2]
        big_t = sum(1 for s in big if abs(s["gap_after"]) < abs(s["gap_before"]))
        print(f"    {a[:10]} ({label(a)},users={len(to_users[a])}) swaps {len(v):4d}, closes gap {toward / len(v):.0%} of the time "
              f"({big_t}/{len(big)} when |gap|>={T // 2}), median |gap| before {gb:.0f} bps, share of gap closed {closed / tot_close:.0%}, "
              f"top-of-block {sum(1 for s in v if s['txi'] <= 3) / len(v):.0%}")
    # swap activity after KuCoin jumps: swaps per block in the next blocks vs baseline
    jumps = []
    s_c = cex[sym]
    last = -1e18
    for i in range(1, len(s_c)):
        t, mid = s_c[i][0], s_c[i][1]
        j = bisect.bisect_left(s_c, (t - 1000,))
        ref = s_c[j][1]
        if abs(mid / ref - 1) * 1e4 >= T and t - last > 5000 and tmin < t < tmax - 5000:
            jumps.append((t, (mid / ref - 1) * 1e4))
            last = t
    if jumps:
        per_block = Counter(s["block"] for s in S)
        b0, b1 = block_at(tmin), block_at(tmax)
        base = sum(per_block.values()) / max(1, b1 - b0)
        rows = []
        for t, mv in jumps:
            b = block_at(t)
            rows.append([per_block.get(b + k, 0) for k in range(0, 6)])
        avg = [sum(r[k] for r in rows) / len(rows) for k in range(6)]
        toward = []
        for t, mv in jumps:
            b = block_at(t)
            nxt = [s for s in S if b <= s["block"] <= b + 5]
            # direction toward CEX: pool price moves in the sign of the jump
            f = next((s for s in nxt if "gap_after" in s and (s["gap_after"] - s["gap_before"]) * (1 if mv > 0 else -1) > 0), None)
            toward.append(f["block"] - b if f else None)
        # lead-lag: pool's move (USD, pool quote converted at KuCoin BNB) before and after the KuCoin jump, as share of the jump
        def pool_usd_at(ms):
            i = bisect.bisect_right([s["ms"] for s in S], ms) - 1
            if i < 0:
                return None
            return usd(S[i]["px"], ms)
        lead = []
        for t, mv in jumps:
            a, b0_, c_ = pool_usd_at(t - 2000), pool_usd_at(t - 1), pool_usd_at(t + 2000)
            k = cex_at(sym, t)[1]
            kprev = cex[sym][max(0, bisect.bisect_left(cex[sym], (t - 1000,)))][1]
            if a and b0_ and c_ and abs(k / kprev - 1) > 0:
                before = (b0_ / a - 1) / (k / kprev - 1)
                after = (c_ / b0_ - 1) / (k / kprev - 1)
                lead.append((before, after))
        if lead:
            print(f"  lead-lag: pool moved {median(x for x, _ in lead):+.0%} of the KuCoin jump in the 2 s before it and "
                  f"{median(y for _, y in lead):+.0%} in the 2 s after it (median over {len(lead)} jumps)")
        print(f"  KuCoin moves >= {T} bps within 1 s: {len(jumps)}; swaps/block baseline {base:.3f}; after the move blocks +0..+5: "
              + " ".join(f"{a:.2f}" for a in avg)
              + f"; first pool swap in the move's direction within 5 blocks: {sum(1 for x in toward if x is not None)}/{len(toward)} "
              + "(" + ", ".join(f"+{k}:{v}" for k, v in sorted(Counter(x for x in toward if x is not None).items())) + ")")
