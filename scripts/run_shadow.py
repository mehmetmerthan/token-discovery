"""Compare the simulator's modelled fill against what the venues would give.

Places nothing.  Signs nothing.  Needs no API key.

The 24-hour run's ~40 bps edge rests entirely on a model of the DEX leg --
constant product over ``getReserves()``.  This asks the router the same
question we would ask it when trading, via ``getAmountsOut``, and records
the disagreement.  A systematic shortfall larger than the edge would mean
the edge was never there, and finding that out here costs hours rather than
a position.

    python -m scripts.run_shadow --duration 1800 --notional 50

Then read the distribution rather than an average:

    python -m scripts.analyse_shadow out/shadow.jsonl
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arbsim.config import Config
from arbsim.core.models import Strategy
from arbsim.discovery.discover import DiscoveryPipeline
from arbsim.exchanges.dexscreener import DexScreenerClient
from arbsim.exchanges.evm_rpc import PUBLIC_ENDPOINTS, EvmRpcClient
from arbsim.exchanges.http import DiskCache, HttpClient
from arbsim.exchanges.kucoin import KuCoinClient
from arbsim.live.shadow import ShadowRecorder, ShadowRun, observe_route

logger = logging.getLogger("shadow")

DEFAULT_TOKENS = ("VIRTUAL", "TUT", "BR", "DEUS")


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="run_shadow",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--duration", type=float, default=1800.0)
    parser.add_argument("--interval", type=float, default=5.0)
    parser.add_argument("--tokens", type=str, default=",".join(DEFAULT_TOKENS))
    parser.add_argument(
        "--notional",
        type=float,
        default=50.0,
        help="trade size to quote, in USD; match what a live test would send",
    )
    parser.add_argument("--output", type=str, default="out/shadow.jsonl")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

    wanted = {t.strip().upper() for t in args.tokens.split(",") if t.strip()}
    config = Config()
    config.filters.allowed_chains = tuple(PUBLIC_ENDPOINTS)
    cache = DiskCache(config.runtime.cache_dir, config.runtime.cache_ttl_seconds)

    async with HttpClient(
        rate_per_second=config.runtime.kucoin_rate_limit_per_second, cache=cache
    ) as kucoin_http, HttpClient(
        rate_per_second=config.runtime.dexscreener_rate_limit_per_second
    ) as dex_http, EvmRpcClient(timeout_seconds=config.rpc.timeout_seconds) as rpc:
        kucoin = KuCoinClient(kucoin_http)
        dexscreener = DexScreenerClient(
            dex_http,
            config.fees.dex_fee_overrides,
            config.filters.concentration_factor,
        )
        discovery = await DiscoveryPipeline(kucoin, dexscreener, config).run()

        best: dict[str, object] = {}
        for route in discovery.routes:
            if route.token_symbol not in wanted:
                continue
            current = best.get(route.token_symbol)
            if current is None or route.pool.liquidity_usd > current.pool.liquidity_usd:
                best[route.token_symbol] = route
        routes = list(best.values())
        missing = wanted - set(best)
        if missing:
            logger.warning("not in discovery today: %s", ", ".join(sorted(missing)))
        if not routes:
            print("None of the requested tokens are routable today.", file=sys.stderr)
            return 1

        print(
            f"\nShadowing {len(routes)} route(s) every {args.interval:.0f}s for "
            f"{args.duration / 60:.0f} min at ${args.notional:,.0f} per quote."
        )
        print("Nothing is signed and nothing is sent.\n")
        for route in routes:
            print(
                f"  {route.token_symbol:9} {route.pool.chain_id:9} "
                f"{route.pool.dex_id:12} {route.strategy.value}"
            )
        print()

        run = ShadowRun()
        deadline = time.time() + args.duration
        with ShadowRecorder(args.output) as recorder:
            try:
                while time.time() < deadline:
                    started = time.monotonic()
                    tickers = await kucoin.fetch_tickers()
                    pools = await dexscreener.refresh_pools(
                        [route.pool for route in routes]
                    )
                    for route in routes:
                        snapshot = pools.get(route.pool.pair_address) or route.pool
                        bridge_price = 1.0
                        if route.strategy is Strategy.TRIANGULAR:
                            row = tickers.get(route.bridge_symbol) or {}
                            try:
                                bridge_price = float(row.get("buy") or 0.0)
                            except (TypeError, ValueError):
                                bridge_price = 0.0
                            if bridge_price <= 0:
                                run.skip("no bridge price")
                                continue
                        book = tickers.get(route.cex_symbol) or {}
                        try:
                            bid = float(book.get("buy") or 0.0)
                            ask = float(book.get("sell") or 0.0)
                        except (TypeError, ValueError):
                            run.skip("no top of book")
                            continue

                        observation = await observe_route(
                            route,
                            snapshot,
                            bridge_price,
                            bid,
                            ask,
                            args.notional,
                            config,
                            rpc,
                            run,
                        )
                        if observation is not None:
                            recorder.write(observation)
                            run.observations += 1

                    remaining = max(0.0, deadline - time.time())
                    print(
                        f"  {run.observations:,} observations, {run.quoted:,} quoted"
                        f"   {remaining / 60:5.1f} min left",
                        end="\r",
                        flush=True,
                    )
                    elapsed = time.monotonic() - started
                    await asyncio.sleep(max(0.0, args.interval - elapsed))
            except (KeyboardInterrupt, asyncio.CancelledError):
                print("\nInterrupted; what was recorded stays usable.", file=sys.stderr)

    print(f"\n\n{run.observations:,} observations, {run.quoted:,} with a router quote.")
    if run.skipped:
        print("skipped:")
        for reason, count in sorted(run.skipped.items(), key=lambda kv: -kv[1]):
            print(f"  {count:6,}  {reason}")
    print(f"\nNow run:  python -m scripts.analyse_shadow {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
