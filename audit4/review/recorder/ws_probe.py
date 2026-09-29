"""Live probe of the recorder's public websocket books against each venue's REST book (read-only).

For 2 symbols per venue, runs ws_venues.WsBooks / record.KucoinBooks exactly as the recorder does for
``--seconds`` and, every 15 s, fetches the REST book (scan_venues' parsers, <= 1 req/s per venue) and
compares the top 5 levels with the websocket's latest book. Also logs message inter-arrival per symbol,
whether consecutive pushes differ (push-on-change vs periodic), and the raw keys of BingX messages.

    venv/Scripts/python.exe audit4/review/recorder/ws_probe.py --seconds 100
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
sys.path.insert(0, str(ROOT))

import aiohttp  # noqa: E402

import record  # noqa: E402
import ws_venues  # noqa: E402

SYMS = {
    "bingx": ["VIRTUAL-USDT", "NST-USDT"],
    "okx": ["ELF-USDT", "STORJ-USDT"],
    "bybit": ["SDUSDT", "BOBAUSDT"],
    "mexc": ["AAVEUSDT", "ACNUSDT"],
    "gate": ["FAR_USDT", "PROPC_USDT"],
    "htx": ["mcrtusdt", "radusdt"],
    "kucoin": ["ION-USDT", "USDS-USDT"],
}
RAW_BINGX: list = []


class ProbeBingx(ws_venues.Bingx):
    def parse(self, msg):
        if isinstance(msg, dict) and msg.get("dataType") and len(RAW_BINGX) < 3:
            d = msg.get("data") or {}
            RAW_BINGX.append({"top_keys": sorted(msg.keys()), "data_keys": sorted(d.keys()) if isinstance(d, dict) else None,
                              "ts": msg.get("ts"), "data_ts": d.get("ts") if isinstance(d, dict) else None,
                              "bids_head": (d.get("bids") or [])[:3], "asks_head": (d.get("asks") or [])[:3],
                              "asks_tail": (d.get("asks") or [])[-2:]})
        return super().parse(msg)


ws_venues.ADAPTERS["bingx"] = ProbeBingx


def top(levels, n=5):
    return [(round(p, 12), round(s, 8)) for p, s in list(levels)[:n]]


async def main(seconds: float) -> None:
    stop = asyncio.Event()
    out = {"compare": [], "arrivals": {}, "bingx_raw": RAW_BINGX}
    async with aiohttp.ClientSession(headers={"User-Agent": "audit4-review"}) as session:
        feeds, rests, tasks = {}, {}, []
        for v, syms in SYMS.items():
            if v == "kucoin":
                feeds[v] = record.KucoinBooks(session, syms)
            else:
                feeds[v] = ws_venues.WsBooks(session, v, syms)
            rests[v] = await record.RestBooks(v, syms, 1.0).__aenter__()
            tasks.append(asyncio.create_task(feeds[v].run(stop)))
        # arrival tracker
        seen = {(v, s): [] for v, syms in SYMS.items() for s in syms}

        async def track():
            last = {}
            while not stop.is_set():
                for (v, s) in seen:
                    b = feeds[v].latest.get(s)
                    if b is None:
                        continue
                    if last.get((v, s)) != b[3]:
                        prev = last.get((v, s + "#book"))
                        cur = (top(b[1]), top(b[2]))
                        seen[(v, s)].append((round(b[3], 3), prev is not None and prev != cur))
                        last[(v, s)] = b[3]
                        last[(v, s + "#book")] = cur
                await asyncio.sleep(0.02)

        tasks.append(asyncio.create_task(track()))
        t_end = time.time() + seconds
        await asyncio.sleep(20)
        while time.time() < t_end:
            for v, syms in SYMS.items():
                try:
                    await rests[v].poll()
                except Exception as exc:  # noqa: BLE001
                    print(v, "rest failed", repr(exc))
                now = time.time()
                for s in syms:
                    w, r = feeds[v].latest.get(s), rests[v].latest.get(s)
                    if not w or not r:
                        out["compare"].append({"venue": v, "sym": s, "ws": bool(w), "rest": bool(r)})
                        continue
                    same_bid = top(w[1], 5) == top(r[1], 5)
                    same_ask = top(w[2], 5) == top(r[2], 5)
                    out["compare"].append({
                        "venue": v, "sym": s, "ws_age_s": round(now - w[3], 2), "ws_ts": w[0], "rest_ts": r[0],
                        "same_top5_bid": same_bid, "same_top5_ask": same_ask,
                        "ws_best": [w[1][0][0], w[2][0][0]], "rest_best": [r[1][0][0], r[2][0][0]],
                        "ws_levels": [len(w[1]), len(w[2])], "rest_levels": [len(r[1]), len(r[2])],
                        "ws_bids_sorted": all(w[1][i][0] > w[1][i + 1][0] for i in range(len(w[1]) - 1)),
                        "ws_asks_sorted": all(w[2][i][0] < w[2][i + 1][0] for i in range(len(w[2]) - 1)),
                    })
            await asyncio.sleep(15)
        stop.set()
        for t in tasks:
            t.cancel()
        for r in rests.values():
            await r.__aexit__(None, None, None)
    for (v, s), arr in seen.items():
        ts = [a[0] for a in arr]
        gaps = [round(ts[i] - ts[i - 1], 2) for i in range(1, len(ts))]
        out["arrivals"][f"{v}:{s}"] = {
            "pushes": len(arr), "changed": sum(1 for a in arr if a[1]),
            "unchanged_repeats": sum(1 for a in arr[1:] if not a[1]),
            "gap_median": sorted(gaps)[len(gaps) // 2] if gaps else None, "gap_max": max(gaps) if gaps else None}
    Path(__file__).with_name("ws_probe_out.json").write_text(json.dumps(out, indent=1, default=str))
    print(json.dumps(out["arrivals"], indent=1))
    print(json.dumps(RAW_BINGX, indent=1)[:3000])
    for c in out["compare"]:
        print(c)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=100.0)
    a = ap.parse_args()
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main(a.seconds))
