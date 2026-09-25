"""Read-only check of the AMM model against the real BSC pools.

Places nothing, signs nothing, reads no key.  Public endpoints only, at
most 2 JSON-RPC requests a second (a global throttle inside the client) and
one DexScreener request.

What it does, for POP, AKE, MUBARAK, HANA and UB (all PancakeSwap V3):
  1. reads identity (token0/token1/decimals/fee) and slot0 through the
     project's own EvmRpcClient, and compares the oriented price with the
     DexScreener feed's priceNative;
  2. builds the engine's synthetic balanced-reserve pool exactly as the
     engine does (DexScreenerClient._parse_pair -> DexPool.repriced) and
     compares amount_out with PancakeSwap QuoterV2 at $50 / $300 / $1,000
     in both directions;
  3. runs DepthAuditor._ceiling_for on POP to get the project's own verdict;
  4. reads eth_gasPrice, the latest base fee, the KuCoin BNB price, and the
     gasUsed / effectiveGasPrice of the most recent real swaps on the POP
     pool, to test "150k gas x eth_gasPrice".

Usage: ./venv/Scripts/python.exe audit2/review/amm-depth-gas/chain_check.py
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from arbsim.core.amm import Side, amount_out, slippage_exact  # noqa: E402
from arbsim.core.costs import gas_usd_from_price  # noqa: E402
from arbsim.core.models import Route, Strategy  # noqa: E402
from arbsim.discovery.depth import DepthAuditor  # noqa: E402
from arbsim.exchanges.dexscreener import DexScreenerClient  # noqa: E402
from arbsim.exchanges.evm_rpc import EvmRpcClient  # noqa: E402
from arbsim.live.dex_quote import quote_exact_in  # noqa: E402

OUT_DIR = Path(__file__).resolve().parent

POOLS = {
    "POP": "0xE5ce5bc4785CD2a246151364f5A190ceE3FDb142",
    "AKE": "0x4D3bF29Ba30f8Bfe4624e7678709afA195689c5D",
    "MUBARAK": "0x90A54475D512B8f3852351611c38faD30a513491",
    "HANA": "0xd21bc2291C1aeF340f5265E257B18aa5dafed759",
    "UB": "0x916F992Df86795F24de6C268CFB9031fBB1155da",
}
SIZES = (50.0, 300.0, 1000.0)
QUOTER = "0xB048Bbc1Ee6b733FFfCFb9e9CeF7375518e25997"

# Uniswap V3 and PancakeSwap V3 Swap event signatures (Pancake adds two
# protocol-fee fields, so the topic differs).
SWAP_TOPICS = [
    "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67",
    "0x19b47279256b2a23a1665c810c8d55a1758940ee09377d4f8d26497a3577dc83",
]


class ThrottledRpc(EvmRpcClient):
    """The project's client with a hard 2 requests/second gate."""

    MIN_GAP = 0.5

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._gate = asyncio.Lock()
        self._last = 0.0

    async def _post(self, chain: str, payload: object) -> object:
        async with self._gate:
            wait = self._last + self.MIN_GAP - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self._last = time.monotonic()
        return await super()._post(chain, payload)

    async def raw(self, chain: str, method: str, params: list) -> object:
        return await self._result(chain, method, params)


def bps(a: float, b: float) -> float:
    return (a / b - 1.0) * 1e4 if b else float("nan")


async def fetch_dexscreener(session: aiohttp.ClientSession) -> dict[str, dict]:
    url = "https://api.dexscreener.com/latest/dex/pairs/bsc/" + ",".join(POOLS.values())
    async with session.get(url, headers={"User-Agent": "arbsim-audit/1.0"}) as resp:
        payload = await resp.json(content_type=None)
    rows = payload.get("pairs") or []
    return {row["pairAddress"].lower(): row for row in rows}


async def kucoin_bnb_price(session: aiohttp.ClientSession) -> float:
    url = "https://api.kucoin.com/api/v1/market/orderbook/level1?symbol=BNB-USDT"
    async with session.get(url) as resp:
        payload = await resp.json(content_type=None)
    data = payload.get("data") or {}
    bid, ask = float(data.get("bestBid", 0)), float(data.get("bestAsk", 0))
    return 0.5 * (bid + ask) if bid and ask else float(data.get("price", 0))


