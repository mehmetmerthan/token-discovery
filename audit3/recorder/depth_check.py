"""Depth audit for recorder specs, as the engine's DepthAuditor does it.

For each V3-style pool in a specs file: one Multicall3 call per pool reads
slot0, the pool's factory, the quoter's factory, and QuoterV2 quotes in both
directions at $10, $25, $50, $100, $300 and $1,000 -- all in one block -- and
compares them with the engine's synthetic model (half the TVL on each side at
the chain price, the declared fee on the input). The ceiling is the largest
size at which neither direction falls more than 25 bps short of the model
(the engine's DEFAULT_TOLERANCE_BPS). A quoter whose factory differs from the
pool's quotes a different pool (review finding N1), so such pools are marked
``depth_unverified`` instead of being checked against the wrong pool. V2
pools are priced from their own reserves and need no ceiling.

    python audit3/recorder/depth_check.py specs.json   (rewrites the file with
    max_notional_usd, depth_status and depth_detail per spec)
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import aiohttp
from eth_abi import decode, encode

sys.path.insert(0, str(Path(__file__).resolve().parent))
from record import MULTICALL3, RPCS, SEL, Chain  # noqa: E402

QUOTERS = {  # (chain, dex) -> QuoterV2
    ("bsc", "pancakeswap"): "0xB048Bbc1Ee6b733FFfCFb9e9CeF7375518e25997",
    ("ethereum", "pancakeswap"): "0xB048Bbc1Ee6b733FFfCFb9e9CeF7375518e25997",
    ("base", "pancakeswap"): "0xB048Bbc1Ee6b733FFfCFb9e9CeF7375518e25997",
    ("arbitrum", "pancakeswap"): "0xB048Bbc1Ee6b733FFfCFb9e9CeF7375518e25997",
    ("ethereum", "uniswap"): "0x61fFE014bA17989E743c5F6cB21bF9697530B21e",
    ("arbitrum", "uniswap"): "0x61fFE014bA17989E743c5F6cB21bF9697530B21e",
    ("optimism", "uniswap"): "0x61fFE014bA17989E743c5F6cB21bF9697530B21e",
    ("base", "uniswap"): "0x3d4e44Eb1374240CE5F1B871ab261CD16335B76a",
    ("bsc", "uniswap"): "0x78D78E420Da98ad378D7799bE8f4AF69033EB077",
}
FACTORY = bytes.fromhex("c45a0155")  # factory()
FEE = bytes.fromhex("ddca3f43")
SIZES = (10.0, 25.0, 50.0, 100.0, 300.0, 1000.0)
TOLERANCE_BPS = 25.0


def enc_quote(tin: str, tout: str, amount: int, fee: int) -> bytes:
    return bytes.fromhex("c6a5026a") + encode(
        ["address", "address", "uint256", "uint24", "uint160"], [tin, tout, amount, fee, 0])


async def audit_spec(ch: Chain, spec: dict, meta: dict, bridge_usd: float) -> None:
    pool = spec["pool"]
    quoter = QUOTERS.get((spec["chain"], spec.get("dex")))
    if meta["kind"] == "v2":
        spec["depth_status"], spec["max_notional_usd"] = "v2_reserves", spec.get("max_notional_usd")
        return
    if quoter is None:
        spec["depth_status"] = "depth_unverified_no_quoter"
        return
    base = spec["base_address"].lower()
    quote = spec["quote_address"].lower()
    base_is0 = meta["token0"].lower() == base
    d_base = meta["d0"] if base_is0 else meta["d1"]
    d_quote = meta["d1"] if base_is0 else meta["d0"]
    # approximate price for the fixed input amounts
    head = await ch.multicall([(pool, SEL["slot0"]), (pool, FEE), (pool, FACTORY), (quoter, FACTORY)])
    if not head[0][0]:
        spec["depth_status"] = "slot0_unreadable"
        return
    fee = int.from_bytes(head[1][1][:32], "big") if head[1][0] else int(spec["fee_bps"] * 100)
    pool_factory = "0x" + head[2][1][12:32].hex() if head[2][0] else None
    quoter_factory = "0x" + head[3][1][12:32].hex() if head[3][0] else None
    if quoter_factory is None:
        spec["depth_status"] = "depth_unverified_quoter_unreadable"
        return
    if pool_factory and pool_factory.lower() != quoter_factory.lower():
        spec["depth_status"] = "depth_unverified_quoter_other_factory"
        return
    sq = int.from_bytes(head[0][1][:32], "big")
    p1_0 = (sq / 2**96) ** 2 * 10 ** (meta["d0"] - meta["d1"])
    price_native = p1_0 if base_is0 else 1.0 / p1_0
    quote_usd = bridge_usd if spec["quote_usd"] == "bridge" else 1.0
    base_usd = price_native * quote_usd
    legs = []
    for size in SIZES:
        legs.append(("sell", size, size / base_usd, base, quote, int(size / base_usd * 10**d_base)))
        legs.append(("buy", size, size / quote_usd, quote, base, int(size / quote_usd * 10**d_quote)))
    calls = [(pool, SEL["slot0"])] + [(quoter, enc_quote(ti, to, raw, fee)) for _, _, _, ti, to, raw in legs]
    out = await ch.multicall(calls)
    sq = int.from_bytes(out[0][1][:32], "big")
    p1_0 = (sq / 2**96) ** 2 * 10 ** (meta["d0"] - meta["d1"])
    price_native = p1_0 if base_is0 else 1.0 / p1_0
    base_usd = price_native * quote_usd
    tvl = float(spec.get("tvl_usd") or 0.0)
    rb, rq = tvl / 2 / base_usd, tvl / 2 / quote_usd
    f = fee / 1e6
    detail, ceiling, one_sided = {}, 0.0, False
    ok_sizes = {}
    for (direction, size, amt, ti, to, raw), (ok, b) in zip(legs, out[1:]):
        x = amt * (1 - f)
        model = rq * x / (rb + x) if direction == "sell" else rb * x / (rq + x)
        got = int.from_bytes(b[:32], "big") / 10 ** (d_quote if direction == "sell" else d_base) if ok and len(b) >= 32 else None
        if got is not None and got <= 0:
            one_sided = True
        dis = None if got is None or model <= 0 else (got / model - 1) * 1e4
        detail[f"{direction}_{int(size)}"] = None if dis is None else round(dis, 1)
        ok_sizes.setdefault(size, []).append(dis is not None and dis >= -TOLERANCE_BPS)
    for size in SIZES:
        if all(ok_sizes[size]):
            ceiling = size
        else:
            break
    spec["depth_detail"] = detail
    if ceiling <= 0:
        spec["depth_status"] = "dropped_one_sided" if one_sided else "dropped_short_at_floor"
        spec["max_notional_usd"] = 0.0
    else:
        spec["depth_status"] = "verified" if ceiling >= SIZES[-1] else "capped"
        prev = spec.get("max_notional_usd")
        spec["max_notional_usd"] = min(ceiling, prev) if prev else ceiling


async def main(path: str) -> None:
    specs = json.loads(Path(path).read_text())
    async with aiohttp.ClientSession() as session:
        async with session.get("https://api.kucoin.com/api/v1/market/allTickers") as r:
            tick = {t["symbol"]: t for t in (await r.json(content_type=None))["data"]["ticker"]}
        natives = {n: 0.5 * (float(tick[f"{n}-USDT"]["buy"]) + float(tick[f"{n}-USDT"]["sell"]))
                   for n in ("BNB", "ETH", "AVAX")}
        from record import PoolReader
        for chain in sorted({s["chain"] for s in specs}):
            if chain not in RPCS:
                continue
            ch = Chain(session, chain)
            reader = PoolReader(ch, [s for s in specs if s["chain"] == chain])
            await reader.resolve()
            for s in specs:
                if s["chain"] != chain:
                    continue
                meta = reader.meta.get(s["pool"].lower())
                if meta is None or meta["kind"] is None:
                    s["depth_status"] = "pool_unreadable"
                    continue
                native = {"bsc": "BNB", "avalanche": "AVAX"}.get(chain, "ETH")
                try:
                    await audit_spec(ch, s, meta, natives[native])
                except Exception as exc:  # noqa: BLE001
                    s["depth_status"] = f"audit_failed: {exc!r}"[:120]
                print(f"{s['route_id'][:60]:60} {s.get('depth_status'):40} ceiling {s.get('max_notional_usd')}")
    Path(path).write_text(json.dumps(specs, indent=1))


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main(sys.argv[1]))
