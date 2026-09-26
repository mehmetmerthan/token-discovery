"""Phase 1: the engine's DEX depth model against PancakeSwap QuoterV2 (read-only).

For every BSC PancakeSwap V3 route the engine simulates (from
audit3/engine_full/routes_at_start.jsonl), rebuild the engine's model pool --
constant product with half the feed TVL on each side at the chain price,
the declared fee on the input -- and compare its output with what QuoterV2
(0xB048Bbc1Ee6b733FFfCFb9e9CeF7375518e25997) returns for the same exact-in
swap, at $10 to $1,000, both directions. Own ABI encoding; imports nothing
from arbsim. eth_call only: nothing is signed or sent.

disagreement_bps = (router_out / model_out - 1) x 10,000; negative means the
router pays less than the engine books (the model overstates).

    python audit3/phase1/router_depth.py > audit3/phase1/router_depth.txt
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

import aiohttp
from eth_abi import decode, encode

ROOT = Path(__file__).resolve().parents[2]
MULTICALL3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
RPC = ["https://bsc-dataseed1.bnbchain.org", "https://bsc-dataseed2.defibit.io"]
QUOTER = "0xB048Bbc1Ee6b733FFfCFb9e9CeF7375518e25997"
SEL = {
    "quote": "c6a5026a", "token0": "0dfe1681", "token1": "d21220a7", "fee": "ddca3f43",
    "slot0": "3850c7bd", "decimals": "313ce567", "symbol": "95d89b41", "liquidity": "1a686502",
}
SIZES = (10.0, 25.0, 50.0, 100.0, 300.0, 1000.0)
STABLES = {"USDT", "USDC", "BUSD", "FDUSD", "USD1", "DAI"}
RATE = 2.0  # requests per second


class Rpc:
    def __init__(self, session):
        self.session = session
        self.i = 0
        self.last = 0.0
        self.lock = asyncio.Lock()
        self.calls = 0

    async def call(self, to: str, data: str) -> str | None:
        async with self.lock:
            wait = self.last + 1.0 / RATE - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self.last = time.monotonic()
        body = {"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                "params": [{"to": to, "data": "0x" + data}, "latest"]}
        for attempt in range(3):
            url = RPC[self.i % len(RPC)]
            self.i += 1
            try:
                async with self.session.post(url, json=body, timeout=aiohttp.ClientTimeout(total=15)) as r:
                    self.calls += 1
                    j = await r.json(content_type=None)
                    if "result" in j:
                        return j["result"]
                    return None  # reverted
            except Exception:
                await asyncio.sleep(1.0 + attempt)
        return None


def word(hexstr: str, i: int) -> int:
    h = hexstr[2:] if hexstr.startswith("0x") else hexstr
    return int(h[64 * i: 64 * (i + 1)], 16)


def addr(hexstr: str) -> str:
    return "0x" + (hexstr[2:] if hexstr.startswith("0x") else hexstr)[-40:]


def symbol_of(res: str | None) -> str:
    if not res or len(res) < 130:
        return "?"
    h = res[2:]
    try:
        n = int(h[64:128], 16)
        return bytes.fromhex(h[128:128 + 2 * n]).decode("utf-8", "replace")
    except Exception:
        return "?"


def enc_quote(token_in: str, token_out: str, amount: int, fee: int) -> str:
    def pad_addr(a):
        return a.lower().replace("0x", "").rjust(64, "0")
    return (SEL["quote"] + pad_addr(token_in) + pad_addr(token_out)
            + hex(amount)[2:].rjust(64, "0") + hex(fee)[2:].rjust(64, "0") + "0" * 64)


async def bnb_usd(session) -> float:
    url = "https://api.kucoin.com/api/v1/market/orderbook/level1?symbol=BNB-USDT"
    async with session.get(url) as r:
        j = await r.json(content_type=None)
    d = j["data"]
    return 0.5 * (float(d["bestBid"]) + float(d["bestAsk"]))


async def main() -> None:
    routes = [json.loads(l) for l in open(ROOT / "audit3/engine_full/routes_at_start.jsonl")]
    v3 = [r for r in routes if r["pool"]["chain"] == "bsc" and r["pool"]["dex"] == "pancakeswap"
          and "v3" in (r["pool"].get("labels") or [])]
    async with aiohttp.ClientSession() as session:
        rpc = Rpc(session)
        bnb = await bnb_usd(session)
        print(f"BNB ${bnb:,.2f}; {len(v3)} PancakeSwap V3 routes on BSC; quoter {QUOTER}\n")
        print(f"{'token':9} {'pair':14} {'fee':>5} {'TVL':>12} {'ceiling':>8} dir  "
              + " ".join(f"{int(s):>7}" for s in SIZES))
        out = []
        for r in v3:
            p = r["pool"]
            pool = p["pair_address"]
            t0 = addr(await rpc.call(pool, SEL["token0"]) or "0x0")
            t1 = addr(await rpc.call(pool, SEL["token1"]) or "0x0")
            fee = word(await rpc.call(pool, SEL["fee"]) or "0x0", 0)
            s0 = await rpc.call(pool, SEL["slot0"])
            sym0 = symbol_of(await rpc.call(t0, SEL["symbol"]))
            sym1 = symbol_of(await rpc.call(t1, SEL["symbol"]))
            d0 = word(await rpc.call(t0, SEL["decimals"]) or "0x0", 0)
            d1 = word(await rpc.call(t1, SEL["decimals"]) or "0x0", 0)
            if not s0 or fee == 0:
                print(f"{r['token']:9} unreadable")
                continue
            # Price and every quote from ONE block: sequential calls let the
            # pool move between them (POP, Q and MUBARAK showed +-27 bps of
            # pure price move in the first pass). Multicall3.aggregate3 runs
            # slot0 and all quoter calls against the same state.
            sqrtp = word(s0, 0)
            p1_per_0 = (sqrtp / 2**96) ** 2 * 10 ** (d0 - d1)  # token1 per token0
            base_sym, quote_sym = p["pair"].split("/")[0], p["pair"].split("/")[-1]
            if sym0.upper() == quote_sym.upper() or (sym0.upper() in STABLES | {"WBNB"} and sym1.upper() == base_sym.upper()):
                base, quote, bd, qd, price_native = t1, t0, d1, d0, 1.0 / p1_per_0
            else:
                base, quote, bd, qd, price_native = t0, t1, d0, d1, p1_per_0
            quote_usd = 1.0 if quote_sym.upper() in STABLES else (bnb if quote_sym.upper() in ("WBNB", "BNB") else None)
            if quote_usd is None:
                print(f"{r['token']:9} quote {quote_sym} not priced; skipped")
                continue
            approx_base_usd = price_native * quote_usd
            tvl = float(p["liquidity_usd"])
            f = fee / 1e6
            # fixed input amounts from the approximate price, then one
            # multicall: slot0 + every quote, all at the same block
            legs = []
            for direction in ("sell", "buy"):
                for size in SIZES:
                    if direction == "sell":
                        amt = size / approx_base_usd
                        legs.append((direction, size, amt, base, quote, int(amt * 10 ** bd)))
                    else:
                        amt = size / quote_usd
                        legs.append((direction, size, amt, quote, base, int(amt * 10 ** qd)))
            calls = [(pool, True, bytes.fromhex(SEL["slot0"]))]
            calls += [(QUOTER, True, bytes.fromhex(enc_quote(ti, to, raw, fee)))
                      for _, _, _, ti, to, raw in legs]
            data = "82ad56cb" + encode(["(address,bool,bytes)[]"], [calls]).hex()
            res = await rpc.call(MULTICALL3, data)
            if not res:
                print(f"{r['token']:9} multicall failed")
                continue
            (results,) = decode(["(bool,bytes)[]"], bytes.fromhex(res[2:]))
            ok0, s0b = results[0]
            sqrtp_mc = int.from_bytes(s0b[:32], "big")
            p1_per_0_mc = (sqrtp_mc / 2**96) ** 2 * 10 ** (d0 - d1)
            price_mc = p1_per_0_mc if base == t0 else 1.0 / p1_per_0_mc
            base_usd = price_mc * quote_usd
            rb = tvl / 2.0 / base_usd
            rq = tvl / 2.0 / quote_usd
            row = {"token": r["token"], "route": r["route_id"], "pair": p["pair"], "fee_bps": fee / 100,
                   "tvl": tvl, "ceiling": r.get("max_notional_usd"), "base_usd": base_usd,
                   "sell": {}, "buy": {}}
            per_dir = {"sell": [], "buy": []}
            for (direction, size, amt, ti, to, raw), (ok, rb_bytes) in zip(legs, results[1:]):
                x = amt * (1 - f)
                if direction == "sell":
                    model = rq * x / (rb + x)
                    router = int.from_bytes(rb_bytes[:32], "big") / 10 ** qd if ok and len(rb_bytes) >= 32 else None
                else:
                    model = rb * x / (rq + x)
                    router = int.from_bytes(rb_bytes[:32], "big") / 10 ** bd if ok and len(rb_bytes) >= 32 else None
                dis = None if router is None or model <= 0 else (router / model - 1) * 1e4
                row[direction][str(int(size))] = None if dis is None else round(dis, 2)
                per_dir[direction].append("   n/a " if dis is None else f"{dis:7.1f}")
            for direction in ("sell", "buy"):
                cells = per_dir[direction]
                ceil = r.get("max_notional_usd")
                print(f"{r['token']:9} {p['pair'][:14]:14} {fee / 100:5.0f} {tvl:12,.0f} "
                      f"{('-' if ceil is None else f'{ceil:,.0f}'):>8} {direction:4} " + " ".join(cells),
                      flush=True)
            out.append(row)
        Path(ROOT / "audit3/phase1/router_depth.json").write_text(json.dumps(out, indent=1))
        print(f"\n{rpc.calls} eth_calls; bps = router/model - 1 (negative: model overstates)")


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main())
