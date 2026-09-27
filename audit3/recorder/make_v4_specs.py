"""Recorder specs for the engine's Uniswap V4 routes, which it can never read.

    python audit3/recorder/make_v4_specs.py audit3/engine_full/routes_at_start.jsonl \
        audit3/candidates/specs_v4.json

A V4 pool is a 32-byte id in the PoolManager singleton, with no contract of
its own, so arbsim's reader (token0/slot0 on the pair address) cannot see it
and the engine drops every such route ("blocked": a third of its flagged
route-ticks). StateView reads it by id. The two currencies come from
DexScreener's pair record (native ETH is the zero address in V4), decimals
from the chain, the pool's own lpFee from StateView.getSlot0. There is no
depth check: the V4 quoter needs the full pool key (tick spacing, hooks),
which the id does not reveal, so these specs are labelled depth-unverified
and priced on the engine's half-TVL model like its V3 routes.
"""

from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path

from eth_abi import decode, encode

sys.path.insert(0, str(Path(__file__).resolve().parent))
from record import STATEVIEW  # noqa: E402

RPC = "https://ethereum-rpc.publicnode.com"
ZERO = "0x0000000000000000000000000000000000000000"


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "audit3/1.0"})
    return json.loads(urllib.request.urlopen(req, timeout=25).read())


def eth_call(to, data):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                       "params": [{"to": to, "data": data}, "latest"]}).encode()
    req = urllib.request.Request(RPC, data=body, headers={"Content-Type": "application/json", "User-Agent": "audit3"})
    return json.loads(urllib.request.urlopen(req, timeout=25).read()).get("result")


def main(src: str, dst: str) -> None:
    routes = [json.loads(l) for l in open(src) if l.strip()]
    v4 = [r for r in routes if "v4" in (r["pool"].get("labels") or []) and r["pool"]["chain"] == "ethereum"]
    ids = [r["pool"]["pair_address"] for r in v4]
    pairs = {}
    for i in range(0, len(ids), 30):
        j = get("https://api.dexscreener.com/latest/dex/pairs/ethereum/" + ",".join(ids[i:i + 30]))
        for p in j.get("pairs") or []:
            pairs[p["pairAddress"].lower()] = p
    decimals = {ZERO: 18}
    specs, skipped = [], []
    for r in v4:
        pid = r["pool"]["pair_address"].lower()
        p = pairs.get(pid)
        if p is None:
            skipped.append((r["route_id"], "no DexScreener record"))
            continue
        b, q = p["baseToken"], p["quoteToken"]
        tok = r["token"].upper()
        if b["symbol"].upper() == tok:
            base, quote = b["address"].lower(), q["address"].lower()
        elif q["symbol"].upper() == tok:
            base, quote = q["address"].lower(), b["address"].lower()
        else:
            skipped.append((r["route_id"], f"token not in pair {b['symbol']}/{q['symbol']}"))
            continue
        for a in (base, quote):
            if a not in decimals:
                res = eth_call(a, "0x313ce567")
                decimals[a] = int(res, 16) if res and res != "0x" else 18
        c0, c1 = sorted([base, quote])
        slot0 = eth_call(STATEVIEW["ethereum"], "0xc815641c" + encode(["bytes32"], [bytes.fromhex(pid[2:])]).hex())
        if not slot0 or int(slot0[2:66], 16) == 0:
            skipped.append((r["route_id"], "StateView has no such pool (currency mismatch?)"))
            continue
        _, _, _, lpfee = decode(["uint160", "int24", "uint24", "uint24"], bytes.fromhex(slot0[2:]))
        dynamic = lpfee & 0x800000 != 0 or lpfee == 0  # 0: a hook may set the fee per swap
        tri = r["strategy"] == "triangular"
        specs.append({
            "route_id": r["route_id"], "venue": "kucoin", "symbol": r["cex_symbol"],
            "bridge_symbol": r.get("bridge_symbol") or None, "token": r["token"], "strategy": r["strategy"],
            "chain": "ethereum", "pool": pid, "dex": "uniswap", "base_address": base, "quote_address": quote,
            "v4_currency0": c0, "v4_currency1": c1, "v4_decimals0": decimals[c0], "v4_decimals1": decimals[c1],
            "quote_usd": "bridge" if tri else "peg",
            "fee_bps": 30.0 if dynamic else lpfee / 100.0, "fee_source": "dynamic_hook" if dynamic else "stateview",
            "tvl_usd": r["pool"]["liquidity_usd"], "cex_taker_fee_bps": r["cex_taker_fee_bps"],
            "bridge_taker_fee_bps": r.get("bridge_taker_fee_bps") or 0.0, "discount": 0.2,
            "max_notional_usd": None, "needs_stable_conversion": bool(r.get("needs_stable_conversion")),
            "source": "engine_v4_blind_spot", "depth_status": "depth_unverified_v4",
            "dexscreener_pair": f"{b['symbol']}/{q['symbol']}",
        })
    Path(dst).write_text(json.dumps(specs, indent=1))
    print(f"{len(specs)} V4 spec(s) -> {dst}; skipped {len(skipped)}: {skipped}")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
