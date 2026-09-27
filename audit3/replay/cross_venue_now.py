"""Snapshot of one token's price on every venue that lists it, and its pools.

    python audit3/replay/cross_venue_now.py FET,SIREN,MAME,ANTFUN,WKC,BLUAI \
        [--contracts bsc:0x...,solana:Mint...] > audit3/replay/results/cross_venue_now.txt

Public ticker endpoints only, one request per venue per token (plus one
DexScreener call for all contracts). A venue whose mid sits several percent
from every other venue and from the pools, for hours, is quoting an asset
nobody can move in or out of it (or a different asset under the ticker).
"""

from __future__ import annotations

import argparse
import json
import time
import urllib.request


def get(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": "audit3/1.0"})
    try:
        return json.loads(urllib.request.urlopen(req, timeout=20).read())
    except Exception as exc:  # noqa: BLE001
        return {"_error": repr(exc)[:100]}


def mid(bid, ask):
    try:
        b, a = float(bid), float(ask)
    except (TypeError, ValueError):
        return None
    return (b + a) / 2.0 if b > 0 and a > 0 else None


VENUES = {
    "mexc": lambda t: (lambda j: mid(j.get("bidPrice"), j.get("askPrice")))(
        get(f"https://api.mexc.com/api/v3/ticker/bookTicker?symbol={t}USDT")),
    "kucoin": lambda t: (lambda j: mid((j.get("data") or {}).get("bestBid"), (j.get("data") or {}).get("bestAsk")))(
        get(f"https://api.kucoin.com/api/v1/market/orderbook/level1?symbol={t}-USDT")),
    "gate": lambda t: (lambda j: mid(j[0].get("highest_bid"), j[0].get("lowest_ask")) if isinstance(j, list) and j else None)(
        get(f"https://api.gateio.ws/api/v4/spot/tickers?currency_pair={t}_USDT")),
    "okx": lambda t: (lambda j: mid(((j.get("data") or [{}])[0]).get("bidPx"), ((j.get("data") or [{}])[0]).get("askPx")))(
        get(f"https://www.okx.com/api/v5/market/ticker?instId={t}-USDT")),
    "bitget": lambda t: (lambda j: mid(((j.get("data") or [{}])[0]).get("bidPr"), ((j.get("data") or [{}])[0]).get("askPr")))(
        get(f"https://api.bitget.com/api/v2/spot/market/tickers?symbol={t}USDT")),
    "bybit": lambda t: (lambda j: mid((((j.get("result") or {}).get("list") or [{}])[0]).get("bid1Price"),
                                      (((j.get("result") or {}).get("list") or [{}])[0]).get("ask1Price")))(
        get(f"https://api.bybit.com/v5/market/tickers?category=spot&symbol={t}USDT")),
    "htx": lambda t: (lambda j: mid((j.get("tick") or {}).get("bid", [None])[0], (j.get("tick") or {}).get("ask", [None])[0]))(
        get(f"https://api.huobi.pro/market/detail/merged?symbol={t.lower()}usdt")),
    "bingx": lambda t: (lambda j: mid((((j.get("data") or [{}]) if isinstance(j.get("data"), list) else [j.get("data") or {}])[0]).get("bidPrice"),
                                      (((j.get("data") or [{}]) if isinstance(j.get("data"), list) else [j.get("data") or {}])[0]).get("askPrice")))(
        get(f"https://open-api.bingx.com/openApi/spot/v1/ticker/bookTicker?symbol={t}-USDT")),
}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("tokens")
    ap.add_argument("--contracts", default="")
    args = ap.parse_args()
    print(time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()))
    for tok in args.tokens.split(","):
        mids = {}
        for venue, fn in VENUES.items():
            try:
                m = fn(tok)
            except Exception:  # noqa: BLE001
                m = None
            if m:
                mids[venue] = m
            time.sleep(0.15)
        if not mids:
            print(f"{tok}: listed nowhere we can read")
            continue
        vals = sorted(mids.values())
        med = vals[len(vals) // 2]
        cells = "  ".join(f"{v} {m:.6g} ({(m / med - 1) * 1e4:+.0f} bps)" for v, m in sorted(mids.items()))
        print(f"{tok:8} median {med:.6g} | {cells}")
    if args.contracts:
        by_chain = {}
        for item in args.contracts.split(","):
            chain, addr = item.split(":", 1)
            by_chain.setdefault(chain, []).append(addr)
        for chain, addrs in by_chain.items():
            j = get(f"https://api.dexscreener.com/tokens/v1/{chain}/{','.join(addrs)}")
            pairs = j if isinstance(j, list) else []
            for addr in addrs:
                ps = [p for p in pairs if (p.get("baseToken") or {}).get("address", "").lower() == addr.lower()]
                ps.sort(key=lambda p: -float((p.get("liquidity") or {}).get("usd") or 0))
                for p in ps[:3]:
                    print(f"  {chain}:{addr[:10]} {p['baseToken']['symbol']:8} {p.get('dexId'):12} "
                          f"${float(p.get('priceUsd') or 0):.6g} liq ${float((p.get('liquidity') or {}).get('usd') or 0):,.0f} "
                          f"vol24 ${float((p.get('volume') or {}).get('h24') or 0):,.0f}")
            time.sleep(0.5)


if __name__ == "__main__":
    main()
