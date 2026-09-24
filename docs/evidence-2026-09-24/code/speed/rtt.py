"""Round-trip times from this machine to KuCoin and to BSC relays/builders' public RPCs (read-only calls)."""
import asyncio, time
from statistics import median
import aiohttp

TARGETS = {
    "KuCoin REST": ("GET", "https://api.kucoin.com/api/v1/timestamp", None),
    "publicnode": ("POST", "https://bsc-rpc.publicnode.com", {"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}),
    "binance dataseed": ("POST", "https://bsc-dataseed.binance.org", {"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}),
    "48Club rpc": ("POST", "https://rpc-bsc.48.club", {"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}),
    "BlockRazor rpc": ("POST", "https://bsc.blockrazor.xyz", {"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}),
    "bloXroute bsc": ("POST", "https://bsc.rpc.blxrbdn.com", {"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}),
}


async def main():
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as s:
        for name, (m, url, body) in TARGETS.items():
            rtts = []
            for i in range(8):
                t = time.perf_counter()
                try:
                    if m == "GET":
                        async with s.get(url) as r:
                            await r.read()
                    else:
                        async with s.post(url, json=body) as r:
                            await r.read()
                    if i > 0:  # first includes TLS handshake
                        rtts.append((time.perf_counter() - t) * 1000)
                except Exception as e:  # noqa: BLE001
                    rtts.append(float("nan"))
                    err = str(e)[:60]
                await asyncio.sleep(0.2)
            ok = [x for x in rtts if x == x]
            print(f"{name:18} request round trip median {median(ok):.0f} ms, min {min(ok):.0f} ms" if ok else f"{name:18} unreachable")


asyncio.run(main())
