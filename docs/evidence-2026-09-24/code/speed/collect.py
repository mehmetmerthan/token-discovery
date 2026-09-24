"""Collect Swap events of the pools over a block range, with their txs, receipts and blocks.

Read-only JSON-RPC against public BSC nodes. Usage:
  python collect.py OUTDIR FROM TO        (TO may be 'head'; FROM may be negative = head-N)
"""
import asyncio, json, os, sys, time
import aiohttp

EP = "https://bsc-rpc.publicnode.com"
POOLS = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "pools.json")))
WANT = ["AKE", "MUBARAK", "POP", "HANA", "UB"]
SWAP_UNI = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"
SWAP_PCS = "0x19b47279256b2a23a1665c810c8d55a1758940ee09377d4f8d26497a3577dc83"
SWAP_V2 = "0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822"
SYNC_V2 = "0x1c411e9a96e071241c2f21f7726b17ae89e3cab4c78be50e062b03a9fffbbad1"
CHUNK = 2000
ALT = ["https://bsc-dataseed1.binance.org", "https://bsc-dataseed2.binance.org", "https://bsc-dataseed3.binance.org", "https://bsc-dataseed4.binance.org", "https://bsc-dataseed1.defibit.io", "https://bsc-dataseed1.ninicoin.io"]


def s256(h):
    v = int(h, 16)
    return v - (1 << 256) if v >= 1 << 255 else v


class Rpc:
    def __init__(self, session):
        self.s = session
        self.sem = asyncio.Semaphore(6)
        self.n = 0

    async def batch(self, calls, ep=None):
        """calls: list of (method, params). Returns list of results (None on error)."""
        fixed = ep is not None or calls[0][0] in ("eth_getLogs", "eth_blockNumber")
        out = [None] * len(calls)
        pending = list(range(len(calls)))
        for attempt in range(8):
            if not pending:
                break
            if fixed:
                use = ep or EP
            else:
                self.k = getattr(self, "k", 0) + 1
                pool = ALT + [EP] if calls[0][0] == "eth_getBlockByNumber" else ALT
                use = pool[self.k % len(pool)]
            body = [{"jsonrpc": "2.0", "id": i, "method": calls[i][0], "params": calls[i][1]} for i in pending]
            try:
                async with self.sem:
                    async with self.s.post(use, json=body) as r:
                        self.n += 1
                        res = await r.json(content_type=None)
                if isinstance(res, dict):
                    raise RuntimeError(str(res)[:200])
                for item in res:
                    i = item.get("id")
                    if isinstance(i, int) and 0 <= i < len(calls) and item.get("result") is not None:
                        out[i] = item["result"]
                pending = [i for i in pending if out[i] is None]
            except Exception as e:  # noqa: BLE001
                print("batch retry", attempt, use, str(e)[:120], flush=True)
            if pending:
                await asyncio.sleep(0.5 + attempt)
        return out

    async def one(self, method, params):
        return (await self.batch([(method, params)]))[0]


