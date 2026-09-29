"""Which of a recording's V2-kind pools are Solidly/Aerodrome/Camelot *stable* pools (x3y+y3x curve), which the
recorder prices as a constant-product pool (r1/r0)? Also: pools the recorder cannot classify (Algebra
globalState pools and others), and V3-kind pools whose fee() differs from the spec fee.

    venv/Scripts/python.exe audit4/review/recorder/pool_flags.py audit3/recordings/b2/specs.json

Read-only: one resolve (the recorder's own PoolReader) and two Multicall3 reads per chain.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

for k in ("ARBSIM_EVM_PRIVATE_KEY", "KUCOIN_API_KEY", "KUCOIN_API_SECRET", "KUCOIN_API_PASSPHRASE"):
    os.environ.pop(k, None)
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "audit3" / "recorder"))
import aiohttp  # noqa: E402

import record  # noqa: E402

STABLE = bytes.fromhex("22be3de1")  # stable()  Solidly / Velodrome / Aerodrome pools
STABLESWAP = bytes.fromhex("9e548b7f")  # stableSwap()  Camelot V2
GLOBALSTATE = bytes.fromhex("e76c01e4")  # globalState()  Algebra
FEE = bytes.fromhex("ddca3f43")  # fee()  V3


async def main(path: str) -> None:
    specs = json.loads(Path(path).read_text())
    out = {"stable_v2": [], "unclassified": [], "fee_mismatch": [], "counts": {}}
    async with aiohttp.ClientSession() as session:
        for chain in sorted({s["chain"] for s in specs if s["chain"] in record.RPCS}):
            ch = record.Chain(session, chain)
            cs = [s for s in specs if s["chain"] == chain]
            rd = record.PoolReader(ch, cs)
            await rd.resolve()
            pools = [p for p, m in rd.meta.items() if m["kind"] in ("v2", "v3")]
            calls = []
            for p in pools:
                calls += [(p, STABLE), (p, STABLESWAP), (p, FEE), (p, GLOBALSTATE)]
            res = await ch.multicall(calls)
            n_stable = 0
            for k, p in enumerate(pools):
                (ok_s, b_s), (ok_c, b_c), (ok_f, b_f), (ok_g, b_g) = res[4 * k: 4 * k + 4]
                routes = [s["route_id"] for s in cs if s["pool"].lower() == p]
                kind = rd.meta[p]["kind"]
                st = ok_s and len(b_s) >= 32 and int.from_bytes(b_s[:32], "big") == 1
                sc = ok_c and len(b_c) >= 32 and int.from_bytes(b_c[:32], "big") == 1
                if kind == "v2" and (st or sc):
                    n_stable += 1
                    out["stable_v2"].append({"chain": chain, "pool": p, "flag": "stable" if st else "stableSwap",
                                             "routes": routes})
                if kind == "v3" and ok_f and len(b_f) >= 32:
                    fee_bps = int.from_bytes(b_f[:32], "big") / 100.0
                    spec_fee = {s["fee_bps"] for s in cs if s["pool"].lower() == p}
                    if any(abs(f - fee_bps) > 0.01 for f in spec_fee):
                        out["fee_mismatch"].append({"chain": chain, "pool": p, "chain_fee_bps": fee_bps,
                                                    "spec_fee_bps": sorted(spec_fee), "routes": routes[:3]})
                if ok_g and len(b_g) >= 64:
                    out.setdefault("algebra_like", []).append({"chain": chain, "pool": p, "kind": kind})
            for p in [s["pool"].lower() for s in cs if len(s["pool"]) == 42]:
                if p not in rd.meta or rd.meta[p]["kind"] is None:
                    out["unclassified"].append({"chain": chain, "pool": p})
            out["counts"][chain] = {"pools": len(rd.meta), "v2": sum(1 for m in rd.meta.values() if m["kind"] == "v2"),
                                    "v3": sum(1 for m in rd.meta.values() if m["kind"] == "v3"),
                                    "v4": sum(1 for m in rd.meta.values() if m["kind"] == "v4"),
                                    "stable_v2": n_stable}
    Path(__file__).with_name("pool_flags_out.json").write_text(json.dumps(out, indent=1))
    print(json.dumps(out, indent=1)[:6000])


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main(sys.argv[1]))
