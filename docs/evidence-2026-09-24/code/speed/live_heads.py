"""Record when each new BSC block is first visible on public RPC endpoints (read-only)."""
import asyncio, json, sys, time
import aiohttp

EPS = ["https://bsc-rpc.publicnode.com", "https://bsc-dataseed.binance.org"]
DURATION = float(sys.argv[1]) if len(sys.argv) > 1 else 2700
OUT = sys.argv[2] if len(sys.argv) > 2 else "heads_live.jsonl"


async def poll(session, ep, fh, deadline):
    last = 0
    body = {"jsonrpc": "2.0", "id": 1, "method": "eth_getBlockByNumber", "params": ["latest", False]}
    while time.time() < deadline:
        t0 = time.time()
        try:
            async with session.post(ep, json=body) as r:
                res = (await r.json())["result"]
            t1 = time.time()
            n = int(res["number"], 16)
            if n > last:
                ms = int(res["timestamp"], 16) * 1000 + (int(res["mixHash"], 16) % 1000)
                fh.write(json.dumps({"ep": ep, "block": n, "sent": round(t0, 4), "rt": round(t1, 4), "block_ms": ms,
                                     "ntx": len(res["transactions"]), "miner": res["miner"]}) + "\n")
                last = n
        except Exception as e:  # noqa: BLE001
            fh.write(json.dumps({"ep": ep, "err": str(e)[:120], "rt": time.time()}) + "\n")
            await asyncio.sleep(0.5)
        await asyncio.sleep(max(0.0, 0.1 - (time.time() - t0)))


async def main():
    deadline = time.time() + DURATION
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as s:
        with open(OUT, "a") as fh:
            await asyncio.gather(*(poll(s, ep, fh, deadline) for ep in EPS))


asyncio.run(main())
