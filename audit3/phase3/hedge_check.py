"""Phase 3: can the token half of a route be hedged? Public listings only.

For each token symbol: is there a USDT-margined perpetual on Binance, Bybit,
OKX, Gate, Bitget, MEXC, KuCoin Futures, HTX, BingX or Hyperliquid, and
does its price agree with the token's KuCoin spot price within 5% (a same
symbol can be a different asset)? One instrument-list request per venue.

    python audit3/phase3/hedge_check.py POP WOD FLOKI Q PAAL > audit3/phase3/hedge.txt
"""

from __future__ import annotations

import json
import sys
import urllib.request


def get(url, data=None):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "audit3/1.0",
                                                         "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read().decode())


def spot_prices(symbols):
    out = {}
    tick = get("https://api.kucoin.com/api/v1/market/allTickers")["data"]["ticker"]
    for t in tick:
        s = t["symbol"]
        if s.endswith("-USDT") and s[:-5] in symbols and t.get("last"):
            out[s[:-5]] = float(t["last"])
    return out


def listings():
    venues = {}

    def safe(name, fn):
        try:
            venues[name] = fn()
        except Exception as exc:  # noqa: BLE001
            venues[name] = {"__error__": repr(exc)[:120]}

    def binance():
        info = get("https://fapi.binance.com/fapi/v1/exchangeInfo")
        prices = {p["symbol"]: float(p["price"]) for p in get("https://fapi.binance.com/fapi/v1/ticker/price")}
        return {s["baseAsset"]: prices.get(s["symbol"]) for s in info["symbols"]
                if s["quoteAsset"] == "USDT" and s["contractType"] == "PERPETUAL" and s["status"] == "TRADING"}

    def bybit():
        out, cursor = {}, ""
        tick = {t["symbol"]: float(t["lastPrice"]) for t in
                get("https://api.bybit.com/v5/market/tickers?category=linear")["result"]["list"]}
        while True:
            j = get(f"https://api.bybit.com/v5/market/instruments-info?category=linear&limit=1000&cursor={cursor}")
            for s in j["result"]["list"]:
                if s.get("quoteCoin") == "USDT" and s.get("contractType") == "LinearPerpetual" and s.get("status") == "Trading":
                    out[s["baseCoin"]] = tick.get(s["symbol"])
            cursor = j["result"].get("nextPageCursor") or ""
            if not cursor:
                return out

    def okx():
        tick = {t["instId"]: float(t["last"] or 0) for t in
                get("https://www.okx.com/api/v5/market/tickers?instType=SWAP")["data"]}
        return {s["ctValCcy"]: tick.get(s["instId"]) for s in
                get("https://www.okx.com/api/v5/public/instruments?instType=SWAP")["data"]
                if s["settleCcy"] == "USDT" and s["state"] == "live"}

    def gate():
        return {c["name"].split("_")[0]: float(c.get("last_price") or 0) for c in
                get("https://api.gateio.ws/api/v4/futures/usdt/contracts") if not c.get("in_delisting")}

    def bitget():
        tick = {t["symbol"]: float(t["lastPr"]) for t in
                get("https://api.bitget.com/api/v2/mix/market/tickers?productType=USDT-FUTURES")["data"]}
        return {c["baseCoin"]: tick.get(c["symbol"]) for c in
                get("https://api.bitget.com/api/v2/mix/market/contracts?productType=USDT-FUTURES")["data"]
                if c.get("symbolStatus") == "normal"}

    def mexc():
        tick = {t["symbol"]: float(t["lastPrice"]) for t in get("https://contract.mexc.com/api/v1/contract/ticker")["data"]}
        return {c["baseCoin"]: tick.get(c["symbol"]) for c in get("https://contract.mexc.com/api/v1/contract/detail")["data"]
                if c.get("quoteCoin") == "USDT" and c.get("state") == 0}

    def kucoin_futures():
        return {("BTC" if c["baseCurrency"] == "XBT" else c["baseCurrency"]): float(c.get("lastTradePrice") or 0)
                for c in get("https://api-futures.kucoin.com/api/v1/contracts/active")["data"]
                if c.get("quoteCurrency") == "USDT" and c.get("isInverse") is False}

    def htx():
        tick = {t["contract_code"]: float(t.get("close") or 0) for t in
                get("https://api.hbdm.com/linear-swap-ex/market/detail/batch_merged")["ticks"]}
        return {c["symbol"]: tick.get(c["contract_code"]) for c in
                get("https://api.hbdm.com/linear-swap-api/v1/swap_contract_info")["data"]
                if c.get("contract_status") == 1 and c.get("trade_partition") == "USDT"}

    def bingx():
        tick = {t["symbol"]: float(t.get("lastPrice") or 0) for t in
                get("https://open-api.bingx.com/openApi/swap/v2/quote/ticker")["data"]}
        return {c["asset"]: tick.get(c["symbol"]) for c in
                get("https://open-api.bingx.com/openApi/swap/v2/quote/contracts")["data"] if c.get("status") == 1}

    def hyperliquid():
        meta, ctx = get("https://api.hyperliquid.xyz/info", json.dumps({"type": "metaAndAssetCtxs"}).encode())
        return {u["name"]: float(c.get("markPx") or 0) for u, c in zip(meta["universe"], ctx)
                if not u.get("isDelisted")}

    for name, fn in (("binance", binance), ("bybit", bybit), ("okx", okx), ("gate", gate),
                     ("bitget", bitget), ("mexc", mexc), ("kucoin_futures", kucoin_futures),
                     ("htx", htx), ("bingx", bingx), ("hyperliquid", hyperliquid)):
        safe(name, fn)
    return venues


def main(symbols):
    symbols = [s.upper() for s in symbols]
    spot = spot_prices(set(symbols))
    venues = listings()
    total = sum(len(v) for v in venues.values() if "__error__" not in v)
    print(f"perpetual listings read: {total:,} across {len(venues)} venues; errors: "
          f"{ {k: v['__error__'] for k, v in venues.items() if '__error__' in v} }")
    for s in symbols:
        hits = []
        for name, lst in venues.items():
            if "__error__" in lst:
                continue
            for key in (s, f"1000{s}", f"k{s}", f"1000000{s}"):
                if key in lst:
                    px = lst[key]
                    scale = 1000 if key.startswith("1000") and not key.startswith("1000000") else (
                        1_000_000 if key.startswith("1000000") else (1000 if key.startswith("k") else 1))
                    ref = spot.get(s)
                    agree = None if not px or not ref else abs(px / scale / ref - 1) < 0.05
                    hits.append(f"{name}:{key}{'' if agree is None else (' same asset' if agree else ' DIFFERENT PRICE')}")
        print(f"{s:10} spot {spot.get(s)}  perps: {', '.join(hits) if hits else 'none'}")


if __name__ == "__main__":
    main(sys.argv[1:] or ["POP", "WOD"])
