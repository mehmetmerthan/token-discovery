"""Does the recorder's Bybit orderbook.50 delta book keep levels that left the 50-level window?

Runs ws_venues.Bybit's parser (via WsBooks) for --seconds on a few active symbols, then reports the size of
the internal level dicts (> 50 per side = levels never deleted) and compares the recorder's top 20 with the
REST book (limit 50). Read-only, public endpoints only.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

for k in ("ARBSIM_EVM_PRIVATE_KEY", "KUCOIN_API_KEY", "KUCOIN_API_SECRET", "KUCOIN_API_PASSPHRASE"):
    os.environ.pop(k, None)
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "audit3" / "recorder"))
import aiohttp  # noqa: E402

import ws_venues  # noqa: E402

ADAPTERS: list = []


class KeepBybit(ws_venues.Bybit):
    def __init__(self):
        super().__init__()
        ADAPTERS.append(self)


ws_venues.ADAPTERS["bybit"] = KeepBybit
SYMS = ["PEPEUSDT", "DOGEUSDT", "WIFUSDT", "SUIUSDT"]


async def main(seconds):
    stop = asyncio.Event()
    async with aiohttp.ClientSession() as s:
        wb = ws_venues.WsBooks(s, "bybit", SYMS)
        task = asyncio.create_task(wb.run(stop))
        await asyncio.sleep(seconds)
        out = {}
        for sym in SYMS:
            async with s.get("https://api.bybit.com/v5/market/orderbook",
                             params={"category": "spot", "symbol": sym, "limit": "50"}) as r:
                j = await r.json(content_type=None)
            await asyncio.sleep(0.5)
            res = j["result"]
            rb = [(float(p), float(q)) for p, q in res["b"]][:20]
            ra = [(float(p), float(q)) for p, q in res["a"]][:20]
            w = wb.latest[sym]
            bids, asks = ADAPTERS[0].books[sym]
            ghost_b = [p for p, _ in w[1] if p not in {x for x, _ in rb} and p > rb[-1][0]]
            ghost_a = [p for p, _ in w[2] if p not in {x for x, _ in ra} and p < ra[-1][0]]
            out[sym] = {"dict_bids": len(bids), "dict_asks": len(asks),
                        "ws_age_s": round(time.time() - w[3], 2),
                        "top20_prices_equal_bid": [p for p, _ in w[1]] == [p for p, _ in rb],
                        "top20_prices_equal_ask": [p for p, _ in w[2]] == [p for p, _ in ra],
                        "ws_levels_absent_from_rest_within_range": [len(ghost_b), len(ghost_a)],
                        "rest_ts": res.get("ts"), "ws_ts": w[0]}
        stop.set()
        task.cancel()
    print(json.dumps(out, indent=1))
    Path(__file__).with_name("bybit_probe_out.json").write_text(json.dumps(out, indent=1))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=100)
    a = ap.parse_args()
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main(a.seconds))
