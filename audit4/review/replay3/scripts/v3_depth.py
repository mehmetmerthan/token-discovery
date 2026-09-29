"""Synthetic half-TVL depth (what replay3 uses for V3 pools, via the
recorded dex_slip_bps) against the in-range virtual reserves implied by the
recorded ``v3_liquidity`` (L) and price:

    base_virtual = L * sqrt(p)^(+-1) / 10^((d0 + d1) / 2)

(token0 base: L / sqrt(p1_per_0); token1 base: L * sqrt(p1_per_0); p in
human units; d0, d1 the tokens' decimals, read once from the chain with
eth_call decimals() on a public RPC, ~2 calls per token, throttled).

Valid while a $300 swap stays inside the current tick range; beyond it the
virtual figure overstates depth. Reports the ratio virtual / synthetic on the
first rows of each route that traded in audit3's engine cell.

    venv/Scripts/python.exe audit4/review/replay3/scripts/v3_depth.py b1
"""

from __future__ import annotations

import json
import math
import statistics
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "audit3" / "replay"))
import replay3 as R  # noqa: E402
from run_replay import safe_name  # noqa: E402

RPC = {"bsc": "https://bsc-rpc.publicnode.com", "ethereum": "https://ethereum-rpc.publicnode.com",
       "base": "https://base-rpc.publicnode.com", "arbitrum": "https://arbitrum-one-rpc.publicnode.com",
       "avalanche": "https://avalanche-c-chain-rpc.publicnode.com",
       "optimism": "https://optimism-rpc.publicnode.com"}
CACHE = Path(__file__).resolve().parents[1] / "results" / "decimals_cache.json"


def decimals(chain: str, token: str, cache: dict) -> int | None:
    key = f"{chain}|{token.lower()}"
    if key in cache:
        return cache[key]
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                       "params": [{"to": token, "data": "0x313ce567"}, "latest"]}).encode()
    req = urllib.request.Request(RPC[chain], data=body, headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            res = json.loads(r.read())["result"]
        d = int(res, 16) if res and res != "0x" else None
    except Exception:  # noqa: BLE001
        d = None
    time.sleep(0.4)  # well under a few requests per second
    cache[key] = d
    return d


def main(stem: str) -> None:
    rec = ROOT / "audit3" / "recordings" / stem
    specs = {s["route_id"]: s for s in json.loads((rec / "specs.json").read_text())}
    ids = (Path(__file__).resolve().parents[1] / "results" / f"{stem}_traded_ids.txt").read_text().split()
    res = json.loads((ROOT / "audit3/replay/results" / f"{stem}.json").read_text())["routes"]
    cache = json.loads(CACHE.read_text()) if CACHE.exists() else {}
    out = []
    for rid in ids:
        sp = specs.get(rid)
        if not sp or sp["chain"] not in RPC:
            continue
        f = rec / "rows" / f"{safe_name(rid)}.jsonl"
        if not f.exists():
            continue
        ratios, n = [], 0
        with f.open(encoding="utf-8") as fh:
            for raw in fh:
                r = json.loads(raw)
                if r.get("route") != rid:
                    continue
                n += 1
                if n > 400:
                    break
                if n % 20:
                    continue
                if r.get("depth_source") != "synthetic_half_tvl" or not r.get("v3_liquidity"):
                    break
                L = float(r["v3_liquidity"])
                base, quote = sp["base_address"], sp.get("quote_address") or ""
                if not quote:
                    break
                d0a = decimals(sp["chain"], min(base.lower(), quote.lower()), cache)
                d1a = decimals(sp["chain"], max(base.lower(), quote.lower()), cache)
                if d0a is None or d1a is None:
                    break
                base_is0 = base.lower() < quote.lower()
                p1_per_0 = r["spot"] if base_is0 else 1.0 / r["spot"]
                scale = 10 ** ((d0a + d1a) / 2)
                virt = (L / math.sqrt(p1_per_0) if base_is0 else L * math.sqrt(p1_per_0)) / scale
                synth = R.implied_reserve_base(r, float(r.get("nominal", 300.0)))
                if synth > 0 and math.isfinite(synth):
                    ratios.append(virt / synth)
        if ratios:
            e = res[rid]["cells"].get("engine", {})
            l1 = res[rid]["cells"].get("live_ioc_inv1000", {})
            out.append({"route": rid, "ratio_median": statistics.median(ratios), "n": len(ratios),
                        "engine_trades": e.get("trades"), "live_net": l1.get("net")})
            print(f"{rid[:60]:60} virtual/synthetic median {statistics.median(ratios):10.3f} "
                  f"trades {e.get('trades')} live net {l1.get('net')}", flush=True)
    CACHE.write_text(json.dumps(cache))
    (Path(__file__).resolve().parents[1] / "results" / f"{stem}_v3_depth.json").write_text(json.dumps(out, indent=1))
    rs = [o["ratio_median"] for o in out]
    if rs:
        print(f"{len(rs)} V3 routes; median ratio {statistics.median(rs):.2f}; "
              f"share with virtual > 2x synthetic {sum(1 for x in rs if x > 2) / len(rs):.0%}; "
              f"< 0.5x {sum(1 for x in rs if x < 0.5) / len(rs):.0%}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "b1")
