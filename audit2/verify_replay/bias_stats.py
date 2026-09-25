"""Rough dollar sizes for the bias list, from my own trade lists and the raw caches."""
import json
import pickle

CELLS = [
    ("taker_reality_pop_day2.jsonl", "POP", "engine"),
    ("taker_reality_pop_day2.jsonl", "POP", "one"),
    ("taker_reality_final.jsonl", "POP", "engine"),
    ("taker_reality_final.jsonl", "AKE", "one"),
    ("taker_reality_final.jsonl", "MUBARAK", "one"),
]


def decimals(p):
    s = repr(p)
    return len(s.split(".")[1]) if "." in s else 0


for base, route, cad in CELLS:
    with open(f"cache/{base}_{route}.pkl", "rb") as fh:
        d = pickle.load(fh)
    T = d["t"]
    trades = [json.loads(l) for l in open(f"trades/{base}_{route}_{cad}.jsonl", encoding="utf-8") if l.strip()]
    if not trades:
        continue
    tick = 10 ** -max(decimals(p) for x in trades for p, _ in x["consumed"])
    still1 = 0.0
    still_land = 0.0
    taken_total = 0.0
    dlv_gone6 = 0.0
    n_gone6 = 0
    dlv_gone1 = 0.0
    n_gone1 = 0
    tick_cost = 0.0
    k1 = 0
    for x in trades:
        t = x["t"]
        side = x["side"]
        while k1 < len(T) and T[k1] < t + 1.0:
            k1 += 1
        book1 = (d["asks"] if side == "bid" else d["bids"])[k1] if k1 < len(T) else []
        sz1 = dict(book1)
        s1 = sum(p * min(q, sz1.get(p, 0.0)) for p, q in x["consumed"])
        still1 += s1
        taken_total += x["notional"]
        if x["still6"] <= 0:
            dlv_gone6 += x["delivered"]
            n_gone6 += 1
        if s1 <= 0:
            dlv_gone1 += x["delivered"]
            n_gone1 += 1
        tick_cost += sum(q for _, q in x["consumed"]) * tick
    dlv = sum(x["delivered"] for x in trades)
    small = sum(1 for x in trades if x["notional"] < 20)
    print(f"{base} {route} {cad}: trades={len(trades)} delivered=${dlv:.2f} notional=${taken_total:.2f} tick={tick:g}")
    print(f"   still at +1 s: {still1 / taken_total:.3f} of taken notional; trades with nothing left at +1 s: {n_gone1} carrying ${dlv_gone1:.2f} delivered")
    print(f"   trades with nothing left at +6 s: {n_gone6} carrying ${dlv_gone6:.2f} delivered")
    print(f"   one tick worse on every KuCoin fill: -${tick_cost:.2f}; trades under $20: {small}")
