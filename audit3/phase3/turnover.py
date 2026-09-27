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


def venue_turnover(venue: str, symbol: str, start: float, end: float) -> dict | None:
    """Quote-currency turnover from the venue's public 1-minute candles, for
    the venues this audit recorded (symbol as the venue writes it). None when
    the venue does not answer; HTX serves only its latest 2,000 candles."""
    ms0, ms1 = int(start * 1000), int(end * 1000)
    total, minutes = 0.0, 0
    try:
        if venue == "kucoin":
            return kucoin_turnover(symbol, start, end)
        if venue in ("mexc", "bybit", "bingx"):
            t = ms0
            while t < ms1:
                t_end = min(ms1, t + 1000 * 60_000)
                if venue == "mexc":
                    rows = _get(f"https://api.mexc.com/api/v3/klines?symbol={symbol}&interval=1m"
                                f"&startTime={t}&endTime={t_end}&limit=1000")
                    got = [(int(r[0]), float(r[7])) for r in rows]
                elif venue == "bybit":
                    j = _get(f"https://api.bybit.com/v5/market/kline?category=spot&symbol={symbol}&interval=1"
                             f"&start={t}&end={t_end}&limit=1000")
                    got = [(int(r[0]), float(r[6])) for r in (j.get("result") or {}).get("list") or []]
                else:
                    j = _get(f"https://open-api.bingx.com/openApi/spot/v2/market/kline?symbol={symbol}&interval=1m"
                             f"&startTime={t}&endTime={t_end}&limit=1000")
                    got = [(int(r[0]), float(r[7])) for r in j.get("data") or []]
                for ts, q in got:
                    if ms0 <= ts < ms1:
                        total += q
                        minutes += 1
                t = t_end
                time.sleep(0.25)
        elif venue == "gate":
            s = int(start)
            while s < int(end):
                e = min(int(end), s + 999 * 60)
                rows = _get(f"https://api.gateio.ws/api/v4/spot/candlesticks?currency_pair={symbol}&interval=1m"
                            f"&from={s}&to={e}")
                for r in rows:
                    if start <= int(r[0]) < end:
                        total += float(r[1])
                        minutes += 1
                s = e + 60
                time.sleep(0.25)
        elif venue == "okx":
            after = ms1
            while after > ms0:
                j = _get(f"https://www.okx.com/api/v5/market/history-candles?instId={symbol}&bar=1m"
                         f"&after={after}&limit=100")
                rows = j.get("data") or []
                if not rows:
                    break
                for r in rows:
                    ts = int(r[0])
                    if ms0 <= ts < ms1:
                        total += float(r[7])
                        minutes += 1
                after = min(int(r[0]) for r in rows)
                time.sleep(0.15)
        elif venue == "htx":
            j = _get(f"https://api.huobi.pro/market/history/kline?symbol={symbol}&period=1min&size=2000")
            for r in j.get("data") or []:
                if start <= int(r["id"]) < end:
                    total += float(r["vol"])
                    minutes += 1
        else:
            return None
    except Exception:  # noqa: BLE001
        return None
    return {"symbol": symbol, "venue": venue, "minutes": minutes, "turnover_usd": total,
            "per_hour_usd": total / max(1e-9, (end - start) / 3600.0)}


if __name__ == "__main__":
    print(kucoin_turnover(sys.argv[1], float(sys.argv[2]), float(sys.argv[3])))
