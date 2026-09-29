"""Build one day's recorder specs from the fixed week route set.

    venv/Scripts/python.exe audit4/week/prepare_day.py --day 1

From audit4/candidates/week_evm.json (routes fixed for the whole week):
1. pool fees read from chain now (audit4/data/pool_fees.py logic): fee_bps := chain fee
   (the previous value kept as spec_fee_bps); pools without an on-chain fee keep theirs;
2. pool TVL refreshed from DexScreener (<= 3 req/s, 30 pairs a request): tvl_usd
   drives the synthetic half-TVL depth, so a pool that drained since the week began
   is not recorded as deep;
3. the router depth audit (audit3/recorder/depth_check.py, reviewed) on V3 pools:
   max_notional_usd per route for the day (0 = no size within 25 bps of the model).
Specs that cannot be recorded are left out and listed (triangular without a bridge
market, Uniswap V4 off Ethereum). Writes audit4/candidates/week_evm_day<N>.json.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

for _secret in ("ARBSIM_EVM_PRIVATE_KEY", "KUCOIN_API_KEY", "KUCOIN_API_SECRET", "KUCOIN_API_PASSPHRASE"):
    os.environ.pop(_secret, None)

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "audit4" / "data"))
sys.path.insert(0, str(ROOT / "audit4" / "recorder"))
import aiohttp  # noqa: E402
from pool_fees import read_chain  # noqa: E402
from record import RPCS  # noqa: E402

DS_CHAIN = {"bsc": "bsc", "ethereum": "ethereum", "base": "base", "arbitrum": "arbitrum",
            "optimism": "optimism", "avalanche": "avalanche"}


def dexscreener_tvl(specs) -> dict:
    by_chain = {}
    for s in specs:
        if s["chain"] in DS_CHAIN and len(s["pool"]) == 42:
            by_chain.setdefault(s["chain"], set()).add(s["pool"])
    out = {}
    for chain, pools in by_chain.items():
        pools = sorted(pools)
        for i in range(0, len(pools), 30):
            url = f"https://api.dexscreener.com/latest/dex/pairs/{DS_CHAIN[chain]}/" + ",".join(pools[i:i + 30])
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "audit4/1.0"})
                j = json.loads(urllib.request.urlopen(req, timeout=20).read().decode("utf-8"))
                for pr in j.get("pairs") or j.get("pair") and [j["pair"]] or []:
                    liq = (pr.get("liquidity") or {}).get("usd")
                    if liq:
                        out[f"{chain}|{pr['pairAddress'].lower()}"] = float(liq)
            except Exception as exc:  # noqa: BLE001
                print(f"dexscreener {chain} chunk {i}: {exc!r}")
            time.sleep(0.4)
    return out


async def chain_fees(specs) -> dict:
    by_chain = {}
    for s in specs:
        if s["chain"] in RPCS:
            by_chain.setdefault(s["chain"], set()).add(s["pool"].lower())
    out = {}
    async with aiohttp.ClientSession(headers={"User-Agent": "audit4/1.0"}) as session:
        for chain, pools in by_chain.items():
            try:
                res = await read_chain(session, chain, sorted(pools))
            except Exception as exc:  # noqa: BLE001
                print(f"{chain} fee read failed: {exc!r}")
                continue
            for p, v in res.items():
                out[f"{chain}|{p}"] = v
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", required=True, help="day number or a label (file suffix)")
    ap.add_argument("--base", default="audit4/candidates/week_evm.json")
    a = ap.parse_args()
    specs = json.loads((ROOT / a.base).read_text(encoding="utf-8"))
    kept, left = [], []
    for s in specs:
        if s["strategy"] == "triangular" and not s.get("bridge_symbol"):
            left.append((s["route_id"], "triangular without a bridge market"))
        elif len(s["pool"]) == 66 and s["chain"] != "ethereum":
            left.append((s["route_id"], "Uniswap V4 off Ethereum (no StateView)"))
        else:
            kept.append(dict(s))
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    fees = asyncio.run(chain_fees(kept))
    changed = 0
    for s in kept:
        f = fees.get(f"{s['chain']}|{s['pool'].lower()}")
        if f and f.get("fee_bps") is not None and not (f.get("kind") == "v4" and f["fee_bps"] <= 0):
            if abs(float(s.get("fee_bps") or 0) - f["fee_bps"]) > 0.05:
                changed += 1
            s.setdefault("spec_fee_bps", s.get("fee_bps"))
            s["fee_bps"] = round(f["fee_bps"], 4)
            s["fee_source"] = f"chain:{f['kind']}"
    tvl = dexscreener_tvl(kept)
    tv = 0
    for s in kept:
        v = tvl.get(f"{s['chain']}|{s['pool'].lower()}")
        if v:
            s["tvl_spec_usd"] = s.get("tvl_usd")
            s["tvl_usd"] = v
            tv += 1
    out = ROOT / f"audit4/candidates/week_evm_day{a.day}.json"
    out.write_text(json.dumps(kept, indent=1), encoding="utf-8")
    print(f"day {a.day}: {len(kept)} specs ({len(left)} left out), {changed} fees changed from chain, "
          f"{tv} TVLs refreshed", flush=True)
    for rid, why in left:
        print(f"  left out {rid}: {why}")
    # depth audit rewrites the file in place with the day's ceilings
    r = subprocess.run([sys.executable, str(ROOT / "audit3/recorder/depth_check.py"), str(out)],
                       capture_output=True, text=True, cwd=str(ROOT))
    print(r.stdout[-3000:], r.stderr[-2000:], flush=True)
    specs2 = json.loads(out.read_text(encoding="utf-8"))
    zero = sum(1 for s in specs2 if s.get("max_notional_usd") == 0.0)
    print(f"depth audit: {zero} of {len(specs2)} routes with no size inside 25 bps of the model")


if __name__ == "__main__":
    main()
