"""Characterise who swaps each pool: concentration, contract/EOA, tx index, gas, multi-pool."""
import json, os, sys
from collections import Counter, defaultdict
from statistics import median

d = json.load(open(os.path.join(sys.argv[1], "collected.json")))
swaps, blocks, txs, code = d["swaps"], d["blocks"], d["txs"], d["code"]
KNOWN = {
    "0x13f4ea83d0bd40e75c8222255bc855a974568dd4": "PCS SmartRouter",
    "0x1a0a18ac4becddbd6389559687d1a73d8927e416": "PCS UniversalRouter",
    "0xd9c500dff816a1da21a48a732d3498bf09dc9aeb": "PCS UniversalRouter2",
    "0x1b81d678ffb9c0263b24a97847620c99d213eb14": "PCS V3 SwapRouter",
    "0x10ed43c718714eb63d5aa57b78b54704e256024e": "PCS V2 Router",
    "0x111111125421ca6dc452d289314280a0f8842a65": "1inch v6",
    "0x1111111254eeb25477b68fb85ed929f73a960582": "1inch v5",
    "0x6131b5fae19ea4f9d964eac0408e4408b66337b5": "KyberSwap",
    "0xdef1c0ded9bec7f1a1670819833240f027b25eff": "0x proxy",
    "0x9333c74bdd1e118634fe5664aca3d1b6e5a4e34e": "OKX DEX",
    "0x2c34a2fb1d0b4f55de51e1d0bdefaddce6b7cdd6": "OKX DEX",
    "0x5c952063c7fc8610ffdb798152d69f0b9550762b": "four.meme",
    "0xb300000b72deaeb607a12d5f54773d1c19c7028d": "Binance Wallet router?",
}


def label(a):
    if a in KNOWN:
        return KNOWN[a]
    c = code.get(a, {})
    if c.get("len", 0) == 0:
        return "EOA"
    if str(c.get("prefix", "")).startswith("0xef0100"):
        return "EOA(7702)"
    return f"contract({c.get('len')}B)"


# tx.to -> distinct senders (a router is used by many; a private bot by one or two)
to_senders = defaultdict(set)
for h, t in txs.items():
    to_senders[t["to"]].add(t["from"])

print("range", d["range"], "blocks", d["range"][1] - d["range"][0])
for sym in ["AKE", "MUBARAK", "POP", "HANA", "UB"]:
    S = [s for s in swaps if s["sym"] == sym and s["tx"] in txs]
    if not S:
        print(sym, "no swaps")
        continue
    n = len(S)
    froms = Counter(txs[s["tx"]]["from"] for s in S)
    tos = Counter(txs[s["tx"]]["to"] for s in S)
    top5 = sum(c for _, c in froms.most_common(5)) / n
    top1 = froms.most_common(1)[0][1] / n
    txi = [s["txi"] for s in S]
    top3 = sum(1 for i in txi if i <= 3) / n
    rel = [s["txi"] / max(1, blocks[str(s["block"])]["ntx"]) for s in S if str(s["block"]) in blocks]
    gas = [txs[s["tx"]]["gasPrice"] / 1e9 for s in S]
    multi = sum(1 for s in S if txs[s["tx"]].get("npools", 1) >= 2) / n
    private = sum(1 for s in S if len(to_senders[txs[s["tx"]]["to"]]) <= 2 and txs[s["tx"]]["to"] not in KNOWN and label(txs[s["tx"]]["to"]).startswith("contract")) / n
    failed = sum(1 for s in S if txs[s["tx"]].get("status", 1) == 0)
    swaps_per_block = Counter(s["block"] for s in S)
    print(f"\n=== {sym}: {n} swaps in {len(swaps_per_block)} blocks, {len(froms)} distinct tx.from, {len(tos)} distinct tx.to")
    print(f"  top1 sender {top1:.0%}, top5 senders {top5:.0%}; tx index 0-3: {top3:.0%}; median idx {median(txi)}; median relative pos {median(rel):.2f}")
    print(f"  gas gwei: min {min(gas):.3f} median {median(gas):.3f} p90 {sorted(gas)[int(.9*n)]:.3f} max {max(gas):.2f}")
    print(f"  touches >=2 pools in tx: {multi:.0%}; via private contract (<=2 users): {private:.0%}")
    print("  top senders (tx.from):")
    for a, c in froms.most_common(6):
        mine = [s for s in S if txs[s["tx"]]["from"] == a]
        to = Counter(txs[s["tx"]]["to"] for s in mine).most_common(1)[0][0]
        idx = median(s["txi"] for s in mine)
        top = sum(1 for s in mine if s["txi"] <= 3) / len(mine)
        g = median(txs[s["tx"]]["gasPrice"] / 1e9 for s in mine)
        npool = Counter(txs[s["tx"]].get("npools", 0) for s in mine).most_common(1)[0][0]
        print(f"    {a} {c:5d} ({c/n:.0%}) {label(a):10} -> {to[:12]} {label(to):22} users={len(to_senders[to]):4d} "
              f"idx med {idx} top0-3 {top:.0%} gas {g:.3f} pools/tx {npool}")
    print("  top tx.to:")
    for a, c in tos.most_common(5):
        print(f"    {a} {c:5d} ({c/n:.0%}) {label(a):22} users={len(to_senders[a])}")
