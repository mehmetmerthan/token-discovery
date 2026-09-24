import json, urllib.request

PREFIX = {
    "UB": "0x916F992D", "AKE": "0x4D3bF29B", "MUBARAK": "0x90A54475",
    "HANA": "0xd21bc229", "POP": "0xE5ce5bc4", "TOKEN": "0x05616b7B", "AIOZ": "0x80968a47",
}
out = {}
for sym, pre in PREFIX.items():
    url = f"https://api.dexscreener.com/latest/dex/search?q={sym}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    data = json.load(urllib.request.urlopen(req, timeout=20))
    hit = None
    for p in data.get("pairs") or []:
        if p.get("chainId") == "bsc" and p["pairAddress"].lower().startswith(pre.lower()):
            hit = p
            break
    if hit:
        out[sym] = {
            "pair": hit["pairAddress"], "dex": hit["dexId"], "labels": hit.get("labels"),
            "base": hit["baseToken"]["address"], "quote": hit["quoteToken"]["address"],
            "quote_sym": hit["quoteToken"]["symbol"], "liq": (hit.get("liquidity") or {}).get("usd"),
            "vol24": (hit.get("volume") or {}).get("h24"), "txns24": (hit.get("txns") or {}).get("h24"),
        }
    else:
        out[sym] = None
    print(sym, json.dumps(out[sym]))
json.dump(out, open(__file__.replace("find_pools.py", "pools.json"), "w"), indent=1)
