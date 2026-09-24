"""Fetch every perp venue's full instrument list and look for the seven tokens."""

import json
from concurrent.futures import ThreadPoolExecutor

from common import PREFIXES, TOKENS, get

LISTS = {
    "binance": ("https://fapi.binance.com/fapi/v1/exchangeInfo", None),
    "bybit": ("https://api.bybit.com/v5/market/instruments-info", {"category": "linear", "limit": "1000"}),
    "okx": ("https://www.okx.com/api/v5/public/instruments", {"instType": "SWAP"}),
    "gate": ("https://api.gateio.ws/api/v4/futures/usdt/contracts", None),
    "mexc": ("https://contract.mexc.com/api/v1/contract/detail", None),
    "bitget": ("https://api.bitget.com/api/v2/mix/market/contracts", {"productType": "USDT-FUTURES"}),
    "kucoinf": ("https://api-futures.kucoin.com/api/v1/contracts/active", None),
    "htx": ("https://api.hbdm.com/linear-swap-api/v1/swap_contract_info", None),
    "bingx": ("https://open-api.bingx.com/openApi/swap/v2/quote/contracts", None),
}


def rows(venue, d):
    """(symbol, base, quote, status, raw) for every instrument."""
    out = []
    if venue == "binance":
        for s in d.get("symbols", []):
            out.append((s["symbol"], s["baseAsset"], s["quoteAsset"], s.get("status"), s))
    elif venue == "bybit":
        for s in d["result"]["list"]:
            out.append((s["symbol"], s["baseCoin"], s["quoteCoin"], s.get("status"), s))
        # bybit paginates
    elif venue == "okx":
        for s in d["data"]:
            base, quote = s["uly"].split("-")[0], s["settleCcy"]
            out.append((s["instId"], base, quote, s.get("state"), s))
    elif venue == "gate":
        for s in d:
            base, quote = s["name"].split("_")
            out.append((s["name"], base, quote, s.get("status", "trading" if not s.get("in_delisting") else "delisting"), s))
    elif venue == "mexc":
        for s in d["data"]:
            out.append((s["symbol"], s["baseCoin"], s["quoteCoin"], s.get("state"), s))
    elif venue == "bitget":
        for s in d["data"]:
            out.append((s["symbol"], s["baseCoin"], s["quoteCoin"], s.get("symbolStatus"), s))
    elif venue == "kucoinf":
        for s in d["data"]:
            out.append((s["symbol"], s["baseCurrency"], s["quoteCurrency"], s.get("status"), s))
    elif venue == "htx":
        for s in d["data"]:
            out.append((s["contract_code"], s["symbol"], s.get("trade_partition", "USDT"), s.get("contract_status"), s))
    elif venue == "bingx":
        for s in d["data"]:
            base, quote = s["symbol"].split("-")
            out.append((s["symbol"], base, quote, s.get("status"), s))
    return out


def fetch(venue):
    url, params = LISTS[venue]
    d = get(url, params, save=f"instruments_{venue}.json")
    if "_error" in d:
        return venue, d, []
    r = rows(venue, d)
    if venue == "bybit":
        cursor = d["result"].get("nextPageCursor")
        while cursor:
            p = dict(params, cursor=cursor)
            d2 = get(url, p)
            r += rows(venue, d2)
            cursor = d2["result"].get("nextPageCursor")
    return venue, None, r


def main():
    wanted = {}
    for t in TOKENS:
        for p in PREFIXES:
            wanted[(p + t).upper()] = t
    with ThreadPoolExecutor(9) as ex:
        results = list(ex.map(fetch, LISTS))
    hits = []
    summary = {}
    for venue, err, r in results:
        summary[venue] = err or len(r)
        for sym, base, quote, status, raw in r:
            if base.upper() in wanted and quote.upper() in ("USDT", "USD"):
                hits.append({"venue": venue, "token": wanted[base.upper()], "symbol": sym, "base": base,
                             "quote": quote, "status": status, "raw": raw})
    print(json.dumps(summary, indent=1))
    for h in hits:
        print(h["venue"], h["token"], h["symbol"], h["base"], h["quote"], h["status"])
    with open("hits.json", "w") as fh:
        json.dump(hits, fh, indent=1)


if __name__ == "__main__":
    main()
