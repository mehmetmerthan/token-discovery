"""arbsim's model amount_out for the POP pool vs PancakeSwap QuoterV2, read-only.

Sequential eth_calls with a 1 s pause (public BSC RPC), one DexScreener call
for the TVL the engine synthesises V3 reserves from.  Nothing is signed.
"""
import asyncio
import json
import sys
import time
import urllib.request

sys.path.insert(0, "C:/Projects/Finance/token-discovery")
from arbsim.core.amm import AmmModel, Pool, Side, amount_out  # noqa: E402
from arbsim.exchanges.evm_rpc import (  # noqa: E402
    SELECTOR_DECIMALS, SELECTOR_FEE, SELECTOR_GET_RESERVES, SELECTOR_SLOT0,
    SELECTOR_TOKEN0, SELECTOR_TOKEN1, EvmRpcClient, RpcError, decode_address,
    decode_reserves, decode_slot0, decode_uint, price_from_reserves,
    price_from_sqrt_price_x96,
)
from arbsim.live.dex_quote import quote_exact_in  # noqa: E402

POOL = "0xE5ce5bc4785CD2a246151364f5A190ceE3FDb142"
POP = "0xa3cfb853339b77f385b994799b015cb04b208fe6"
QUOTER = "0xB048Bbc1Ee6b733FFfCFb9e9CeF7375518e25997"
SIZES = (50.0, 300.0, 1000.0)


async def main():
    rpc = EvmRpcClient(timeout_seconds=15)
    async with rpc:
        async def call(to, data):
            await asyncio.sleep(1.0)
            return await rpc.call("bsc", to, data)

        token0 = decode_address(await call(POOL, SELECTOR_TOKEN0))
        token1 = decode_address(await call(POOL, SELECTOR_TOKEN1))
        try:
            r0, r1, _ = decode_reserves(await call(POOL, SELECTOR_GET_RESERVES))
            kind = "v2"
        except (RpcError, ValueError):
            sqrt_p, _ = decode_slot0(await call(POOL, SELECTOR_SLOT0))
            kind = "v3"
        d0 = decode_uint(await call(token0, SELECTOR_DECIMALS))
        d1 = decode_uint(await call(token1, SELECTOR_DECIMALS))
        fee_bps = None
        if kind == "v3":
            fee_bps = decode_uint(await call(POOL, SELECTOR_FEE)) / 100.0
        print(f"pool {POOL} kind={kind} token0={token0} token1={token1} dec={d0}/{d1} fee_bps={fee_bps}")

        base_is_0 = token0.lower() == POP.lower()
        quote_addr = token1 if base_is_0 else token0
        dec_base, dec_quote = (d0, d1) if base_is_0 else (d1, d0)
        if kind == "v2":
            price = price_from_reserves(r0, r1, d0, d1)
            price_native = price if base_is_0 else 1.0 / price
            hb, hq = (r0 / 10**d0, r1 / 10**d1) if base_is_0 else (r1 / 10**d1, r0 / 10**d0)
            reserve_base, reserve_quote = hb, hq
            fee = 0.0025
            src = "chain reserves"
        else:
            price = price_from_sqrt_price_x96(sqrt_p, d0, d1)
            price_native = price if base_is_0 else 1.0 / price
            reserve_base = reserve_quote = None
            fee = fee_bps / 1e4

        # DexScreener: TVL (what the engine synthesises V3 reserves from) and USD price
        req = urllib.request.Request(f"https://api.dexscreener.com/latest/dex/pairs/bsc/{POOL}",
                                     headers={"User-Agent": "arbsim-audit/1.0"})
        with urllib.request.urlopen(req, timeout=20) as r:
            pair = json.loads(r.read().decode())["pairs"][0]
        tvl = float(pair["liquidity"]["usd"]); feed_price_usd = float(pair["priceUsd"]); feed_native = float(pair["priceNative"])
        quote_sym = pair["quoteToken"]["symbol"]; base_sym = pair["baseToken"]["symbol"]
        print(f"dexscreener: {base_sym}/{quote_sym} priceUsd={feed_price_usd} priceNative={feed_native} liquidity.usd={tvl} dexId={pair['dexId']} labels={pair.get('labels')}")
        # engine's repriced(): price_usd scaled by chain/feed native ratio; synthetic balanced reserves from TVL
        price_usd = feed_price_usd * (price_native / feed_native)
        quote_price_usd = price_usd / price_native
        if reserve_base is None:
            reserve_base = tvl / 2.0 / price_usd
            reserve_quote = tvl / 2.0 * price_native / price_usd
            src = "synthetic balanced from TVL (engine's V3 model)"
        pool = Pool(reserve_base=reserve_base, reserve_quote=reserve_quote, fee=fee, model=AmmModel.CPMM)
        print(f"model pool: {src}; reserve_base={reserve_base:,.0f} {base_sym} reserve_quote={reserve_quote:,.4f} {quote_sym} fee={fee*1e4:.0f} bps; chain price_native={price_native:.8g} price_usd={price_usd:.8g} quote_usd={quote_price_usd:.4f}")

        rows = []
        for size in SIZES:
            for side, tin, tout, din, dout, px in (
                (Side.SELL_BASE, POP, quote_addr, dec_base, dec_quote, price_usd),
                (Side.BUY_BASE, quote_addr, POP, dec_quote, dec_base, quote_price_usd),
            ):
                qty = size / px
                raw = int(qty * 10**din)
                model = amount_out(pool, qty, side)
                await asyncio.sleep(1.0)
                q = await quote_exact_in(rpc, "bsc", "pancakeswap", tin, tout, raw, din, dout, model,
                                         kind=kind, fee_bps=fee_bps)
                if q is None:
                    print(f"  ${size:>6.0f} {side.name:9s} quoter refused"); rows.append((size, side.name, None)); continue
                bps = (q.amount_out / model - 1.0) * 1e4
                out_usd = q.amount_out * (quote_price_usd if side is Side.SELL_BASE else price_usd)
                print(f"  ${size:>6.0f} {side.name:9s} in={qty:,.4f} model_out={model:,.6g} quoter_out={q.amount_out:,.6g} (${out_usd:,.2f})  quoter vs model {bps:+.1f} bps")
                rows.append((size, side.name, round(bps, 2), round(out_usd, 2)))
        json.dump({"kind": kind, "fee_bps": fee_bps, "tvl": tvl, "price_usd": price_usd, "rows": rows, "at": time.time()},
                  open("C:/Projects/Finance/token-discovery/audit2/review/inventory-report-fees/pop_quoter_check.json", "w"), indent=1)
        print("rpc requests:", rpc.request_count)


asyncio.run(main())