async def main():
    outdir = sys.argv[1]
    os.makedirs(outdir, exist_ok=True)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
        rpc = Rpc(s)
        head = int(await rpc.one("eth_blockNumber", []), 16)
        to_b = head if sys.argv[3] == "head" else int(sys.argv[3])
        fr = int(sys.argv[2])
        fr_b = to_b + fr if fr < 0 else fr
        print("range", fr_b, to_b, to_b - fr_b, flush=True)
        # logs
        swaps = []
        addr_to_sym = {POOLS[k]["pair"].lower(): k for k in WANT}
        ranges = [(a, min(a + CHUNK - 1, to_b)) for a in range(fr_b, to_b + 1, CHUNK)]
        calls = []
        for sym in WANT:
            for a, b in ranges:
                calls.append(("eth_getLogs", [{"address": POOLS[sym]["pair"], "fromBlock": hex(a), "toBlock": hex(b)}]))
        res = []
        for i in range(0, len(calls), 4):
            res += await rpc.batch(calls[i:i + 4])
        missing = sum(1 for r in res if r is None)
        print("log chunks", len(calls), "missing", missing, flush=True)
        for r in res:
            for lg in r or []:
                t0 = lg["topics"][0]
                if t0 not in (SWAP_UNI, SWAP_PCS):
                    continue
                d = lg["data"][2:]
                w = [d[i:i + 64] for i in range(0, len(d), 64)]
                swaps.append({
                    "sym": addr_to_sym[lg["address"].lower()], "block": int(lg["blockNumber"], 16),
                    "txi": int(lg["transactionIndex"], 16), "logi": int(lg["logIndex"], 16),
                    "tx": lg["transactionHash"], "sender": "0x" + lg["topics"][1][-40:], "recipient": "0x" + lg["topics"][2][-40:],
                    "a0": s256(w[0]), "a1": s256(w[1]), "sqrtP": int(w[2], 16), "liq": int(w[3], 16), "tick": s256(w[4]),
                })
        swaps.sort(key=lambda x: (x["block"], x["txi"], x["logi"]))
        json.dump({"range": [fr_b, to_b], "swaps": swaps}, open(os.path.join(outdir, "swaps_only.json"), "w"))
        print("swaps", len(swaps), {k: sum(1 for x in swaps if x["sym"] == k) for k in WANT}, flush=True)
        # blocks
        blocks = sorted({x["block"] for x in swaps})
        binfo = {}
        B = 20
        async def get_blocks(chunk):
            r = await rpc.batch([("eth_getBlockByNumber", [hex(b), False]) for b in chunk])
            for b, v in zip(chunk, r):
                if v:
                    binfo[b] = {"ms": int(v["timestamp"], 16) * 1000 + int(v["mixHash"], 16) % 1000,
                                "ntx": len(v["transactions"]), "miner": v["miner"], "gasUsed": int(v["gasUsed"], 16)}
        await asyncio.gather(*(get_blocks(blocks[i:i + B]) for i in range(0, len(blocks), B)))
        print("blocks", len(binfo), "of", len(blocks), flush=True)
        # txs and receipts
        txs = sorted({x["tx"] for x in swaps})
        tinfo = {}
        async def get_txs(chunk):
            r = await rpc.batch([("eth_getTransactionByHash", [h]) for h in chunk] + [("eth_getTransactionReceipt", [h]) for h in chunk])
            n = len(chunk)
            for h, t, rc in zip(chunk, r[:n], r[n:]):
                if not t:
                    continue
                info = {"from": t["from"].lower(), "to": (t.get("to") or "").lower(), "gasPrice": int(t["gasPrice"], 16),
                        "type": int(t.get("type", "0x0"), 16), "nonce": int(t["nonce"], 16), "sel": t["input"][:10],
                        "inlen": (len(t["input"]) - 2) // 2, "value": int(t["value"], 16)}
                if rc:
                    pools_touched = set()
                    for lg in rc["logs"]:
                        if lg["topics"] and lg["topics"][0] in (SWAP_UNI, SWAP_PCS, SWAP_V2):
                            pools_touched.add(lg["address"].lower())
                    info.update({"gasUsed": int(rc["gasUsed"], 16), "status": int(rc["status"], 16),
                                 "nlogs": len(rc["logs"]), "npools": len(pools_touched),
                                 "pools": sorted(pools_touched)[:12]})
                tinfo[h] = info
        await asyncio.gather(*(get_txs(txs[i:i + 10]) for i in range(0, len(txs), 10)))
        print("txs", len(tinfo), "of", len(txs), flush=True)
        # code of tx.to, tx.from, swap sender
        addrs = sorted({v["to"] for v in tinfo.values() if v["to"]} | {v["from"] for v in tinfo.values()} | {x["sender"].lower() for x in swaps})
        code = {}
        async def get_code(chunk):
            r = await rpc.batch([("eth_getCode", [a, "latest"]) for a in chunk])
            for a, c in zip(chunk, r):
                code[a] = c if c is not None else "?"
        await asyncio.gather(*(get_code(addrs[i:i + 25]) for i in range(0, len(addrs), 25)))
        codeinfo = {a: {"len": (len(c) - 2) // 2 if c != "?" else -1, "prefix": c[:50] if c != "?" else "?"} for a, c in code.items()}
        json.dump({"range": [fr_b, to_b], "swaps": swaps, "blocks": {str(k): v for k, v in binfo.items()}, "txs": tinfo, "code": codeinfo},
                  open(os.path.join(outdir, "collected.json"), "w"))
        print("done, requests", rpc.n, flush=True)


asyncio.run(main())
