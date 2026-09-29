"""Token order, decimals and kind of every EVM route pool (read-only Multicall3),
so the replay can turn a row's recorded in-range liquidity L into the base
token's in-range virtual reserve for recordings made before the audit4 recorder
wrote it.

    venv/Scripts/python.exe audit4/data/pool_meta.py SPECS.json [...] --out audit4/data/pool_meta.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

import aiohttp

for _secret in ("ARBSIM_EVM_PRIVATE_KEY", "KUCOIN_API_KEY", "KUCOIN_API_SECRET", "KUCOIN_API_PASSPHRASE"):
    os.environ.pop(_secret, None)

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "audit4" / "recorder"))
from record import RPCS, SEL, Chain  # noqa: E402


def _u(b):
    return int.from_bytes(b[:32], "big")


async def main_async(a):
    specs = []
    for f in a.specs:
        specs += json.loads(Path(f).read_text(encoding="utf-8"))
    out = {}
    by_chain = {}
    for s in specs:
        if s["chain"] not in RPCS:
            continue
        p = s["pool"].lower()
        if len(p) == 66 and s.get("v4_currency0"):
            out[f"{s['chain']}|{p}"] = {"token0": s["v4_currency0"].lower(), "token1": s["v4_currency1"].lower(),
                                        "d0": int(s["v4_decimals0"]), "d1": int(s["v4_decimals1"]), "kind": "v4"}
        elif len(p) == 42:
            by_chain.setdefault(s["chain"], set()).add(p)
    async with aiohttp.ClientSession(headers={"User-Agent": "audit4/1.0"}) as session:
        for chain, pools in sorted(by_chain.items()):
            ch = Chain(session, chain)
            pools = sorted(pools)
            for i in range(0, len(pools), 150):
                chunk = pools[i: i + 150]
                calls = []
                for p in chunk:
                    calls += [(p, SEL["token0"]), (p, SEL["token1"]), (p, SEL["slot0"])]
                res = await ch.multicall(calls)
                toks = set()
                tmp = {}
                for k, p in enumerate(chunk):
                    (o0, b0), (o1, b1), (os_, bs) = res[3 * k: 3 * k + 3]
                    if o0 and o1 and len(b0) >= 32 and len(b1) >= 32:
                        t0, t1 = "0x" + b0[12:32].hex(), "0x" + b1[12:32].hex()
                        tmp[p] = (t0, t1, "v3" if (os_ and len(bs) >= 64) else "v2")
                        toks |= {t0, t1}
                toks = sorted(toks)
                dres = await ch.multicall([(t, SEL["decimals"]) for t in toks])
                dec = {t: _u(b) for t, (ok, b) in zip(toks, dres) if ok and len(b) >= 32}
                for p, (t0, t1, kind) in tmp.items():
                    out[f"{chain}|{p}"] = {"token0": t0, "token1": t1, "d0": dec.get(t0, 18), "d1": dec.get(t1, 18),
                                           "kind": kind}
            print(f"{chain}: {sum(1 for k in out if k.startswith(chain + '|'))} pools")
    Path(a.out).write_text(json.dumps(out, indent=0), encoding="utf-8")
    print(f"{len(out)} pools -> {a.out}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("specs", nargs="+")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main_async(a))


if __name__ == "__main__":
    main()
