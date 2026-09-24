import json, time, urllib.request

EPS = ["https://bsc-dataseed.binance.org", "https://bsc-rpc.publicnode.com",
       "https://bsc.drpc.org", "https://1rpc.io/bnb", "https://bsc.blockrazor.xyz",
       "https://bsc-dataseed1.defibit.io", "https://rpc.ankr.com/bsc", "https://bsc.meowrpc.com"]


def call(ep, method, params):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(ep, body, {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
    t = time.time()
    r = json.load(urllib.request.urlopen(req, timeout=20))
    return r, time.time() - t


AKE = "0x4D3bF29Ba30f8Bfe4624e7678709afA195689c5D"
for ep in EPS:
    try:
        r, dt = call(ep, "eth_blockNumber", [])
        head = int(r["result"], 16)
        out = [f"head={head} {dt*1000:.0f}ms"]
        for span in (100, 1000, 5000):
            try:
                r, dt = call(ep, "eth_getLogs", [{"address": AKE, "fromBlock": hex(head - span), "toBlock": hex(head)}])
                if "result" in r:
                    out.append(f"span{span}: {len(r['result'])} logs {dt:.1f}s")
                else:
                    out.append(f"span{span}: ERR {str(r.get('error'))[:80]}")
            except Exception as e:
                out.append(f"span{span}: EXC {str(e)[:60]}")
        print(ep, " | ".join(out))
    except Exception as e:
        print(ep, "EXC", str(e)[:100])

ep = "https://bsc-rpc.publicnode.com"
r, _ = call(ep, "eth_getBlockByNumber", ["latest", False])
b = r["result"]
print("ts", int(b["timestamp"], 16), "mixHash", b["mixHash"], "ntx", len(b["transactions"]), "miner", b["miner"])
r2, _ = call(ep, "eth_getBlockByNumber", [hex(int(b["number"], 16) - 100), False])
print("100 blocks dt", int(b["timestamp"], 16) - int(r2["result"]["timestamp"], 16))
