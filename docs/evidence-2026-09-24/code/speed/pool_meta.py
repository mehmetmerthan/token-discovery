import json, os, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
POOLS = json.load(open(os.path.join(HERE, "pools.json")))
EP = "https://bsc-dataseed1.binance.org"


def call(to, data):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [{"to": to, "data": data}, "latest"]}).encode()
    r = json.load(urllib.request.urlopen(urllib.request.Request(EP, body, {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}), timeout=20))
    return r["result"]


meta = {}
for sym in ["AKE", "MUBARAK", "POP", "HANA", "UB"]:
    p = POOLS[sym]["pair"]
    t0 = "0x" + call(p, "0x0dfe1681")[-40:]
    t1 = "0x" + call(p, "0xd21220a7")[-40:]
    fee = int(call(p, "0xddca3f43"), 16)
    d0 = int(call(t0, "0x313ce567"), 16)
    d1 = int(call(t1, "0x313ce567"), 16)
    base_is_0 = t0.lower() == POOLS[sym]["base"].lower()
    meta[sym] = {"pair": p, "token0": t0, "token1": t1, "fee_ppm": fee, "d0": d0, "d1": d1, "base_is_token0": base_is_0,
                 "quote": POOLS[sym]["quote_sym"]}
    print(sym, meta[sym])
json.dump(meta, open(os.path.join(HERE, "meta.json"), "w"), indent=1)
