"""Other spot venues: CoinGecko by contract, direct venue tickers, DEX pool price."""

import json
import time

from common import TOKENS, f, get

CONTRACTS = {
    "POP": "0xa3cfb853339b77f385b994799b015cb04b208fe6",
    "HANA": "0x6261963ebe9ff014aad10ecc3b0238d4d04e8353",
    "UB": "0x40b8129b786d766267a7a118cf8c07e31cdb6fde",
    "AKE": "0x2c3a8ee94ddd97244a93bc48298f97d2c412f7db",
    "MUBARAK": "0x5c85d6c6825ab4032337f11ee92a72df936b46f6",
    "AIOZ": "0x33d08d8c7a168333a85285a68c0042b39fc3741d",
    "TOKEN": "0x4507cef57c46789ef8d1a19ea45f4216bae2b528",
}


def refs():
    """Raw reference payloads searched for each contract string (identity by contract)."""
    urls = {
        "gate": "https://api.gateio.ws/api/v4/spot/currencies",
        "bitget": "https://api.bitget.com/api/v2/spot/public/coins",
        "mexc": "https://api.mexc.com/api/v3/exchangeInfo",
        "htx": "https://api.huobi.pro/v2/reference/currencies",
        "kucoin": "https://api.kucoin.com/api/v3/currencies",
    }
    out = {}
    for v, u in urls.items():
        d = get(u, save=f"spotref_{v}.json")
        out[v] = json.dumps(d).lower()
    return out


def tickers():
    t = {}
    d = get("https://api.kucoin.com/api/v1/market/allTickers")
    t["kucoin"] = {x["symbol"].split("-")[0]: (f(x["last"]), f(x["volValue"])) for x in d["data"]["ticker"] if x["symbol"].endswith("-USDT")}
    d = get("https://api.binance.com/api/v3/ticker/24hr")
    t["binance"] = {x["symbol"][:-4]: (f(x["lastPrice"]), f(x["quoteVolume"])) for x in d if x["symbol"].endswith("USDT")} if isinstance(d, list) else {}
    d = get("https://api.bybit.com/v5/market/tickers", {"category": "spot"})
    t["bybit"] = {x["symbol"][:-4]: (f(x["lastPrice"]), f(x["turnover24h"])) for x in d["result"]["list"] if x["symbol"].endswith("USDT")}
    d = get("https://www.okx.com/api/v5/market/tickers", {"instType": "SPOT"})
    t["okx"] = {x["instId"][:-5]: (f(x["last"]), f(x["volCcy24h"])) for x in d["data"] if x["instId"].endswith("-USDT")}
    d = get("https://api.gateio.ws/api/v4/spot/tickers")
    t["gate"] = {x["currency_pair"][:-5]: (f(x["last"]), f(x["quote_volume"])) for x in d if x["currency_pair"].endswith("_USDT")}
    d = get("https://api.mexc.com/api/v3/ticker/24hr")
    t["mexc"] = {x["symbol"][:-4]: (f(x["lastPrice"]), f(x["quoteVolume"])) for x in d if x["symbol"].endswith("USDT")}
    d = get("https://api.bitget.com/api/v2/spot/market/tickers")
    t["bitget"] = {x["symbol"][:-4]: (f(x["lastPr"]), f(x["quoteVolume"])) for x in d["data"] if x["symbol"].endswith("USDT")}
    d = get("https://api.huobi.pro/market/tickers")
    t["htx"] = {x["symbol"][:-4].upper(): (f(x["close"]), f(x["vol"])) for x in d["data"] if x["symbol"].endswith("usdt")}
    d = get("https://open-api.bingx.com/openApi/spot/v1/ticker/24hr", {"timestamp": int(time.time() * 1000)})
    t["bingx"] = {x["symbol"][:-5]: (f(x["lastPrice"]), f(x["quoteVolume"])) for x in d.get("data", []) if x["symbol"].endswith("-USDT")}
    return t


def main():
    rf = refs()
    tk = tickers()
    out = {}
    for tok in TOKENS:
        addr = CONTRACTS[tok]
        ds = get(f"https://api.dexscreener.com/latest/dex/tokens/{addr}", save=f"ds_{tok}.json")
        pairs = [p for p in ds.get("pairs") or [] if p["baseToken"]["address"].lower() == addr]
        pairs.sort(key=lambda p: -(p.get("liquidity") or {}).get("usd", 0))
        pools = [{"dex": p["dexId"], "labels": p.get("labels"), "chain": p["chainId"], "pair": p["pairAddress"],
                  "quote": p["quoteToken"]["symbol"], "price": f(p["priceUsd"]), "liq": (p.get("liquidity") or {}).get("usd"),
                  "vol24": (p.get("volume") or {}).get("h24")} for p in pairs[:5]]
        main_px = pools[0]["price"] if pools else None
        cg = get(f"https://api.coingecko.com/api/v3/coins/binance-smart-chain/contract/{addr}", save=f"cg_{tok}.json")
        time.sleep(3)
        cgt = []
        for x in cg.get("tickers", []):
            cgt.append({"market": x["market"]["name"], "base": x["base"], "target": x["target"],
                        "usd": x["converted_last"]["usd"], "vol_usd": x["converted_volume"]["usd"],
                        "stale": x.get("is_stale"), "anomaly": x.get("is_anomaly"), "trust": x.get("trust_score"),
                        "gap_vs_pool_pct": (x["converted_last"]["usd"] / main_px - 1) * 100 if main_px else None})
        direct = {}
        for v, table in tk.items():
            if tok in table:
                px, vol = table[tok]
                direct[v] = {"last": px, "vol_usd": vol * (px if v == "htx" and False else 1),
                             "gap_vs_pool_pct": (px / main_px - 1) * 100 if main_px and px else None,
                             "contract_in_ref": (addr in rf[v]) if v in rf else "no public contract"}
        out[tok] = {"contract": addr, "pools": pools, "coingecko_id": cg.get("id"), "coingecko_name": cg.get("name"),
                    "coingecko": cgt, "direct": direct}
        print("\n==", tok, addr, "cg:", cg.get("id"), cg.get("name"))
        for p in pools:
            print("  pool", p)
        for v, d in direct.items():
            print(f"  direct {v:8} last={d['last']:.6g} vol=${d['vol_usd']:,.0f} gap={d['gap_vs_pool_pct']:+.2f}% contract={d['contract_in_ref']}")
        for x in sorted(cgt, key=lambda x: -(x["vol_usd"] or 0)):
            print(f"  cg {x['market']:22} {x['base']}/{x['target']:6} ${x['usd']:.6g} vol=${x['vol_usd']:,.0f} gap={x['gap_vs_pool_pct'] if x['gap_vs_pool_pct'] is None else round(x['gap_vs_pool_pct'], 2)}% stale={x['stale']} trust={x['trust']}")
    json.dump(out, open("spot.json", "w"), indent=1)


if __name__ == "__main__":
    main()
