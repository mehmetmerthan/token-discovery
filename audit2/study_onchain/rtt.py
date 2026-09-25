"""Part C: round-trip time from this machine to the public BSC nodes and to api.kucoin.com.

10 samples each, sequential, one keep-alive session per host; the first sample includes
the TCP+TLS handshake and is reported separately. Also 10 bare TCP-connect samples to
port 443 (no TLS) as the network floor. Output: rtt.json + stdout table.
"""
import json
import socket
import statistics
import sys
import time
import urllib.parse

import aiohttp
import asyncio

BSC = [
    "https://bsc-dataseed.binance.org",
    "https://bsc-dataseed1.defibit.io",
    "https://bsc-rpc.publicnode.com",
]
KUCOIN = "https://api.kucoin.com/api/v1/timestamp"
N = 10


def tcp_connect_ms(host, port=443, n=N):
    out = []
    for _ in range(n):
        t0 = time.perf_counter()
        try:
            s = socket.create_connection((host, port), timeout=10)
            s.close()
            out.append((time.perf_counter() - t0) * 1000)
        except Exception as e:  # noqa: BLE001
            out.append(None)
        time.sleep(0.5)
    return out


async def http_samples(session, url, method, body=None, n=N):
    out = []
    for _ in range(n):
        t0 = time.perf_counter()
        try:
            if method == "POST":
                async with session.post(url, json=body, timeout=aiohttp.ClientTimeout(total=15)) as r:
                    await r.read()
                    ok = r.status == 200
            else:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as r:
                    await r.read()
                    ok = r.status == 200
            out.append((time.perf_counter() - t0) * 1000 if ok else None)
        except Exception:  # noqa: BLE001
            out.append(None)
        await asyncio.sleep(0.5)
    return out


def summarise(samples):
    good = [s for s in samples if s is not None]
    if not good:
        return {"n_ok": 0}
    rest = good[1:] if len(good) > 1 else good
    return {
        "n_ok": len(good),
        "first_ms": round(good[0], 1),
        "min_ms": round(min(rest), 1),
        "median_ms": round(statistics.median(rest), 1),
        "max_ms": round(max(rest), 1),
        "samples_ms": [round(s, 1) for s in good],
    }


async def main():
    res = {"started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "hosts": {}}
    async with aiohttp.ClientSession() as session:
        for url in BSC:
            host = urllib.parse.urlparse(url).hostname
            body = {"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}
            http = await http_samples(session, url, "POST", body)
            tcp = tcp_connect_ms(host)
            res["hosts"][host] = {"http_eth_blockNumber": summarise(http), "tcp_connect_443": summarise(tcp)}
        host = "api.kucoin.com"
        http = await http_samples(session, KUCOIN, "GET")
        tcp = tcp_connect_ms(host)
        res["hosts"][host] = {"http_get_timestamp": summarise(http), "tcp_connect_443": summarise(tcp)}
    with open(sys.argv[1], "w") as f:
        json.dump(res, f, indent=1)
    for h, d in res["hosts"].items():
        for k, v in d.items():
            print(f"{h:28s} {k:22s} ok={v.get('n_ok')} first={v.get('first_ms')} min={v.get('min_ms')} med={v.get('median_ms')} max={v.get('max_ms')}")


if __name__ == "__main__":
    asyncio.run(main())
