"""Snapshot KuCoin POP-USDT level-2 (three times, 10 s apart) and the pool's slot0."""

import json
import time
import urllib.request
from collections import Counter

from common import get

POOL = "0xE5ce5bc4785CD2a246151364f5A190ceE3FDb142"
RPC = "https://bsc-dataseed.binance.org"
USDT = "0x55d398326f99059ff775485246999027b3197955"
BOT_SIZES = (1113, 2512, 5128)


def call(to, data):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [{"to": to, "data": data}, "latest"]}).encode()
    req = urllib.request.Request(RPC, data=body, headers={"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=20))["result"]


def pool_price():
    token0 = "0x" + call(POOL, "0x0dfe1681")[-40:]
    fee = int(call(POOL, "0xddca3f43"), 16)
    sqrt_p = int(call(POOL, "0x3850c7bd")[2:66], 16)
    raw = sqrt_p ** 2 / 2 ** 192  # token1 per token0, both 18 decimals on BSC
    pop_usd = 1 / raw if token0.lower() == USDT else raw
    return pop_usd, fee, token0


def book():
    d = get("https://api.kucoin.com/api/v1/market/orderbook/level2_100", {"symbol": "POP-USDT"})["data"]
    bids = [(float(p), float(q)) for p, q in d["bids"]]
    asks = [(float(p), float(q)) for p, q in d["asks"]]
    return d["sequence"], d["time"], bids, asks


def summarise(bids, asks):
    mid = (bids[0][0] + asks[0][0]) / 2
    out = {"mid": mid, "best_bid": bids[0][0], "best_ask": asks[0][0], "spread_bps": (asks[0][0] / bids[0][0] - 1) * 1e4,
           "levels": (len(bids), len(asks)), "bid_total_usd": sum(p * q for p, q in bids), "ask_total_usd": sum(p * q for p, q in asks),
           "ask_far_pct": (asks[-1][0] / mid - 1) * 100, "bid_far_pct": (1 - bids[-1][0] / mid) * 100}
    for pct in (0.5, 1, 2, 5):
        out[f"bid_{pct}"] = sum(p * q for p, q in bids if p >= mid * (1 - pct / 100))
        out[f"ask_{pct}"] = sum(p * q for p, q in asks if p <= mid * (1 + pct / 100))
        out[f"nb_{pct}"] = sum(1 for p, _ in bids if p >= mid * (1 - pct / 100))
        out[f"na_{pct}"] = sum(1 for p, _ in asks if p <= mid * (1 + pct / 100))
    bot = []
    for side, lv in (("bid", bids), ("ask", asks)):
        for i, (p, q) in enumerate(lv):
            for s in BOT_SIZES:
                if abs(q - s) / s < 0.02:
                    bot.append((side, i, p, q, round(p * q, 2), round((p / mid - 1) * 100, 2)))
    out["bot_size_levels"] = bot
    sizes = Counter(round(q) for _, q in bids + asks)
    out["repeated_sizes"] = [(s, n) for s, n in sizes.most_common(8) if n > 1]
    out["small_levels_under_10usd"] = sum(1 for p, q in bids + asks if p * q < 10)
    return out


def main():
    snaps = []
    for k in range(3):
        seq, t, bids, asks = book()
        try:
            px, fee, token0 = pool_price()
        except Exception as e:  # noqa: BLE001
            px, fee, token0 = None, None, repr(e)
        s = summarise(bids, asks)
        s.update(seq=seq, t=t, utc=time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t / 1000)), pool_px=px, pool_fee=fee,
                 gap_mid_vs_pool_pct=(s["mid"] / px - 1) * 100 if px else None,
                 gap_bid_vs_pool_pct=(s["best_bid"] / px - 1) * 100 if px else None,
                 gap_ask_vs_pool_pct=(s["best_ask"] / px - 1) * 100 if px else None,
                 top_bids=bids[:12], top_asks=asks[:12])
        snaps.append(s)
        json.dump({"bids": bids, "asks": asks, "seq": seq, "t": t}, open(f"raw/pop_l2_{k}.json", "w"))
        if k < 2:
            time.sleep(10)
    json.dump(snaps, open("popbook.json", "w"), indent=1)
    for s in snaps:
        print(json.dumps({k: v for k, v in s.items() if k not in ("top_bids", "top_asks")}, default=str))
        print(" bids:", [(p, round(q), round(p * q, 2)) for p, q in s["top_bids"]])
        print(" asks:", [(p, round(q), round(p * q, 2)) for p, q in s["top_asks"]])
    # moved orders: same size at a different price between consecutive snapshots
    for a, b, k in ((0, 1, "0->1"), (1, 2, "1->2")):
        A = json.load(open(f"raw/pop_l2_{a}.json"))
        B = json.load(open(f"raw/pop_l2_{b}.json"))
        for side in ("bids", "asks"):
            pa = {q: p for p, q in A[side]}
            moved = [(q, pa[q], p) for p, q in B[side] if q in pa and pa[q] != p]
            gone = [(p, q) for p, q in A[side][:10] if (p, q) not in [tuple(x) for x in B[side]]]
            print(k, side, "moved(size, old, new):", moved[:8], "| top10 gone/changed:", len(gone))


if __name__ == "__main__":
    main()
