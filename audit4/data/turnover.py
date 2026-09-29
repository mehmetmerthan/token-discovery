"""Exchange turnover (quote volume) per market over a window, from public 1-minute
candles. Used to judge whether a replay's traded notional is credible next to
what the whole market traded.

    venv/Scripts/python.exe audit4/data/turnover.py --specs audit4/candidates/week_evm.json \
        --start "2026-09-29 09:00" --hours 12 --out audit4/data/turnover_day1.json

One or a few requests per market; per-venue pacing (KuCoin 2/s, others 4/s).
HTX only serves the latest 2,000 candles, so run it within a day of the window.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import sys
import time
from pathlib import Path

import aiohttp

for _secret in ("ARBSIM_EVM_PRIVATE_KEY", "KUCOIN_API_KEY", "KUCOIN_API_SECRET", "KUCOIN_API_PASSPHRASE"):
    os.environ.pop(_secret, None)

RATE = {"kucoin": 2.0, "mexc": 4.0, "gate": 4.0, "htx": 4.0, "bybit": 4.0, "okx": 4.0, "bingx": 3.0}


async def get(session, url, params):
    for attempt in range(3):
        try:
            async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=15)) as r:
                return await r.json(content_type=None)
        except Exception:  # noqa: BLE001
            await asyncio.sleep(1 + attempt)
    return None


async def candles(session, venue, sym, t0, t1):
    """Sum of quote volume over [t0, t1) (unix s), and the number of minutes seen."""
    tot, n = 0.0, 0
    if venue == "kucoin":
        j = await get(session, "https://api.kucoin.com/api/v1/market/candles",
                      {"type": "1min", "symbol": sym, "startAt": int(t0), "endAt": int(t1)})
        for c in (j or {}).get("data") or []:
            if t0 <= int(c[0]) < t1:
                tot += float(c[6]); n += 1
    elif venue == "mexc":
        # MEXC returns at most 500 candles a request: 6-hour chunks
        a = t0
        while a < t1:
            b = min(t1, a + 6 * 3600)
            j = await get(session, "https://api.mexc.com/api/v3/klines",
                          {"symbol": sym, "interval": "1m", "startTime": int(a * 1000), "endTime": int(b * 1000),
                           "limit": 500})
            for c in j or []:
                if isinstance(c, list) and a * 1000 <= int(c[0]) < b * 1000:
                    tot += float(c[7]); n += 1
            a = b
            await asyncio.sleep(1 / RATE["mexc"])
    elif venue == "gate":
        j = await get(session, "https://api.gateio.ws/api/v4/spot/candlesticks",
                      {"currency_pair": sym, "interval": "1m", "from": int(t0), "to": int(t1) - 60})
        for c in j or []:
            if isinstance(c, list) and t0 <= int(c[0]) < t1:
                tot += float(c[1]); n += 1
    elif venue == "htx":
        j = await get(session, "https://api.huobi.pro/market/history/kline",
                      {"symbol": sym, "period": "1min", "size": 2000})
        for c in (j or {}).get("data") or []:
            if t0 <= int(c["id"]) < t1:
                tot += float(c.get("vol") or 0.0); n += 1
    elif venue == "bybit":
        j = await get(session, "https://api.bybit.com/v5/market/kline",
                      {"category": "spot", "symbol": sym, "interval": "1", "start": int(t0 * 1000),
                       "end": int(t1 * 1000) - 1, "limit": 1000})
        for c in ((j or {}).get("result") or {}).get("list") or []:
            if t0 * 1000 <= int(c[0]) < t1 * 1000:
                tot += float(c[6]); n += 1
    elif venue == "okx":
        after = int(t1 * 1000)
        for _ in range(10):
            j = await get(session, "https://www.okx.com/api/v5/market/history-candles",
                          {"instId": sym, "bar": "1m", "after": after, "limit": 100})
            rows = (j or {}).get("data") or []
            if not rows:
                break
            for c in rows:
                if t0 * 1000 <= int(c[0]) < t1 * 1000:
                    tot += float(c[7]); n += 1
            after = int(rows[-1][0])
            if after <= t0 * 1000:
                break
            await asyncio.sleep(1 / RATE["okx"])
    elif venue == "bingx":
        j = await get(session, "https://open-api.bingx.com/openApi/spot/v1/market/kline",
                      {"symbol": sym, "interval": "1m", "startTime": int(t0 * 1000), "endTime": int(t1 * 1000),
                       "limit": 1000})
        for c in (j or {}).get("data") or []:
            if isinstance(c, list) and t0 * 1000 <= int(c[0]) < t1 * 1000:
                tot += float(c[7]); n += 1
    return tot, n


async def main_async(a):
    specs = json.loads(Path(a.specs).read_text(encoding="utf-8"))
    t0 = dt.datetime.strptime(a.start, "%Y-%m-%d %H:%M").replace(tzinfo=dt.timezone.utc).timestamp()
    t1 = t0 + a.hours * 3600
    markets = sorted({(s["venue"], s["symbol"]) for s in specs})
    out = {}
    async with aiohttp.ClientSession(headers={"User-Agent": "audit4/1.0"}) as session:
        async def venue_worker(venue):
            for v, sym in [m for m in markets if m[0] == venue]:
                tot, n = await candles(session, v, sym, t0, t1)
                out[f"{v}|{sym}"] = {"quote_volume": tot, "minutes": n}
                await asyncio.sleep(1 / RATE.get(v, 2.0))
        await asyncio.gather(*(venue_worker(v) for v in sorted({m[0] for m in markets})))
    Path(a.out).write_text(json.dumps({"start": t0, "end": t1, "markets": out}), encoding="utf-8")
    print(f"{len(out)} markets -> {a.out}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--specs", required=True)
    ap.add_argument("--start", required=True, help='UTC, "YYYY-MM-DD HH:MM"')
    ap.add_argument("--hours", type=float, default=12.0)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main_async(a))


if __name__ == "__main__":
    main()
