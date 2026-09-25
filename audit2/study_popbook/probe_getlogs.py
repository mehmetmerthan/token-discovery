"""eth_getLogs probe: which public BSC node answers, for one block range.  One request
per node, one second apart, read only.

    venv\\Scripts\\python.exe audit2/study_popbook/probe_getlogs.py 123950114 123950614
"""
import asyncio
import json
import sys
import time

import aiohttp

POOL = "0xE5ce5bc4785CD2a246151364f5A190ceE3FDb142"
NODES = [
    "https://bsc-rpc.publicnode.com",
    "https://bsc-dataseed1.defibit.io",
    "https://bsc-dataseed1.ninicoin.io",
    "https://bsc-dataseed1.binance.org",
    "https://bsc.drpc.org",
    "https://1rpc.io/bnb",
    "https://bsc.meowrpc.com",
]


async def main():
    lo, hi = int(sys.argv[1]), int(sys.argv[2])
    payload = {"jsonrpc": "2.0", "id": 1, "method": "eth_getLogs", "params": [{"address": POOL, "fromBlock": hex(lo), "toBlock": hex(hi)}]}
    async with aiohttp.ClientSession() as session:
        for url in NODES:
            started = time.time()
            try:
                async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=20)) as response:
                    status = response.status
                    text = await response.text()
                try:
                    body = json.loads(text)
                except json.JSONDecodeError:
                    body = {"error": text[:120]}
                if "error" in body:
                    print(f"{url}: HTTP {status} error {body['error']} ({time.time() - started:.1f} s)", flush=True)
                else:
                    print(f"{url}: {len(body['result'])} logs in {lo}..{hi} ({time.time() - started:.1f} s)", flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"{url}: exception {exc!r}", flush=True)
            await asyncio.sleep(1.0)


if __name__ == "__main__":
    asyncio.run(main())
