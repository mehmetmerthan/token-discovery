"""Fetch funding-rate history for BTC/ETH/SOL USDT perpetuals from Binance and
Bybit for the 179 days ending 2026-09-25 00:00 UTC, and the 3-month T-bill
yield from FRED (DTB3).  Public endpoints only; <= 2 requests/second.

Writes audit2/study_alternatives/funding_raw.json (all rows) and prints a
summary.  Read-only; no keys.
"""
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import aiohttp

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "funding_raw.json")

END = datetime(2026, 9, 25, 0, 0, tzinfo=timezone.utc)
DAYS = 179
START = END - timedelta(days=DAYS)
SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
UA = {"User-Agent": "arbsim-audit2/0.1 (read-only public data)"}


async def get_json(session, url, params=None, retries=3):
    for attempt in range(retries):
        try:
            async with session.get(url, params=params, headers=UA, timeout=aiohttp.ClientTimeout(total=30)) as r:
                txt = await r.text()
                if r.status != 200:
                    print(f"  HTTP {r.status} {url} {params} -> {txt[:200]}", file=sys.stderr)
                    await asyncio.sleep(1.0 + attempt)
                    continue
                return json.loads(txt)
        except Exception as e:  # noqa: BLE001
            print(f"  error {e!r} on {url}", file=sys.stderr)
            await asyncio.sleep(1.0 + attempt)
    return None


async def binance_funding(session, symbol):
    rows = []
    start_ms = int(START.timestamp() * 1000)
    end_ms = int(END.timestamp() * 1000)
    cursor = start_ms
    while cursor < end_ms:
        data = await get_json(session, "https://fapi.binance.com/fapi/v1/fundingRate",
                              {"symbol": symbol, "startTime": cursor, "endTime": end_ms, "limit": 1000})
        await asyncio.sleep(0.5)
        if not data:
            break
        for d in data:
            rows.append({"t": int(d["fundingTime"]), "rate": float(d["fundingRate"]),
                         "markPrice": float(d.get("markPrice") or 0)})
        last = int(data[-1]["fundingTime"])
        if len(data) < 1000 or last <= cursor:
            break
        cursor = last + 1
    # dedupe by time
    seen = {}
    for r in rows:
        seen[r["t"]] = r
    rows = sorted(seen.values(), key=lambda r: r["t"])
    return [r for r in rows if start_ms <= r["t"] < end_ms]


async def binance_funding_info(session):
    # funding interval per symbol (some symbols fund every 4h)
    data = await get_json(session, "https://fapi.binance.com/fapi/v1/fundingInfo")
    await asyncio.sleep(0.5)
    out = {}
    if isinstance(data, list):
        for d in data:
            out[d.get("symbol")] = d
    return out


async def bybit_funding(session, symbol):
    rows = []
    start_ms = int(START.timestamp() * 1000)
    end_ms = int(END.timestamp() * 1000)
    cursor_end = end_ms
    for _ in range(200):
        data = await get_json(session, "https://api.bybit.com/v5/market/funding/history",
                              {"category": "linear", "symbol": symbol, "startTime": start_ms,
                               "endTime": cursor_end, "limit": 200})
        await asyncio.sleep(0.5)
        if not data or data.get("retCode") != 0:
            print("  bybit", symbol, data and data.get("retMsg"), file=sys.stderr)
            break
        lst = data["result"]["list"]
        if not lst:
            break
        for d in lst:
            rows.append({"t": int(d["fundingRateTimestamp"]), "rate": float(d["fundingRate"])})
        oldest = min(int(d["fundingRateTimestamp"]) for d in lst)
        if len(lst) < 200 or oldest <= start_ms:
            break
        cursor_end = oldest - 1
    seen = {}
    for r in rows:
        seen[r["t"]] = r
    rows = sorted(seen.values(), key=lambda r: r["t"])
    return [r for r in rows if start_ms <= r["t"] < end_ms]


async def bybit_instrument(session, symbol):
    data = await get_json(session, "https://api.bybit.com/v5/market/instruments-info",
                          {"category": "linear", "symbol": symbol})
    await asyncio.sleep(0.5)
    try:
        return data["result"]["list"][0]
    except Exception:  # noqa: BLE001
        return None


async def fred_dtb3(session):
    # FRED CSV download of the 3-month T-bill secondary market rate (percent, daily).
    url = "https://fred.stlouisfed.org/graph/fredgraph.csv"
    params = {"id": "DTB3", "cosd": START.strftime("%Y-%m-%d"), "coed": END.strftime("%Y-%m-%d")}
    try:
        async with session.get(url, params=params, headers=UA, timeout=aiohttp.ClientTimeout(total=30)) as r:
            txt = await r.text()
            if r.status != 200:
                return {"error": f"HTTP {r.status}", "body": txt[:300]}
    except Exception as e:  # noqa: BLE001
        return {"error": repr(e)}
    rows = []
    for line in txt.splitlines()[1:]:
        parts = line.split(",")
        if len(parts) == 2 and parts[1] not in (".", ""):
            try:
                rows.append({"date": parts[0], "pct": float(parts[1])})
            except ValueError:
                pass
    return {"rows": rows}


async def main():
    t0 = time.time()
    out = {"start": START.isoformat(), "end": END.isoformat(), "days": DAYS, "fetched_at": datetime.now(timezone.utc).isoformat(),
           "binance": {}, "bybit": {}, "binance_funding_info": {}, "bybit_instruments": {}, "fred_dtb3": None}
    async with aiohttp.ClientSession() as session:
        out["binance_funding_info"] = await binance_funding_info(session)
        for s in SYMBOLS:
            print("binance", s, flush=True)
            out["binance"][s] = await binance_funding(session, s)
            print("  rows", len(out["binance"][s]), flush=True)
        for s in SYMBOLS:
            print("bybit", s, flush=True)
            out["bybit"][s] = await bybit_funding(session, s)
            print("  rows", len(out["bybit"][s]), flush=True)
            out["bybit_instruments"][s] = await bybit_instrument(session, s)
        print("fred DTB3", flush=True)
        out["fred_dtb3"] = await fred_dtb3(session)
        fd = out["fred_dtb3"]
        print("  ", ("rows %d" % len(fd["rows"])) if fd and "rows" in fd else fd, flush=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(out, f)
    print("wrote", OUT, "in %.1fs" % (time.time() - t0))


if __name__ == "__main__":
    asyncio.run(main())