async def main() -> int:
    report: dict = {"at": time.time(), "pools": {}, "gas": {}}
    log_lines: list[str] = []

    def say(line: str = "") -> None:
        print(line, flush=True)
        log_lines.append(line)

    endpoints = {"bsc": ("https://bsc-rpc.publicnode.com", "https://bsc-dataseed.binance.org")}
    parser = DexScreenerClient(http=None)  # only _parse_pair is used (pure)

    async with aiohttp.ClientSession() as session, ThrottledRpc(endpoints=endpoints, timeout_seconds=20.0) as rpc:
        feed = await fetch_dexscreener(session)
        say(f"DexScreener returned {len(feed)} of {len(POOLS)} pools")

        # ---- 1 + 2: identity, price, synthetic model vs quoter -------------
        for token, address in POOLS.items():
            row = feed.get(address.lower())
            entry: dict = {"address": address}
            report["pools"][token] = entry
            if row is None:
                say(f"{token}: no DexScreener row; skipped")
                continue
            pool = parser._parse_pair(row)
            if pool is None:
                say(f"{token}: DexScreener row unparseable; skipped")
                continue
            entry["feed"] = {
                "base": pool.base_symbol, "quote": pool.quote_symbol,
                "price_native": pool.price_native, "price_usd": pool.price_usd,
                "liquidity_usd": pool.liquidity_usd, "labels": list(pool.labels),
                "reserve_source": pool.reserve_source, "reserve_error": pool.reserve_error,
                "table_fee_bps": pool.fee * 1e4,
            }
            identity = await rpc.identity("bsc", address)
            if identity is None:
                say(f"{token}: identity unreadable")
                continue
            entry["identity"] = {
                "kind": identity.kind, "token0": identity.token0, "token1": identity.token1,
                "decimals0": identity.decimals0, "decimals1": identity.decimals1,
                "fee_bps": identity.fee_bps,
            }
            reading = await rpc.read_price("bsc", address, pool.base_address, pool.quote_address)
            if reading is None:
                say(f"{token}: read_price failed")
                continue
            price_diff = bps(reading.price_native, pool.price_native)
            entry["chain_price_native"] = reading.price_native
            entry["chain_vs_feed_bps"] = price_diff
            say(f"\n{token} {pool.base_symbol}/{pool.quote_symbol} {address}")
            say(f"  kind={identity.kind} fee()={identity.fee_bps} bps (table {pool.fee*1e4:.0f}) "
                f"dec0={identity.decimals0} dec1={identity.decimals1} base_is_token0={pool.base_address.lower()==identity.token0}")
            say(f"  feed priceNative={pool.price_native:.10g} chain={reading.price_native:.10g} diff={price_diff:+.1f} bps; "
                f"feed reserve_source={pool.reserve_source} err={pool.reserve_error*100:.1f}% tvl=${pool.liquidity_usd:,.0f}")

            fee_bps = reading.fee_bps if reading.fee_bps is not None else identity.fee_bps
            snapshot = pool.repriced(
                price_native=reading.price_native, reserve_base=reading.reserve_base,
                reserve_quote=reading.reserve_quote, observed_at=reading.observed_at, fee_bps=fee_bps,
            )
            model = snapshot.to_pool()
            entry["synthetic"] = {
                "reserve_base": snapshot.reserve_base, "reserve_quote": snapshot.reserve_quote,
                "reserve_source": snapshot.reserve_source, "fee": snapshot.fee,
            }
            say(f"  synthetic reserves: base={snapshot.reserve_base:,.2f} quote={snapshot.reserve_quote:,.2f} "
                f"(${snapshot.reserve_quote * snapshot.price_usd / snapshot.price_native:,.0f} a side) fee={snapshot.fee*1e4:.0f} bps")

            if pool.base_address.lower() == identity.token0:
                dec_base, dec_quote = identity.decimals0, identity.decimals1
            else:
                dec_base, dec_quote = identity.decimals1, identity.decimals0
            quote_usd = snapshot.price_usd / snapshot.price_native

            quotes = []
            for size in SIZES:
                for side, tin, tout, din, dout, px in (
                    (Side.SELL_BASE, pool.base_address, pool.quote_address, dec_base, dec_quote, snapshot.price_usd),
                    (Side.BUY_BASE, pool.quote_address, pool.base_address, dec_quote, dec_base, quote_usd),
                ):
                    qty = size / px
                    raw_in = int(qty * 10**din)
                    model_out = amount_out(model, qty, side)
                    model_slip = slippage_exact(model, qty, side)
                    quoted = await quote_exact_in(
                        rpc, "bsc", "pancakeswap", tin, tout, raw_in, din, dout, model_out,
                        kind="v3", fee_bps=fee_bps,
                    )
                    if quoted is None:
                        say(f"  ${size:>6.0f} {side.value:9} quoter: no answer")
                        quotes.append({"size": size, "side": side.value, "quoted": None})
                        continue
                    # router's own realised impact vs spot, net of the fee
                    spot = (model.reserve_quote / model.reserve_base) if side is Side.SELL_BASE else (model.reserve_base / model.reserve_quote)
                    router_slip = 1.0 - (quoted.amount_out / (qty * (1 - model.fee))) / spot
                    rec = {
                        "size": size, "side": side.value, "model_out": model_out,
                        "router_out": quoted.amount_out, "disagreement_bps": quoted.disagreement_bps,
                        "model_slippage_bps": model_slip * 1e4, "router_slippage_bps": router_slip * 1e4,
                    }
                    quotes.append(rec)
                    say(f"  ${size:>6.0f} {side.value:9} model_out={model_out:.6g} router_out={quoted.amount_out:.6g} "
                        f"router-vs-model={quoted.disagreement_bps:+7.2f} bps | impact model={model_slip*1e4:6.2f} router={router_slip*1e4:6.2f} bps")
            entry["quotes"] = quotes

        # ---- 3: the project's own auditor verdict on POP ------------------
        say("\nDepthAuditor._ceiling_for on POP (the engine's own ladder, both directions):")
        row = feed.get(POOLS["POP"].lower())
        if row is not None:
            pool = parser._parse_pair(row)
            route = Route(token_symbol="POP", strategy=Strategy.TWO_POINT, pool=pool, cex_symbol="POP-USDT")
            auditor = DepthAuditor(rpc)
            try:
                ceiling, shortfall = await auditor._ceiling_for(route)
                say(f"  ceiling=${ceiling:.0f} shortfall_at_stop={shortfall:+.2f} bps (0 = every size passed)")
                report["pop_auditor"] = {"ceiling_usd": ceiling, "shortfall_bps": shortfall}
            except Exception as exc:  # noqa: BLE001
                say(f"  auditor raised {type(exc).__name__}: {exc}")
                report["pop_auditor"] = {"error": repr(exc)}

        # ---- 4: gas -------------------------------------------------------
        say("\nGas:")
        gas_price = await rpc.gas_price("bsc")
        base_fee = await rpc.base_fee("bsc")
        tip = await rpc.max_priority_fee("bsc")
        bnb = await kucoin_bnb_price(session)
        usd = gas_usd_from_price(gas_price, bnb)
        report["gas"] = {
            "eth_gasPrice_gwei": gas_price / 1e9,
            "baseFee_gwei": None if base_fee is None else base_fee / 1e9,
            "maxPriorityFee_gwei": None if tip is None else tip / 1e9,
            "bnb_usd": bnb, "swap_usd_at_150k": usd,
        }
        say(f"  eth_gasPrice={gas_price/1e9:.4f} gwei baseFee={'n/a' if base_fee is None else f'{base_fee/1e9:.4f}'} gwei "
            f"tip={'n/a' if tip is None else f'{tip/1e9:.4f}'} gwei BNB=${bnb:.2f} -> 150k gas = ${usd:.5f}")

        # recent real swaps on the POP pool: what did they actually burn?
        head = await rpc.block_number("bsc")
        logs = await rpc.raw("bsc", "eth_getLogs", [{
            "fromBlock": hex(head - 1500), "toBlock": hex(head),
            "address": POOLS["POP"], "topics": [SWAP_TOPICS],
        }])
        tx_hashes: list[str] = []
        for log in logs if isinstance(logs, list) else []:
            h = log.get("transactionHash")
            if h and h not in tx_hashes:
                tx_hashes.append(h)
        say(f"  POP pool: {len(logs) if isinstance(logs, list) else 0} Swap logs in the last 1,500 blocks, {len(tx_hashes)} txs; sampling the last 6")
        samples = []
        for h in tx_hashes[-6:]:
            receipt = await rpc.receipt("bsc", h)
            if not receipt:
                continue
            gas_used = int(receipt["gasUsed"], 16)
            eff = int(receipt.get("effectiveGasPrice", "0x0"), 16)
            swaps_in_tx = sum(1 for lg in receipt.get("logs", []) if lg.get("topics") and lg["topics"][0] in SWAP_TOPICS)
            n_logs = len(receipt.get("logs", []))
            samples.append({"tx": h, "gas_used": gas_used, "effective_gwei": eff / 1e9, "swap_events": swaps_in_tx,
                            "logs": n_logs, "cost_usd": eff * gas_used / 1e18 * bnb, "to": receipt.get("to")})
            say(f"    {h[:14]} gasUsed={gas_used:>8,} price={eff/1e9:.4f} gwei swaps_in_tx={swaps_in_tx} logs={n_logs} cost=${eff*gas_used/1e18*bnb:.5f} to={receipt.get('to')}")
        report["gas"]["recent_pop_swaps"] = samples
        say(f"  rpc requests made: {rpc.request_count}, failures: {rpc.failure_count}")

    (OUT_DIR / "chain_check.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    (OUT_DIR / "chain_check.log").write_text("\n".join(log_lines) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
