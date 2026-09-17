"""How long does an arbitrage gap actually stay open?

Every one of the 332 trades in the 24-hour run recorded exactly 0.00 bps of
drift, because the simulated taker executes in the same instant it observes
a price.  There is no clock between deciding and filling.  Real execution
takes one to three seconds -- decide, sign, broadcast, wait for inclusion --
and during that window the pool moves and other bots see the same gap.

That is the largest untested assumption in the system, and the temptation is
to bolt a delay parameter onto the simulator.  That would be a guess wearing
the clothes of evidence: set it to one second and the strategy profits, set
it to five and it does not, and the answer says nothing about the market.
The same shape of error produced GIGGLE, AIN and POP.

So this measures instead.  It samples the shortlisted routes about once a
second -- pool price read from the chain, top of book from KuCoin -- and
writes the raw series.  No trading, no assumptions, no derived verdict:
``analyse_gap_persistence.py`` turns the series into a survival curve, so
one recording can answer questions we have not thought of yet.

The 24-hour run already hints at the answer.  It logged 2,115 stale-repeat
rejections -- gaps still present a full cycle later at an unmoved price --
of which 1,681 were on the four routes here.  But a 20-second cycle can only
say "longer than 20 seconds"; this says how much longer, and how the gap
decays while it lasts.

What it cannot measure is competition.  Whether *we* win the race for a gap
others can also see is only answerable by participating.

    python -m scripts.measure_gap_persistence --duration 3600
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arbsim.config import Config
from arbsim.core.amm import Side, slippage_exact
from arbsim.core.models import Strategy
from arbsim.discovery.discover import DiscoveryPipeline
from arbsim.exchanges.dexscreener import DexScreenerClient
from arbsim.exchanges.evm_rpc import PUBLIC_ENDPOINTS, EvmRpcClient
from arbsim.exchanges.http import DiskCache, HttpClient
from arbsim.exchanges.kucoin import KuCoinClient
from arbsim.sim.quoting import breakeven_spread_bps, reference_price_usd

logger = logging.getLogger("persistence")

# The routes the 24-hour run actually traded profitably, which are the only
# ones whose persistence decides anything.  Others can be added but each
# costs an RPC read per sample, and the sampling rate is the point.
DEFAULT_TOKENS = ("VIRTUAL", "TUT", "BR", "DEUS")


def _edge_bps(reference: float, bid: float, ask: float) -> float:
    """Best gap available to a taker in either direction, before costs.

    Identical to the engine's screening calculation, deliberately: a
    persistence measured against a different definition of "gap" would not
    describe the thing the simulator trades.
    """
    if reference <= 0 or bid <= 0 or ask <= 0:
        return 0.0
    sell_cex = (bid / reference - 1.0) * 10_000.0
    buy_cex = (1.0 - ask / reference) * 10_000.0
    return max(sell_cex, buy_cex)


async def sample_loop(
    routes: list,
    kucoin: KuCoinClient,
    rpc: EvmRpcClient,
    config: Config,
    notionals: dict,
    duration: float,
    interval: float,
    out_path: Path,
) -> dict:
    """Record pool price, top of book and edge for each route, ~1/second."""
    deadline = time.time() + duration
    written = 0
    failures = 0
    handle = out_path.open("a", encoding="utf-8")
    try:
        while time.time() < deadline:
            started = time.monotonic()
            try:
                tickers = await kucoin.fetch_tickers()
            except Exception as exc:  # noqa: BLE001 - one bad sample, not a run
                failures += 1
                logger.debug("ticker fetch failed: %s", exc)
                await asyncio.sleep(interval)
                continue

            reads = await rpc.read_prices(
                [
                    (
                        route.pool.chain_id,
                        route.pool.pair_address,
                        route.pool.base_address,
                        route.pool.quote_address,
                    )
                    for route in routes
                ]
            )

            now = time.time()
            for route in routes:
                key = f"{route.pool.chain_id}:{route.pool.pair_address.lower()}"
                reading = reads.get(key)
                if reading is None:
                    failures += 1
                    continue

                bridge_price = 1.0
                if route.strategy is Strategy.TRIANGULAR:
                    bridge = tickers.get(route.bridge_symbol) or {}
                    try:
                        bridge_price = float(bridge.get("buy") or 0.0)
                    except (TypeError, ValueError):
                        bridge_price = 0.0
                    if bridge_price <= 0:
                        failures += 1
                        continue

                try:
                    pool = route.pool.repriced(
                        price_native=reading.price_native,
                        reserve_base=reading.reserve_base,
                        reserve_quote=reading.reserve_quote,
                        observed_at=reading.observed_at,
                    ).to_pool()
                except ValueError:
                    failures += 1
                    continue

                reference = reference_price_usd(route, pool, bridge_price)
                book = tickers.get(route.cex_symbol) or {}
                try:
                    bid = float(book.get("buy") or 0.0)
                    ask = float(book.get("sell") or 0.0)
                except (TypeError, ValueError):
                    failures += 1
                    continue

                notional = notionals[route.route_id]
                quantity = notional / reference if reference > 0 else 0.0
                dex_slip = (
                    slippage_exact(pool, quantity, Side.SELL_BASE)
                    if quantity > 0
                    else 0.0
                )
                breakeven = breakeven_spread_bps(
                    route, config, notional, dex_slip, 0.0
                )

                handle.write(
                    json.dumps(
                        {
                            "t": round(now, 3),
                            "route": route.route_id,
                            "token": route.token_symbol,
                            "chain": route.pool.chain_id,
                            "reference": reference,
                            "bid": bid,
                            "ask": ask,
                            "edge_bps": round(_edge_bps(reference, bid, ask), 4),
                            "breakeven_bps": round(breakeven, 4),
                            "notional": round(notional, 2),
                        }
                    )
                    + "\n"
                )
                written += 1
            handle.flush()

            elapsed = time.monotonic() - started
            await asyncio.sleep(max(0.0, interval - elapsed))
    finally:
        handle.close()
    return {"samples": written, "failures": failures}


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="measure_gap_persistence",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--duration", type=float, default=3600.0)
    parser.add_argument(
        "--interval",
        type=float,
        default=1.0,
        help="seconds between samples; 1s is the point of the exercise",
    )
    parser.add_argument(
        "--tokens",
        type=str,
        default=",".join(DEFAULT_TOKENS),
        help="comma-separated tokens to watch",
    )
    parser.add_argument("--output", type=str, default="out/persistence.jsonl")
    parser.add_argument(
        "--notional",
        type=float,
        default=0.0,
        help="trade size costs are quoted at; 0 uses the config max trade",
    )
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
        discovery = await DiscoveryPipeline(
            kucoin,
            DexScreenerClient(
                dex_http,
                config.fees.dex_fee_overrides,
                config.filters.concentration_factor,
            ),
            config,
        ).run()

        routes = [r for r in discovery.routes if r.token_symbol in wanted]
        # One route per token: the deepest pool, which is the one the engine
        # would have traded. Sampling several pools per token would spend the
        # request budget on breadth when the question is about resolution.
        best: dict[str, object] = {}
        for route in routes:
            current = best.get(route.token_symbol)
            if current is None or route.pool.liquidity_usd > current.pool.liquidity_usd:
                best[route.token_symbol] = route
        routes = list(best.values())

        missing = wanted - {r.token_symbol for r in routes}
        if missing:
            logger.warning("not in discovery today: %s", ", ".join(sorted(missing)))
        if not routes:
            print("None of the requested tokens are routable today.", file=sys.stderr)
            return 1

        nominal = args.notional or config.capital.resolved_max_trade_usd()
        notionals = {r.route_id: nominal for r in routes}

        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        print(
            f"\nWatching {len(routes)} route(s) every {args.interval:.1f}s for "
            f"{args.duration / 60:.0f} min, costs quoted at ${nominal:,.0f}:"
        )
        for route in routes:
            print(
                f"  {route.token_symbol:9} {route.pool.chain_id:9} "
                f"{route.pool.dex_id:12} {route.strategy.value}"
            )
        print(f"\nAppending to {out_path}. Ctrl-C stops early; the series stays usable.\n")

        try:
            stats = await sample_loop(
                routes,
                kucoin,
                rpc,
                config,
                notionals,
                args.duration,
                args.interval,
                out_path,
            )
        except (KeyboardInterrupt, asyncio.CancelledError):
            print("\nInterrupted; the series so far is on disk.", file=sys.stderr)
            return 0

    print(
        f"\n{stats['samples']:,} samples written, {stats['failures']:,} skipped."
        f"\nNow run:  python -m scripts.analyse_gap_persistence {out_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
