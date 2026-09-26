"""KuCoin turnover over a window, from public 1-minute candles.

    from audit3.phase3.turnover import kucoin_turnover
    usd = kucoin_turnover("POP-USDT", start_unix, end_unix)

or  python audit3/phase3/turnover.py POP-USDT 1790339270 1790370000

Candles are [time, open, close, high, low, volume, turnover]; turnover is in
the quote currency (USDT). At most 1,500 per request, so a 12-hour window is
one request. Read-only.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.request


def _get(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": "audit3/1.0"})
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read().decode())


def kucoin_candles(symbol: str, start: float, end: float) -> list:
    out = {}
    s = int(start)
    end_i = int(end) + 1  # integer bound: a fractional end never let s reach it
    while s < end_i:
        e = min(end_i, s + 1500 * 60)
        j = _get(f"https://api.kucoin.com/api/v1/market/candles?type=1min&symbol={symbol}"
                 f"&startAt={s}&endAt={e}")
        for c in j.get("data") or []:
            out[int(c[0])] = [float(x) for x in c]
        s = e
        time.sleep(0.2)
    return [out[k] for k in sorted(out)]


def kucoin_turnover(symbol: str, start: float, end: float) -> dict:
    candles = [c for c in kucoin_candles(symbol, start, end) if start <= c[0] < end]
    turnover = sum(c[6] for c in candles)
    return {"symbol": symbol, "minutes": len(candles), "turnover_usd": turnover,
            "per_hour_usd": turnover / max(1e-9, (end - start) / 3600.0),
            "active_minutes": sum(1 for c in candles if c[6] > 0)}


if __name__ == "__main__":
    print(kucoin_turnover(sys.argv[1], float(sys.argv[2]), float(sys.argv[3])))
