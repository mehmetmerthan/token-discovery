"""Build the KuCoin + BSC route universe, write it to the shared state, print it.

    python -m scripts.multi_universe [--db runs/multi/state.db]

Reads only public data: KuCoin's markets, tickers and currency records,
DexScreener's BSC pools for every BEP20 contract KuCoin credits, the pools
themselves on chain (tokens, fee tier, factory), a transfer-tax probe per
token, and the futures listings for the perp column.  About a minute.
The scanner (``scripts/multi_scan.py``) builds and refreshes the same
universe by itself; this shows it on its own.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arbsim.exchanges.dexscreener import DexScreenerClient  # noqa: E402
from arbsim.exchanges.evm_rpc import EvmRpcClient  # noqa: E402
from arbsim.exchanges.http import HttpClient  # noqa: E402
from arbsim.multi.store import Store  # noqa: E402
from arbsim.multi.universe import UniverseBuilder, UniverseSettings  # noqa: E402

DEFAULT_DB = "runs/multi/state.db"


def universe_lines(specs: list[dict], funnel: dict) -> list[str]:
    """The universe as the operator reads it: the funnel, then every route."""
    lines = [
        f"  KuCoin USDT markets {funnel.get('usdt_markets', 0)}, with a BEP20 contract "
        f"{funnel.get('bep20_tokens', 0)}, with a BSC pool above the TVL floor {funnel.get('with_pools', 0)}",
        f"  routes {funnel.get('routes', 0)}: tradable {funnel.get('tradable', 0)}, on the list "
        f"{funnel.get('on_list', 0)}, tradable and on the list {funnel.get('tradable_on_list', 0)}",
        "",
        f"  {'route':<28} {'pool':<12} {'kind':<4} {'fee':>5} {'TVL':>11} {'turnover':>10} {'taker':>5} "
        f"{'wd fee':>12} {'perp':<4} status",
    ]

    def order(spec: dict) -> tuple:
        return (bool(spec["offlist"]), not spec["tradable"], -(spec.get("cex_volume_24h_usd") or 0.0))

    for spec in sorted(specs, key=order):
        fee = spec.get("fee_bps")
        taker = spec.get("cex_taker_fee")
        status = ("OFF: " + "; ".join(spec["offlist"])) if spec["offlist"] else (
            "tradable" if spec["tradable"] else "not tradable yet: " + spec["tradable_reason"])
        lines.append(
            f"  {spec['symbol'] + ' ' + spec['quote_symbol']:<28} {spec['pool'][:10]:<12} {spec.get('kind') or '?':<4} "
            f"{'' if fee is None else f'{fee:g}':>5} ${spec.get('tvl_usd') or 0:>10,.0f} "
            f"${spec.get('cex_volume_24h_usd') or 0:>9,.0f} {'' if taker is None else f'{taker * 1e4:.0f}':>5} "
            f"{(spec.get('withdraw_fee') or 0):>12g} {'yes' if spec.get('perp') else 'no':<4} {status}"
        )
    return lines


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="multi_universe", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--min-tvl", type=float, default=UniverseSettings.min_pool_tvl_usd)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(message)s")
    store = Store(args.db)
    async with HttpClient(rate_per_second=6.0) as http, HttpClient(rate_per_second=4.0) as dex_http, \
            EvmRpcClient() as rpc:
        builder = UniverseBuilder(http, DexScreenerClient(dex_http, {}, 1.0), rpc,
                                  UniverseSettings(min_pool_tvl_usd=args.min_tvl))
        result = await builder.build(previous=store.routes())
    store.upsert_routes(result.specs)
    store.set_meta("universe", {"funnel": result.funnel, "router_factories": result.router_factories,
                                "perps": sorted(result.perps)})
    print(f"  universe built in {result.elapsed_s:.0f} s, written to {args.db}")
    print("\n".join(universe_lines(result.specs, result.funnel)))
    store.close()
    return 0


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    raise SystemExit(asyncio.run(main()))
