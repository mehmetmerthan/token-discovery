"""Read every route pool's swap fee from the chain (read-only eth_call via Multicall3).

* V3-style pools (Uniswap/PancakeSwap/Sushi V3, Aerodrome Slipstream): fee() in
  hundredths of a basis point;
* Solidly-style V2 pools (Aerodrome/Velodrome): stable() and
  factory().getFee(pool, stable) in basis points;
* Uniswap V4 pools (pool id): StateView.getSlot0 -> protocolFee (12 bits per
  direction) and lpFee, in pips;
* plain V2 forks: no on-chain fee; the protocol constant in the spec is kept.

    venv/Scripts/python.exe audit4/data/pool_fees.py SPECS.json [SPECS2.json ...] --out audit4/data/pool_fees.json

Output: {"chain|pool": {"fee_bps": x, "kind": ..., "spec_fee_bps": y, "read_at": t}} for every pool read.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

import aiohttp
from eth_abi import decode, encode

for _secret in ("ARBSIM_EVM_PRIVATE_KEY", "KUCOIN_API_KEY", "KUCOIN_API_SECRET", "KUCOIN_API_PASSPHRASE"):
    os.environ.pop(_secret, None)

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "audit4" / "recorder"))
from record import MULTICALL3, RPCS, STATEVIEW, Chain  # noqa: E402

FEE = bytes.fromhex("ddca3f43")          # fee()
STABLE = bytes.fromhex("22be3de1")       # stable()
FACTORY = bytes.fromhex("c45a0155")      # factory()
GETFEE = bytes.fromhex("cc56b2c5")       # getFee(address,bool)
V4_SLOT0 = bytes.fromhex("c815641c")     # StateView.getSlot0(bytes32)


def _u(b, i=0):
    return int.from_bytes(b[32 * i: 32 * (i + 1)], "big")


async def read_chain(session, chain, pools):
    ch = Chain(session, chain)
    out = {}
    v2v3 = [p for p in pools if len(p) == 42]
    v4 = [p for p in pools if len(p) == 66]
    for i in range(0, len(v2v3), 150):
        chunk = v2v3[i: i + 150]
        calls = []
        for p in chunk:
            calls += [(p, FEE), (p, STABLE), (p, FACTORY)]
        res = await ch.multicall(calls)
        solid = []
        for k, p in enumerate(chunk):
            (fok, fb), (sok, sb), (aok, ab) = res[3 * k: 3 * k + 3]
            if fok and len(fb) >= 32 and _u(fb) < 1_000_000:
                out[p] = {"fee_bps": _u(fb) / 100.0, "kind": "v3_fee"}
            elif sok and len(sb) >= 32 and aok and len(ab) >= 32:
                solid.append((p, bool(_u(sb)), "0x" + ab[12:32].hex()))
            else:
                out[p] = {"fee_bps": None, "kind": "v2_constant"}
        if solid:
            calls = [(fac, GETFEE + encode(["address", "bool"], [p, st])) for p, st, fac in solid]
            res = await ch.multicall(calls)
            for (p, st, fac), (ok, b) in zip(solid, res):
                if ok and len(b) >= 32:
                    out[p] = {"fee_bps": float(_u(b)), "kind": "solidly_stable" if st else "solidly_volatile",
                              "factory": fac}
                else:
                    out[p] = {"fee_bps": None, "kind": "solidly_unknown", "stable": st}
    if v4 and chain in STATEVIEW:
        calls = [(STATEVIEW[chain], V4_SLOT0 + bytes.fromhex(p[2:])) for p in v4]
        res = await ch.multicall(calls)
        for p, (ok, b) in zip(v4, res):
            if ok and len(b) >= 128:
                protocol = _u(b, 2)
                lp = _u(b, 3)
                p01, p10 = protocol & 0xFFF, protocol >> 12
                pf = max(p01, p10)
                total = pf + lp - pf * lp / 1_000_000
                out[p] = {"fee_bps": total / 100.0, "kind": "v4", "lp_pips": lp, "protocol_pips": [p01, p10]}
            else:
                out[p] = {"fee_bps": None, "kind": "v4_unreadable"}
    return out


async def main_async(a):
    specs = []
    for f in a.specs:
        specs += json.loads(Path(f).read_text(encoding="utf-8"))
    by_chain = {}
    spec_fee = {}
    for s in specs:
        if s["chain"] not in RPCS:
            continue
        p = s["pool"].lower()
        by_chain.setdefault(s["chain"], set()).add(p)
        spec_fee.setdefault(f"{s['chain']}|{p}", set()).add(float(s.get("fee_bps") or 0.0))
    out = {}
    async with aiohttp.ClientSession(headers={"User-Agent": "audit4/1.0"}) as session:
        for chain, pools in sorted(by_chain.items()):
            try:
                res = await read_chain(session, chain, sorted(pools))
            except Exception as exc:  # noqa: BLE001
                print(f"{chain}: failed {exc!r}")
                continue
            for p, v in res.items():
                k = f"{chain}|{p}"
                v["spec_fee_bps"] = sorted(spec_fee.get(k, []))
                v["read_at"] = time.time()
                out[k] = v
            print(f"{chain}: {len(res)} pools")
    Path(a.out).write_text(json.dumps(out, indent=0), encoding="utf-8")
    diff = [(k, v["fee_bps"], v["spec_fee_bps"]) for k, v in out.items()
            if v.get("fee_bps") is not None and any(abs(v["fee_bps"] - x) > 0.5 for x in v["spec_fee_bps"])]
    print(f"{len(out)} pools; {len(diff)} differ from a spec by > 0.5 bps")
    for k, f, sf in sorted(diff, key=lambda x: -(x[1] - min(x[2]))):
        print(f"  {k}: chain {f:.2f} bps, spec {sf}")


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
