"""Does the model's swap output hold as the trade gets bigger?

Places nothing.  Signs nothing.  Needs no API key.

Three quarters of the twelve-hour run's profit came from pools whose depth
the simulator does not measure.  A concentrated pool's ``liquidity_usd`` is
a total, not a depth: the liquidity may sit in a narrow band near spot, or
far from it, and constant product over a reserve synthesised from that total
cannot tell the difference.  Whatever the model says about price impact on
such a pool is an assumption.

``run_shadow`` already compares the model against the router, but it quotes
one size per run, so size and time are confounded -- BR read -77 bps at $25,
-26 at $100 and -419 at $250, which says nothing about depth because each
number came from a different minute of the day.

This quotes every size against the *same* pool snapshot inside one tick, so
the only thing that varies is the size.  Two shapes and two conclusions:

``flat``
    The shortfall is a constant, so it is a fee or a pool we are not
    modelling, and it applies to the smallest trade as much as the largest.

``growing``
    The shortfall is price impact the model under-counts, and there is a
    size above which the edge is not there.  That size is the number worth
    knowing before anything goes live.

    python -m scripts.measure_depth_curve --duration 900 --tokens AKE,HANA
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import statistics
import sys
import time
from collections import defaultdict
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

logger = logging.getLogger("depthcurve")

DEFAULT_SIZES = (25.0, 50.0, 100.0, 250.0, 500.0, 1000.0)
"""Spanning the range the engine can send, from the gas floor to full capital."""


async def _confirm(rpc, routes) -> dict:
    """Re-price each pool from the chain, the way the engine does.

    Keyed by lowercased pair address.  A pool that cannot be read is simply
    absent, and the caller falls back to the feed snapshot for it -- the
    same choice the engine makes, and it is recorded in the observation's
    ``price_source`` so a feed-priced row can be told from a confirmed one.
    """
    requests = [
        (r.pool.chain_id, r.pool.pair_address, r.pool.base_address, r.pool.quote_address)
        for r in routes
        if rpc.supports(r.pool.chain_id) and r.pool.base_address and r.pool.quote_address
    ]
    if not requests:
        return {}
    try:
        readings = await rpc.read_prices(requests)
    except Exception as exc:  # noqa: BLE001 - one tick, not the run
        logger.debug("chain confirmation failed: %s", exc)
        return {}

    out: dict = {}
    for route in routes:
        pool = route.pool
        reading = readings.get(f"{pool.chain_id}:{pool.pair_address.lower()}")
        if reading is None:
            continue
        try:
            out[pool.pair_address.lower()] = pool.repriced(
                price_native=reading.price_native,
                reserve_base=reading.reserve_base,
                reserve_quote=reading.reserve_quote,
                observed_at=reading.observed_at,
                fee_bps=reading.fee_bps,
            )
        except ValueError as exc:
            logger.debug("cannot reprice %s: %s", route.route_id, exc)
    return out


def _verdict(medians: dict[float, float], sizes: list[float]) -> str:
    """Flat shortfall or growing one? The distinction decides what to fix."""
    present = [s for s in sizes if s in medians]
    if len(present) < 3:
        return "too few sizes quoted to tell"
    small, large = medians[present[0]], medians[present[-1]]
    spread = max(medians.values()) - min(medians.values())
    if spread < 15.0:
        return f"FLAT ({spread:.0f} bps across {present[0]:.0f}-{present[-1]:.0f}): not depth, a fee or the wrong pool"
    if large < small - 15.0:
        return f"GROWING ({small:.0f} -> {large:.0f} bps): real price impact the model under-counts"
    return f"NOISY (spread {spread:.0f} bps, no monotone trend): needs a longer run"


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="measure_depth_curve",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--duration", type=float, default=900.0)
    parser.add_argument("--interval", type=float, default=15.0)
    parser.add_argument("--tokens", type=str, required=True)
    parser.add_argument(
        "--sizes",
        type=str,
        default=",".join(str(int(s)) for s in DEFAULT_SIZES),
        help="USD trade sizes to quote, all within one tick",
    )
    parser.add_argument("--output", type=str, default="out/depth_curve.jsonl")
    parser.add_argument(
        "--no-confirm",
        action="store_true",
        help="price the model off the feed instead of the chain, which measures "
        "feed staleness as well as model error",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

    sizes = sorted(float(s) for s in args.sizes.split(",") if s.strip())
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
            f"\nQuoting {len(routes)} route(s) at {len(sizes)} sizes per tick, "
            f"every {args.interval:.0f}s for {args.duration / 60:.0f} min."
        )
        print("Nothing is signed and nothing is sent.\n")

        run = ShadowRun()
        # token -> size -> disagreements
        curve: dict[str, dict[float, list[float]]] = defaultdict(
            lambda: defaultdict(list)
        )
        deadline = time.time() + args.duration
        with ShadowRecorder(args.output) as recorder:
            try:
                while time.time() < deadline:
                    started = time.monotonic()
                    tickers = await kucoin.fetch_tickers()
                    pools = await dexscreener.refresh_pools(
                        [route.pool for route in routes]
                    )
                    # The engine chain-confirms a route before trading it, so
                    # comparing a feed-priced model against a chain-priced
                    # router would charge the model for staleness the engine
                    # never suffers. Confirm first, as the engine does, and
                    # the remaining gap is model error and nothing else.
                    confirmed = await _confirm(rpc, routes) if not args.no_confirm else {}

                    for route in routes:
                        # One snapshot for every size: the whole point is that
                        # nothing but the size may differ between the quotes.
                        snapshot = (
                            confirmed.get(route.pool.pair_address.lower())
                            or pools.get(route.pool.pair_address)
                            or route.pool
                        )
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

                        for size in sizes:
                            observation = await observe_route(
                                route,
                                snapshot,
                                bridge_price,
                                bid,
                                ask,
                                size,
                                config,
                                rpc,
                                run,
                            )
                            if observation is None:
                                continue
                            recorder.write(observation)
                            run.observations += 1
                            if observation.quoted:
                                curve[route.token_symbol][size].append(
                                    observation.disagreement_bps
                                )

                    remaining = max(0.0, deadline - time.time())
                    print(
                        f"  {run.observations:,} quotes   {remaining / 60:5.1f} min left",
                        end="\r",
                        flush=True,
                    )
                    elapsed = time.monotonic() - started
                    await asyncio.sleep(max(0.0, args.interval - elapsed))
            except KeyboardInterrupt:
                print("\nstopped early; reporting what was measured\n")

    print("\n" + "=" * 92)
    print("DEPTH CURVE -- median model-vs-router disagreement, by size, same tick")
    print("=" * 92)
    if not curve:
        print("\nNothing was quoted. The routers declined every size.")
        return 1

    header = "{:9}".format("TOKEN") + "".join(
        "{:>9}".format("$%d" % s) for s in sizes
    )
    print("\n" + header)
    verdicts: dict[str, str] = {}
    for token in sorted(curve):
        medians = {
            size: statistics.median(v) for size, v in curve[token].items() if v
        }
        row = "{:9}".format(token) + "".join(
            "{:9.1f}".format(medians[s]) if s in medians else "{:>9}".format("-")
            for s in sizes
        )
        print(row)
        verdicts[token] = _verdict(medians, sizes)

    print("\nVERDICT")
    for token in sorted(verdicts):
        print(f"  {token:9} {verdicts[token]}")
    print(
        "\n  A negative number means the router pays less than the model predicted."
        "\n  Compare it against the route's edge: a shortfall larger than the edge"
        "\n  means the edge was never there at that size."
    )
    print("=" * 92)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
