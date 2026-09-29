"""Synthetic half-TVL depth (what the recorder writes as dex_slip_bps for V3/V4 pools) vs the pool's own in-range
virtual reserves from the recorded active liquidity L and price (what a small swap actually meets).

For a concentrated pool, a swap that stays inside the current tick range is a constant-product swap on the
virtual reserves x_v = L / sqrt(P_raw), y_v = L * sqrt(P_raw). The recorder already writes L (v3_liquidity) every
second but prices depth from the spec's static TVL. Uses the last row of each V3/V4 route of a recording and
token decimals read on chain with the recorder's own resolve (one multicall pair per chain; read-only).

    venv/Scripts/python.exe audit4/review/recorder/depth_vs_liquidity.py audit3/recordings/b2b
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import statistics
import sys
from pathlib import Path

for k in ("ARBSIM_EVM_PRIVATE_KEY", "KUCOIN_API_KEY", "KUCOIN_API_SECRET", "KUCOIN_API_PASSPHRASE"):
    os.environ.pop(k, None)
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "audit3" / "recorder"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import aiohttp  # noqa: E402

import record  # noqa: E402
from chain_check import last_row  # noqa: E402


async def main(rec: str) -> None:
    rec = Path(rec)
    specs = json.loads((rec / "specs.json").read_text())
    out = []
    async with aiohttp.ClientSession() as session:
        for chain in sorted({s["chain"] for s in specs if s["chain"] in record.RPCS}):
            cs = [s for s in specs if s["chain"] == chain]
            rd = record.PoolReader(record.Chain(session, chain), cs)
            await rd.resolve()
            for s in cs:
                m = rd.meta.get(s["pool"].lower())
                if not m or m["kind"] not in ("v3", "v4"):
                    continue
                r = last_row(rec, s["route_id"])
                if not r or not r.get("v3_liquidity") or not r.get("reference"):
                    continue
                base_is0 = m["token0"].lower() == s["base_address"].lower()
                p10 = r["spot"] if base_is0 else 1.0 / r["spot"]  # token1 per token0, human units
                p_raw = p10 * 10 ** (m["d1"] - m["d0"])
                L = float(r["v3_liquidity"])
                x_v = L / math.sqrt(p_raw) / 10 ** m["d0"]  # token0 human
                y_v = L * math.sqrt(p_raw) / 10 ** m["d1"]  # token1 human
                base_v = x_v if base_is0 else y_v
                base_usd_price = r["reference"]
                virt_usd = base_v * base_usd_price  # one side, in USD
                half_tvl = float(s.get("tvl_usd") or 0) / 2
                if half_tvl <= 0:
                    continue
                out.append({"route": s["route_id"], "venue": s["venue"], "chain": chain, "kind": m["kind"],
                            "half_tvl_usd": round(half_tvl, 2), "virtual_side_usd": round(virt_usd, 2),
                            "ratio_virtual_over_synthetic": round(virt_usd / half_tvl, 4),
                            "max_notional": s.get("max_notional_usd"), "depth_status": s.get("depth_status")})
    rs = [o["ratio_virtual_over_synthetic"] for o in out]
    q = lambda p: sorted(rs)[int(p * (len(rs) - 1))]  # noqa: E731
    print(f"{len(out)} V3/V4 routes; virtual in-range side / synthetic half-TVL: p10 {q(.1):.3f} median "
          f"{statistics.median(rs):.3f} p90 {q(.9):.3f}")
    thin = [o for o in out if o["ratio_virtual_over_synthetic"] < 0.25]
    print(f"{len(thin)} routes whose in-range virtual depth is < 25% of the synthetic depth "
          f"(synthetic understates slippage by > 4x for small swaps)")
    for o in sorted(thin, key=lambda o: o["ratio_virtual_over_synthetic"])[:25]:
        print(f"  {o['route'][:60]:60} {o['kind']} half TVL ${o['half_tvl_usd']:,.2f} virtual ${o['virtual_side_usd']:,.2f} "
              f"({o['ratio_virtual_over_synthetic']:.3f}) {o['depth_status']} cap {o['max_notional']}")
    Path(__file__).with_name("depth_vs_liquidity_out.json").write_text(json.dumps(out, indent=1))


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main(sys.argv[1]))
