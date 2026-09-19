"""How far does a pool move between deciding to trade and the trade landing?

Places nothing.  Signs nothing.  Needs no API key.

Every simulated trade so far has won -- 42 of 42 in the twelve-hour run --
and that is not luck.  The engine prices a cycle from a chain-confirmed
snapshot, decides on that price, and then fills at that same price.  The
decision comment says so plainly: "every input to the outcome is known ...
the loss only exists if we act."  That is true only if the state used to
price the trade is still the state when the trade executes.

It is not.  A transaction is submitted at T and lands at T+L, and in that
window the pool moves -- ordinary flow, and other searchers racing for the
same gap.  The engine models no such window, so no trade can lose, and the
profit it reports is an upper bound rather than an expectation.

Modelling that window requires knowing how big it is, and guessing would
repeat the mistake that has cost us every time: a value assumed instead of
measured.  So this measures it.  Each pool is read from the chain as fast
as the endpoint allows, and the price series is turned into the
distribution of absolute price change over each horizon::

    drift(L) = | price(t + L) / price(t) - 1 |

Read the tail, not the mean.  A median drift well inside the route's edge
says little; it is the 90th and 99th percentiles that decide how often a
cycle that priced out positive lands as a loss.

    python -m scripts.measure_execution_drift --duration 600 --tokens AKE,HANA
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import statistics
import sys
import time
from bisect import bisect_left
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arbsim.config import Config
from arbsim.discovery.discover import DiscoveryPipeline
from arbsim.exchanges.dexscreener import DexScreenerClient
from arbsim.exchanges.evm_rpc import PUBLIC_ENDPOINTS, EvmRpcClient
from arbsim.exchanges.http import DiskCache, HttpClient
from arbsim.exchanges.kucoin import KuCoinClient

logger = logging.getLogger("drift")

DEFAULT_HORIZONS = (1.0, 2.0, 5.0, 10.0, 30.0)
"""A block or two on a fast chain, up to a slow confirmation on Ethereum."""


def _drift_at(series: list[tuple[float, float]], horizon: float) -> list[float]:
    """Absolute relative price change over ``horizon`` seconds, in bps.

    Pairs each sample with the first sample at least ``horizon`` later, so a
    gap in the series widens the horizon rather than inventing a reading for
    a moment that was never observed.  A pair stretched more than twice the
    horizon is dropped instead: it measures a different question.
    """
    times = [t for t, _ in series]
    out: list[float] = []
    for index, (start_t, start_price) in enumerate(series):
        if start_price <= 0:
            continue
        target = start_t + horizon
        j = bisect_left(times, target, lo=index + 1)
        if j >= len(series):
            break
        end_t, end_price = series[j]
        if end_price <= 0 or end_t - start_t > horizon * 2:
            continue
        out.append(abs(end_price / start_price - 1.0) * 10_000.0)
    return out


def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(fraction * len(ordered)))
    return ordered[index]


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="measure_execution_drift",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--duration", type=float, default=600.0)
    parser.add_argument(
        "--interval",
        type=float,
        default=1.0,
        help="seconds between chain reads; the floor on every horizon",
    )
    parser.add_argument("--tokens", type=str, required=True)
    parser.add_argument(
        "--horizons",
        type=str,
        default=",".join(str(h) for h in DEFAULT_HORIZONS),
        help="latency windows to report, in seconds",
    )
    parser.add_argument("--output", type=str, default="out/execution_drift.jsonl")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

    horizons = sorted(float(h) for h in args.horizons.split(",") if h.strip())
    wanted = {t.strip().upper() for t in args.tokens.split(",") if t.strip()}
    config = Config()
    config.filters.allowed_chains = tuple(PUBLIC_ENDPOINTS)
    cache = DiskCache(config.runtime.cache_dir, config.runtime.cache_ttl_seconds)

    async with HttpClient(
        rate_per_second=config.runtime.kucoin_rate_limit_per_second, cache=cache
    ) as kucoin_http, HttpClient(
        rate_per_second=config.runtime.dexscreener_rate_limit_per_second
    ) as dex_http, EvmRpcClient(timeout_seconds=config.rpc.timeout_seconds) as rpc:
        discovery = await DiscoveryPipeline(
            KuCoinClient(kucoin_http),
            DexScreenerClient(
                dex_http,
                config.fees.dex_fee_overrides,
                config.filters.concentration_factor,
            ),
            config,
        ).run()

        best: dict[str, object] = {}
        for route in discovery.routes:
            if route.token_symbol not in wanted:
                continue
            current = best.get(route.token_symbol)
            if current is None or route.pool.liquidity_usd > current.pool.liquidity_usd:
                best[route.token_symbol] = route
        routes = [
            r
            for r in best.values()
            if rpc.supports(r.pool.chain_id)
            and r.pool.base_address
            and r.pool.quote_address
        ]
        if not routes:
            print("None of the requested tokens are readable today.", file=sys.stderr)
            return 1

        requests = [
            (r.pool.chain_id, r.pool.pair_address, r.pool.base_address, r.pool.quote_address)
            for r in routes
        ]
        print(
            f"\nReading {len(routes)} pool(s) every {args.interval:.0f}s for "
            f"{args.duration / 60:.0f} min. Nothing is signed and nothing is sent.\n"
        )

        series: dict[str, list[tuple[float, float]]] = defaultdict(list)
        chains: dict[str, str] = {r.token_symbol: r.pool.chain_id for r in routes}
        reads = 0
        deadline = time.time() + args.duration
        try:
            while time.time() < deadline:
                started = time.monotonic()
                try:
                    readings = await rpc.read_prices(requests)
                except Exception as exc:  # noqa: BLE001 - one read, not the run
                    logger.debug("read failed: %s", exc)
                    readings = {}
                now = time.time()
                for route in routes:
                    pool = route.pool
                    reading = readings.get(
                        f"{pool.chain_id}:{pool.pair_address.lower()}"
                    )
                    if reading is not None and reading.price_native > 0:
                        series[route.token_symbol].append((now, reading.price_native))
                reads += 1
                remaining = max(0.0, deadline - time.time())
                print(
                    f"  {reads:,} reads   {remaining / 60:5.1f} min left",
                    end="\r",
                    flush=True,
                )
                elapsed = time.monotonic() - started
                await asyncio.sleep(max(0.0, args.interval - elapsed))
        except KeyboardInterrupt:
            print("\nstopped early; reporting what was measured\n")

    # Write the series before printing. A summary that cannot be re-analysed
    # is a number you have to trust rather than check, and the first version
    # of this script accepted --output and silently discarded it -- which is
    # how the measurement behind the drift model nearly had to be repeated.
    written = 0
    with open(args.output, "w", encoding="utf-8") as handle:
        for token, points in series.items():
            for timestamp, price in points:
                handle.write(
                    json.dumps(
                        {
                            "t": round(timestamp, 3),
                            "token": token,
                            "chain": chains.get(token, ""),
                            "price": price,
                        }
                    )
                    + "\n"
                )
                written += 1
    print(f"\n  wrote {written:,} observations to {args.output}")

    print("\n" + "=" * 96)
    print("EXECUTION DRIFT -- absolute pool price change over a latency window, bps")
    print("=" * 96)
    if not series:
        print("\nNo pool could be read.")
        return 1

    header = "{:9}{:9}{:>7}".format("TOKEN", "CHAIN", "n") + "".join(
        "{:>17}".format("%gs med/p90/p99" % h) for h in horizons
    )
    print("\n" + header)
    for token in sorted(series):
        points = series[token]
        row = "{:9}{:9}{:7d}".format(token, chains.get(token, "?"), len(points))
        for horizon in horizons:
            drifts = _drift_at(points, horizon)
            if not drifts:
                row += "{:>17}".format("-")
                continue
            row += "{:>17}".format(
                "%.0f/%.0f/%.0f"
                % (
                    statistics.median(drifts),
                    _percentile(drifts, 0.90),
                    _percentile(drifts, 0.99),
                )
            )
        print(row)

    print(
        "\n  Compare the p90 against the route's headroom (edge minus break-even)."
        "\n  Where drift exceeds headroom, a cycle that priced out positive at"
        "\n  decision time can land as a loss, and the engine currently cannot"
        "\n  represent that outcome at all."
    )
    print("=" * 96)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
