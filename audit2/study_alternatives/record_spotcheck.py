"""15-minute live spot check of the top CEX-CEX routes named by reports 26/27:
XCH on HTX against Gate and KuCoin, and BAL on HTX against KuCoin (Gate BAL
added for symmetry).  Top-20 levels of every book every 10 s, public REST
only (about 0.6 requests/second in total, 0.2/s per venue).

Writes spotcheck_books.jsonl: one line per (sample, venue, symbol).
Usage: record_spotcheck.py [duration_s] [interval_s]
"""
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timezone

import aiohttp

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "spotcheck_books.jsonl")
UA = {"User-Agent": "arbsim-audit2/0.1 (read-only public data)"}
TO = aiohttp.ClientTimeout(total=8)
DURATION = int(sys.argv[1]) if len(sys.argv) > 1 else 900
INTERVAL = float(sys.argv[2]) if len(sys.argv) > 2 else 10.0

BOOKS = [
    ("htx", "XCH", "https://api.huobi.pro/market/depth", {"symbol": "xchusdt", "type": "step0", "depth": "20"}),
    ("gate", "XCH", "https://api.gateio.ws/api/v4/spot/order_book", {"currency_pair": "XCH_USDT", "limit": "20"}),
    ("kucoin", "XCH", "https://api.kucoin.com/api/v1/market/orderbook/level2_20", {"symbol": "XCH-USDT"}),
    ("htx", "BAL", "https://api.huobi.pro/market/depth", {"symbol": "balusdt", "type": "step0", "depth": "20"}),
    ("gate", "BAL", "https://api.gateio.ws/api/v4/spot/order_book", {"currency_pair": "BAL_USDT", "limit": "20"}),
    ("kucoin", "BAL", "https://api.kucoin.com/api/v1/market/orderbook/level2_20", {"symbol": "BAL-USDT"}),
]


def parse(venue, data):
    if venue == "htx":
        t = data.get("tick") or {}
        bids, asks = t.get("bids", []), t.get("asks", [])
        ts = t.get("ts") or data.get("ts")
    elif venue == "gate":
        bids, asks = data.get("bids", []), data.get("asks", [])
        ts = data.get("update") or data.get("current")
    else:
        t = data.get("data") or {}
        bids, asks = t.get("bids", []), t.get("asks", [])
        ts = t.get("time")
    bids = [[float(p), float(q)] for p, q in bids[:20]]
    asks = [[float(p), float(q)] for p, q in asks[:20]]
    return bids, asks, ts


async def fetch(session, venue, sym, url, params):
    t0 = time.time()
    try:
        async with session.get(url, params=params, headers=UA, timeout=TO) as r:
            txt = await r.text()
            if r.status != 200:
                return {"venue": venue, "symbol": sym, "error": f"HTTP {r.status} {txt[:120]}"}
            data = json.loads(txt)
    except Exception as e:  # noqa: BLE001
        return {"venue": venue, "symbol": sym, "error": repr(e)}
    try:
        bids, asks, ts = parse(venue, data)
    except Exception as e:  # noqa: BLE001
        return {"venue": venue, "symbol": sym, "error": f"parse {e!r} {txt[:120]}"}
    return {"venue": venue, "symbol": sym, "bids": bids, "asks": asks, "venue_ts": ts,
            "latency_s": round(time.time() - t0, 3)}


async def main():
    start = time.time()
    n = 0
    errors = 0
    f = open(OUT, "a", encoding="utf-8")
    async with aiohttp.ClientSession() as s:
        while time.time() - start < DURATION:
            tick = time.time()
            iso = datetime.now(timezone.utc).isoformat()
            # stagger requests inside the sample so each venue sees <= 1 req at a time
            results = []
            for venue, sym, url, params in BOOKS:
                results.append(await fetch(s, venue, sym, url, params))
                await asyncio.sleep(0.3)
            for r in results:
                r["sample"] = n
                r["t"] = tick
                r["iso"] = iso
                if "error" in r:
                    errors += 1
                f.write(json.dumps(r) + "\n")
            f.flush()
            n += 1
            if n % 6 == 0:
                print(f"{iso} sample {n} errors {errors}", flush=True)
            await asyncio.sleep(max(0.0, INTERVAL - (time.time() - tick)))
    print(f"done: {n} samples, {errors} errors, {time.time() - start:.0f}s -> {OUT}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
