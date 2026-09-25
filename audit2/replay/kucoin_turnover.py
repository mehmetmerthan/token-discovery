"""KuCoin public 1-minute candles for a symbol over a window: actual turnover, for the
'share of the market' check. Public endpoint, no key.

    venv\\Scripts\\python.exe audit2/replay/kucoin_turnover.py POP-USDT 1790243594 1790284993
"""
import json
import sys
import time
import urllib.request


def candles(symbol: str, start: int, end: int) -> list:
    out = []
    cursor_end = end
    while cursor_end > start:
        url = (f"https://api.kucoin.com/api/v1/market/candles?type=1min&symbol={symbol}"
               f"&startAt={max(start, cursor_end - 1500 * 60)}&endAt={cursor_end}")
        req = urllib.request.Request(url, headers={"User-Agent": "audit2/0.1"})
        data = json.load(urllib.request.urlopen(req, timeout=20))["data"]
        if not data:
            break
        out.extend(data)
        oldest = min(int(c[0]) for c in data)
        if oldest <= start:
            break
        cursor_end = oldest
        time.sleep(0.4)
    seen = {}
    for c in out:
        seen[int(c[0])] = c
    return [seen[k] for k in sorted(seen) if start <= k < end]


def main() -> None:
    symbol, start, end = sys.argv[1], int(float(sys.argv[2])), int(float(sys.argv[3]))
    rows = candles(symbol, start, end)
    turnover = sum(float(c[6]) for c in rows)
    volume = sum(float(c[5]) for c in rows)
    active = sum(1 for c in rows if float(c[6]) > 0)
    print(json.dumps({
        "symbol": symbol, "start": start, "end": end, "minutes": len(rows), "minutes_with_trades": active,
        "turnover_usd": round(turnover, 2), "volume_base": round(volume, 2),
        "open": rows[0][1] if rows else None, "close": rows[-1][2] if rows else None,
        "high": max(float(c[3]) for c in rows) if rows else None, "low": min(float(c[4]) for c in rows) if rows else None,
    }))


if __name__ == "__main__":
    main()
