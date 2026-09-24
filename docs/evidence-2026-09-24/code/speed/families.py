"""Group swap tx.to contracts by bytecode hash; count sub-minimum gas (private/bundle-only) swaps."""
import hashlib, json, os, sys, urllib.request
from collections import Counter, defaultdict

d = json.load(open(os.path.join(sys.argv[1], "collected.json")))
swaps, txs, blocks = d["swaps"], d["txs"], d["blocks"]
EP = "https://bsc-dataseed1.binance.org"
tos = Counter(txs[s["tx"]]["to"] for s in swaps if s["tx"] in txs)
top = [a for a, _ in tos.most_common(40)]
body = json.dumps([{"jsonrpc": "2.0", "id": i, "method": "eth_getCode", "params": [a, "latest"]} for i, a in enumerate(top)]).encode()
res = json.load(urllib.request.urlopen(urllib.request.Request(EP, body, {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}), timeout=30))
code = {top[r["id"]]: r.get("result", "") for r in res}
fam = {a: hashlib.sha256(bytes.fromhex(c[2:])).hexdigest()[:8] if c and c != "0x" else "EOA" for a, c in code.items()}
users = defaultdict(set)
for t in txs.values():
    users[t["to"]].add(t["from"])

print("families among the 40 most used swap targets (tx.to), by bytecode hash:")
famrows = defaultdict(list)
for a in top:
    famrows[fam[a]].append(a)
for h, members in sorted(famrows.items(), key=lambda kv: -sum(tos[a] for a in kv[1])):
    per = Counter()
    top03 = n = 0
    for s in swaps:
        t = txs.get(s["tx"])
        if t and t["to"] in members:
            per[s["sym"]] += 1
            n += 1
            top03 += s["txi"] <= 3
    print(f"  code {h} len {(len(code[members[0]]) - 2) // 2:6d}B contracts {len(members):2d} EOAs {len(set().union(*(users[a] for a in members))):3d} "
          f"swaps {n:5d} top-of-block {top03 / max(1, n):.0%}  " + " ".join(f"{k}:{v}" for k, v in per.most_common()))

print("\nswaps by gas price class, per pool (public mempool floor on BSC is 0.05 gwei):")
for sym in ["AKE", "MUBARAK", "POP", "HANA", "UB"]:
    S = [s for s in swaps if s["sym"] == sym and s["tx"] in txs]
    g = [txs[s["tx"]]["gasPrice"] for s in S]
    zero = sum(1 for x in g if x == 0)
    below = sum(1 for x in g if 0 < x < 50_000_000)
    at = sum(1 for x in g if x == 50_000_000)
    above = sum(1 for x in g if x > 50_000_000)
    zs = Counter(txs[s["tx"]]["from"] for s in S if txs[s["tx"]]["gasPrice"] == 0)
    # position of zero-gas swaps
    zi = [s["txi"] for s in S if txs[s["tx"]]["gasPrice"] == 0]
    print(f"  {sym:8} n={len(S):5d} 0 gwei {zero / len(S):.0%}  <0.05 {below / len(S):.0%}  =0.05 {at / len(S):.0%}  >0.05 {above / len(S):.0%}"
          + (f"  | 0-gwei senders {len(zs)}, top {zs.most_common(1)[0][0][:10]} x{zs.most_common(1)[0][1]}, idx median {sorted(zi)[len(zi) // 2]}" if zs else ""))

miners = Counter(v["miner"] for v in blocks.values())
print("\nvalidators seen in swap blocks:", len(miners))
