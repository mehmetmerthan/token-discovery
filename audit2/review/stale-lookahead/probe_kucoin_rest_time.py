"""Does KuCoin's REST level2_100 snapshot carry a server time near 'now'?

The engine builds every book from ``/api/v1/market/orderbook/level2_100``
and stores the response's ``time`` on the OrderBook, but never compares it
with anything.  This asks the venue's clock (``/api/v1/timestamp``) for
the local offset, then fetches the book a few times at one request a
second and prints ``server_time - fetch_time`` and whether ``sequence``
advanced.  Public endpoints, no key, well under 3 requests a second.
"""
from __future__ import annotations

import asyncio
import sys
import time

import aiohttp

BASE = "https://api.kucoin.com"
SYMBOLS = ("POP-USDT", "UB-USDT", "BTC-USDT")
FETCHES = 5


async def main() -> int:
    async with aiohttp.ClientSession() as session:
        t0 = time.time()
        async with session.get(f"{BASE}/api/v1/timestamp") as r:
            server_ms = (await r.json())["data"]
        t1 = time.time()
        offset_ms = server_ms - (t0 + t1) / 2 * 1000.0
        print(f"local clock minus venue clock: {-offset_ms:+.0f} ms (rtt {1000*(t1-t0):.0f} ms)")
        for symbol in SYMBOLS:
            print(f"\n{symbol}")
            last_seq = None
            for _ in range(FETCHES):
                a = time.time()
                async with session.get(
                    f"{BASE}/api/v1/market/orderbook/level2_100", params={"symbol": symbol}
                ) as r:
                    payload = await r.json()
                b = time.time()
                data = payload.get("data") or {}
                stamp = int(data.get("time", 0))
                seq = data.get("sequence")
                mid_local_ms = (a + b) / 2 * 1000.0 + offset_ms
                print(
                    f"  snapshot time - fetch time: {stamp - mid_local_ms:+8.0f} ms   "
                    f"sequence {seq} {'(unchanged)' if seq == last_seq else ''}   "
                    f"best bid {data.get('bids', [['?']])[0][0]} ask {data.get('asks', [['?']])[0][0]}"
                )
                last_seq = seq
                await asyncio.sleep(1.0)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
