"""Command line entry point."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import statistics
import sys
import time
from pathlib import Path

from .config import Config
from .discovery.discover import DiscoveryPipeline, DiscoveryResult
from .discovery.depth import DepthAuditor
from .discovery.fees import PoolFeeReader
from .discovery.tax import TransferTaxScreen
from .exchanges.dexscreener import DexScreenerClient
from .exchanges.evm_rpc import EvmRpcClient
from .exchanges.http import DiskCache, HttpClient
from .exchanges.kucoin import KuCoinClient
from .report.aggregate import summarise
from .report.render import render_summary, usd, write_outputs
from .sim.checkpoint import Checkpointer, RunDirectoryInUse
from .sim.engine import SimulationEngine, SimulationResult, TickReport

logger = logging.getLogger("arbsim")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="arbsim",
        description=(
            "Simulate CEX-DEX arbitrage across every KuCoin listing and rank "
            "tokens by how suitable they are to arbitrage. Simulation only: "
            "no orders are placed and no API credentials are used."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="run",
        choices=["run", "discover", "selftest"],
        help="run = discover then simulate; discover = route discovery only",
    )
    parser.add_argument("--config", type=str, default=None, help="YAML config file")
    parser.add_argument(
        "--capital", type=float, default=None, help="capital per route, USD"
    )
    parser.add_argument(
        "--max-trade", type=float, default=None, help="max notional per trade, USD"
    )
    parser.add_argument(
        "--duration", type=float, default=None, help="simulation length, seconds"
    )
    parser.add_argument(
        "--interval", type=float, default=None, help="seconds between cycles"
    )
    parser.add_argument(
        "--max-routes", type=int, default=None, help="cap on simulated routes"
    )
    parser.add_argument(
        "--min-liquidity", type=float, default=None, help="minimum pool TVL, USD"
    )
    parser.add_argument(
        "--min-cex-volume",
        type=float,
        default=None,
        help="minimum CEX 24h volume, USD",
    )
    parser.add_argument(
        "--min-pool-volume", type=float, default=None,
        help="minimum pool 24h volume, USD",
    )
    parser.add_argument(
        "--max-turnover", type=float, default=None,
        help=(
            "maximum pool volume/TVL; lower values select *less* contested "
            "pools, which is where the paper locates the edge"
        ),
    )
    parser.add_argument(
        "--min-pool-age", type=float, default=None, help="minimum pool age, days"
    )
    parser.add_argument(
        "--max-evaluations", type=int, default=None,
        help="routes given full tier-2 pricing each cycle",
    )
    parser.add_argument(
        "--checkpoint-interval", type=float, default=None,
        help="seconds between interim full reports; 0 disables them",
    )
    parser.add_argument(
        "--chains", type=str, default=None, help="comma-separated chain allowlist"
    )
    parser.add_argument(
        "--evm-only",
        action="store_true",
        help=(
            "restrict to chains the RPC reader supports, so every route can "
            "be confirmed rather than counted and skipped"
        ),
    )
    parser.add_argument(
        "--spread", type=float, default=None, help="fixed spread rho in bps"
    )
    parser.add_argument(
        "--strategy",
        choices=["both", "two-point", "triangular"],
        default="both",
        help="which arbitrage topologies to simulate",
    )
    parser.add_argument(
        "--taker-only",
        action="store_true",
        help="never rest a quote; only cross an already-open gap (the default)",
    )
    parser.add_argument(
        "--enable-maker",
        action="store_true",
        help=(
            "also rest quotes. Off by default: across five datasets the "
            "maker book has never made money, and quotes resting at 213-221 "
            "bps were run through by moves of 261-323 bps"
        ),
    )
    parser.add_argument(
        "--allow-taxed-tokens",
        action="store_true",
        help=(
            "keep tokens that charge a fee on transfer; they show a permanent "
            "gap the size of their tax that cannot actually be captured"
        ),
    )
    parser.add_argument(
        "--no-concentrated",
        action="store_true",
        help="exclude V3/V4 pools, whose depth can only be approximated",
    )
    parser.add_argument(
        "--no-rotation",
        action="store_true",
        help=(
            "never move inventory between the exchange and the chain; a "
            "bucket that empties stays empty (for comparison only)"
        ),
    )
    parser.add_argument(
        "--no-chain-confirm",
        action="store_true",
        help=(
            "skip re-reading pools on chain before booking; prices then come "
            "from the feed alone, which runs ~30s behind"
        ),
    )
    parser.add_argument(
        "--allow-unconfirmed",
        action="store_true",
        help=(
            "trade routes whose price could not be confirmed on chain "
            "(non-EVM venues); each trade is labelled with its price source"
        ),
    )
    parser.add_argument("--output", type=str, default=None, help="output directory")
    parser.add_argument(
        "--no-cache", action="store_true", help="bypass the reference-data cache"
    )
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--verbose", "-v", action="store_true")
    return parser


def apply_arguments(config: Config, args: argparse.Namespace) -> Config:
    """Overlay CLI arguments onto a config."""
    if args.capital is not None:
        config.capital.total_usd = args.capital
    if args.max_trade is not None:
        config.capital.max_trade_usd = args.max_trade
    if args.duration is not None:
        config.runtime.duration_seconds = args.duration
    if args.interval is not None:
        config.runtime.poll_interval_seconds = args.interval
    if args.max_routes is not None:
        config.filters.max_routes = args.max_routes
    if args.min_liquidity is not None:
        config.filters.min_pool_liquidity_usd = args.min_liquidity
    if args.min_cex_volume is not None:
        config.filters.min_cex_volume_24h_usd = args.min_cex_volume
    if args.min_pool_volume is not None:
        config.filters.min_pool_volume_24h_usd = args.min_pool_volume
    if args.max_turnover is not None:
        config.filters.max_pool_turnover = args.max_turnover
    if args.min_pool_age is not None:
        config.filters.min_pool_age_days = args.min_pool_age
    if args.max_evaluations is not None:
        config.runtime.max_evaluations_per_tick = args.max_evaluations
    if args.checkpoint_interval is not None:
        config.runtime.checkpoint_interval_seconds = args.checkpoint_interval
    if args.chains:
        config.filters.allowed_chains = tuple(
            chain.strip().lower() for chain in args.chains.split(",") if chain.strip()
        )
    elif args.evm_only:
        from .exchanges.evm_rpc import PUBLIC_ENDPOINTS

        config.filters.allowed_chains = tuple(PUBLIC_ENDPOINTS)
    if args.spread is not None:
        config.strategy.spread_bps = args.spread
        config.strategy.auto_spread = False
    if args.strategy == "two-point":
        config.strategy.enable_triangular = False
    elif args.strategy == "triangular":
        config.strategy.enable_two_point = False
    if args.taker_only:
        config.strategy.taker_only = True
    if args.enable_maker:
        config.strategy.taker_only = False
    if args.allow_taxed_tokens:
        config.filters.reject_transfer_tax_tokens = False
    if args.no_concentrated:
        config.filters.include_concentrated = False
    if args.no_rotation:
        config.rotation.enabled = False
    if args.no_chain_confirm:
        config.rpc.enabled = False
    if args.allow_unconfirmed:
        config.rpc.require_confirmation = False
    if args.output:
        config.runtime.output_dir = args.output
    if args.no_cache:
        config.runtime.cache_ttl_seconds = 0.0
    return config


def setup_logging(args: argparse.Namespace) -> None:
    level = logging.WARNING if args.quiet else logging.INFO
    if args.verbose:
        level = logging.DEBUG
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stderr,
    )
    logging.getLogger("aiohttp").setLevel(logging.WARNING)


async def run_discovery(config: Config) -> DiscoveryResult:
    """Fetch reference data and resolve routes."""
    cache = DiskCache(config.runtime.cache_dir, config.runtime.cache_ttl_seconds)
    async with HttpClient(
        rate_per_second=config.runtime.kucoin_rate_limit_per_second,
        timeout_seconds=config.runtime.request_timeout_seconds,
        max_retries=config.runtime.max_retries,
        max_concurrent=config.runtime.max_concurrent_requests,
        cache=cache,
    ) as kucoin_http, HttpClient(
        rate_per_second=config.runtime.dexscreener_rate_limit_per_second,
        timeout_seconds=config.runtime.request_timeout_seconds,
        max_retries=config.runtime.max_retries,
        max_concurrent=config.runtime.max_concurrent_requests,
    ) as dex_http:
        pipeline = DiscoveryPipeline(
            KuCoinClient(kucoin_http),
            DexScreenerClient(
                dex_http,
                config.fees.dex_fee_overrides,
                config.filters.concentration_factor,
            ),
            config,
        )
        return await pipeline.run()


async def run_all(config: Config) -> int:
    """Discover routes, simulate them, and write the report."""
    discovery = await run_discovery(config)
    if not discovery.routes:
        print(
            "\nNo routes survived discovery. Loosen the filters: lower "
            "--min-liquidity or --min-cex-volume.",
            file=sys.stderr,
        )
        return 1

    _print_discovery(discovery)

    cache = DiskCache(config.runtime.cache_dir, config.runtime.cache_ttl_seconds)
    async with HttpClient(
        rate_per_second=config.runtime.kucoin_rate_limit_per_second,
        timeout_seconds=config.runtime.request_timeout_seconds,
        max_retries=config.runtime.max_retries,
        max_concurrent=config.runtime.max_concurrent_requests,
        cache=cache,
    ) as kucoin_http, HttpClient(
        rate_per_second=config.runtime.dexscreener_rate_limit_per_second,
        timeout_seconds=config.runtime.request_timeout_seconds,
        max_retries=config.runtime.max_retries,
        max_concurrent=config.runtime.max_concurrent_requests,
    ) as dex_http, EvmRpcClient(
        endpoints={
            chain: tuple(urls) for chain, urls in config.rpc.endpoints.items()
        },
        timeout_seconds=config.rpc.timeout_seconds,
    ) as rpc:
        # Fees first: a route dropped for its tax need not be priced, but a
        # route kept must be priced correctly from its first cycle. The table
        # was wrong for 49 of 128 pools by up to 75 bps.
        fee_reader = PoolFeeReader(rpc)
        discovery.routes = await fee_reader.apply(discovery.routes)
        audit = fee_reader.audit
        if audit.corrected:
            print(
                f"\nCorrected {len(audit.corrected)} pool fee(s) from the chain "
                f"(worst {audit.worst_bps:.0f} bps):"
            )
            for token, old_bps, new_bps in sorted(
                audit.corrected, key=lambda row: -abs(row[2] - row[1])
            )[:12]:
                print(
                    f"  {token:<12} {old_bps:6.1f} -> {new_bps:6.1f} bps "
                    f"({new_bps - old_bps:+.1f})"
                )
            if len(audit.corrected) > 12:
                print(f"  ... and {len(audit.corrected) - 12} more")
        if audit.unreadable:
            print(
                f"\n{len(audit.unreadable)} pool(s) kept an assumed fee; their"
                " cost is unverified."
            )

        if config.filters.reject_transfer_tax_tokens:
            screen = TransferTaxScreen(rpc)
            screened, taxed = await screen.screen(discovery.routes)
            if taxed:
                dropped = len(discovery.routes) - len(screened)
                print(f"\nTransfer-tax screen dropped {dropped} route(s):")
                for token, taxes in sorted(taxed.items()):
                    if taxes == {"unverifiable": 0}:
                        # Reported apart from a confirmed tax: this is "could
                        # not check", and collapsing the two into one silent
                        # pass is what let a 5% token trade twenty times.
                        print(f"  {token:<12} could not be checked -- refused")
                        continue
                    detail = ", ".join(f"{k}={v}" for k, v in sorted(taxes.items()))
                    print(f"  {token:<12} charges a fee on transfer: {detail}")
                if screen.unverifiable:
                    print(
                        f"  ({screen.unverifiable} refused as unverifiable rather "
                        "than assumed clean; a screen that cannot see must not pass)"
                    )
                discovery.routes = screened
            if not discovery.routes:
                print(
                    "\nEvery route was dropped by the transfer-tax screen."
                    + (
                        # Naming the actual cause matters: an RPC outage and
                        # a universe of taxed tokens produce the same empty
                        # route list, and only one of them is worth waiting
                        # out. One run aborted here after every route came
                        # back unverifiable within a single second.
                        "\nAll of them were refused as *unverifiable*, not as taxed."
                        "\nThat is an RPC availability problem, not a property of "
                        "the tokens:\nthe probe could not reach the chain even "
                        "after retrying. Wait and re-run,\nor add your own "
                        "endpoints under rpc.endpoints in config.yaml."
                        if screen.unverifiable >= len(taxed)
                        else ""
                    ),
                    file=sys.stderr,
                )
                return 1

        # Depth last, after the tax screen has dropped what it drops, so
        # router quotes are not spent on routes that will not be simulated.
        # A pool's reported liquidity is a total, not a depth, and three of
        # fifty-seven audited pools paid far less than the model predicted
        # as size grew. Measuring the ceiling once here, from the chain and
        # in both directions, is what keeps the engine from sizing into it.
        depth_auditor = DepthAuditor(rpc)
        discovery.routes = await depth_auditor.apply(discovery.routes)
        depth = depth_auditor.audit
        print(f"\n{depth.summary()}")
        for token, shortfall in sorted(depth.dropped, key=lambda row: row[1]):
            print(f"  dropped {token:<12} {shortfall:>8.0f} bps short at the floor")
        for token, ceiling, shortfall in sorted(
            depth.capped, key=lambda row: row[1]
        ):
            print(
                f"  capped  {token:<12} ${ceiling:>7,.0f} "
                f"({shortfall:.0f} bps short above it)"
            )
        if depth.refused:
            print(
                f"  {len(depth.refused)} pool(s) were asked and would not price"
                " even the smallest trade; they will not be sized against."
            )
        if depth.unsupported:
            print(
                f"  {len(depth.unsupported)} pool(s) sit on venues we have no"
                " quoter for, so their depth is unverified and their sizing is"
                " unchanged."
            )
        if not discovery.routes:
            print("\nEvery route was dropped by the depth audit.", file=sys.stderr)
            return 1

        engine = SimulationEngine(
            routes=discovery.routes,
            kucoin=KuCoinClient(kucoin_http),
            dexscreener=DexScreenerClient(
                dex_http,
                config.fees.dex_fee_overrides,
                config.filters.concentration_factor,
            ),
            config=config,
            rpc=rpc,
        )
        started = time.time()
        duration = config.runtime.duration_seconds
        checkpointer = Checkpointer(
            config.runtime.output_dir,
            config.runtime.checkpoint_interval_seconds,
        )
        print(
            f"\nSimulating {len(discovery.routes)} routes for "
            f"{duration / 60:.1f} min "
            f"(cycle every {config.runtime.poll_interval_seconds:.0f}s). "
            "Ctrl-C stops early and still reports.\n"
            f"Appending to {checkpointer.trades_path.name} and "
            f"{checkpointer.ticks_path.name} as the run proceeds; the full "
            "report is rewritten every "
            f"{config.runtime.checkpoint_interval_seconds / 60:.0f} min.\n",
            flush=True,
        )

        def on_tick(report: TickReport, running: SimulationResult) -> None:
            remaining = max(0.0, duration - (time.time() - started))
            print(
                f"  cycle {report.index + 1:>4}  "
                f"{report.duration_seconds:>5.1f}s  "
                f"screened {report.routes_screened:>4}  "
                f"priced {report.routes_evaluated:>3}  "
                f"confirmed {report.chain_confirmed:>3}  "
                f"trades {report.trades:>3} "
                f"{usd(report.trade_profit_usd):>9}  "
                f"transfers {usd(-report.transfer_cost_usd):>8}  "
                f"net so far {usd(report.running_net_usd):>10}  "
                f"{remaining / 60:>5.1f} min left",
                flush=True,
            )
            if not checkpointer.due_for_snapshot():
                return
            # Rewrite the full report so a run killed at hour 23 still has a
            # readable answer.  A snapshot failure is never allowed to take
            # the run down with it -- the run is the expensive part.
            try:
                running.ended_at = time.time()
                interim = summarise(running, config, discovery.funnel())
                interim.confirmation = _confirmation_stats(config, engine, rpc)
                write_outputs(interim, running, config.runtime.output_dir)
                checkpointer.mark_snapshot()
                print(
                    f"  snapshot written after cycle {report.index + 1} "
                    f"({len(running.ticks)} cycles, "
                    f"{checkpointer.trades_written} trades on disk)",
                    flush=True,
                )
            except Exception as exc:  # noqa: BLE001 - see comment above
                logger.warning("interim snapshot failed: %s", exc)

        try:
            with checkpointer:
                result = await engine.run(
                    on_tick=on_tick, checkpointer=checkpointer
                )
        except RunDirectoryInUse as exc:
            print(f"\n{exc}", file=sys.stderr)
            print(
                "Point --output somewhere else, or stop the other run first.",
                file=sys.stderr,
            )
            return 2
        except (KeyboardInterrupt, asyncio.CancelledError):
            print("\nInterrupted; reporting on what was observed.", flush=True)
            result = SimulationResult(
                bots=engine.bots, started_at=started, ended_at=time.time()
            )

    summary = summarise(result, config, discovery.funnel())
    summary.confirmation = _confirmation_stats(config, engine, rpc)
    if engine.failed_ticks:
        print(
            f"\n{engine.failed_ticks} cycle(s) failed and were skipped; "
            "the run continued.",
            file=sys.stderr,
        )
    print("\n" + render_summary(summary))
    written = write_outputs(summary, result, config.runtime.output_dir)
    print("\nWritten:")
    for name, path in written.items():
        print(f"  {name:<8} {path}")
    return 0


def _confirmation_stats(config: Config, engine, rpc) -> dict:
    """Chain-confirmation health, for the report header."""
    return {
        "enabled": config.rpc.enabled,
        "require_confirmation": config.rpc.require_confirmation,
        "confirmed": engine.confirmed_count,
        "skipped_unconfirmed": engine.unconfirmed_skips,
        "significant_divergences": engine.significant_divergences,
        "routes_on_unsupported_chains": len(engine.unsupported_chain_routes),
        "routes_with_unreadable_pools": len(engine.unreadable_pool_routes),
        "median_divergence_bps": _median_bps(engine.confirmation_divergences),
        "p90_divergence_bps": _percentile_bps(engine.confirmation_divergences, 0.9),
        "rpc_requests": rpc.request_count,
        "rpc_failures": rpc.failure_count,
        "failed_cycles": engine.failed_ticks,
        "followup_confirmations": engine.followup_confirmations,
        "transfer_status_changes": engine.transfer_status_changes,
        "gas_read_failures": engine.gas_read_failures,
        "gas_readings": {
            chain: {
                "gas_usd": round(reading["gas_usd"], 6),
                "source": reading["source"],
                "gas_price_gwei": (
                    None if reading.get("gas_price_gwei") is None
                    else round(reading["gas_price_gwei"], 6)
                ),
                "native_usd": reading.get("native_usd"),
                "age_seconds": (
                    round(getattr(engine, "_gas_checked_at", reading["at"]) - reading["at"], 1)
                    if reading.get("source") == "chain-stale" and "at" in reading
                    else None
                ),
            }
            for chain, reading in sorted(engine.gas_readings.items())
        },
    }


def _median_bps(values: list[float]) -> float:
    """Median of a fraction series, expressed in basis points."""
    if not values:
        return 0.0
    return round(statistics.median(values) * 10_000, 3)


def _percentile_bps(values: list[float], fraction: float) -> float:
    """Percentile of a fraction series, expressed in basis points."""
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(fraction * (len(ordered) - 1)))
    return round(ordered[index] * 10_000, 3)


def _print_discovery(discovery: DiscoveryResult) -> None:
    funnel = discovery.funnel()
    print("\nDISCOVERY")
    for key, value in funnel.items():
        label = key.replace("_", " ")
        print(f"  {label:<24} {value:>12,}" if isinstance(value, (int, float)) else f"  {label:<24} {value}")
    if discovery.pool_stats:
        print("  pool filter outcomes:")
        for reason, count in list(discovery.pool_stats.items())[:10]:
            print(f"    {reason:<26} {count:>8,}")


async def run_discover_only(config: Config) -> int:
    discovery = await run_discovery(config)
    _print_discovery(discovery)
    directory = Path(config.runtime.output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "routes.json"
    path.write_text(
        json.dumps(
            {
                "funnel": discovery.funnel(),
                "pool_filter": discovery.pool_stats,
                "routes": [route.as_dict() for route in discovery.routes],
            },
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )
    print(f"\n{len(discovery.routes)} routes written to {path}")
    return 0 if discovery.routes else 1


async def _with_clean_shutdown(coroutine):
    """Let aiohttp's transports finish closing before the loop goes away.

    ``ClientSession.close()`` returns before the underlying SSL transports
    have actually torn down.  On Windows the ProactorEventLoop then collects
    them after ``asyncio.run`` has closed the loop, and each finaliser
    prints an ignored ``RuntimeError: Event loop is closed`` -- one per
    session, which is why three appear.

    Harmless in itself: an exception raised in ``__del__`` cannot propagate
    or change an exit code, and it fires long after the report is written.
    But a run measured in days ends in whatever is on screen at the end, and
    three stack traces we have trained ourselves to skip past are exactly
    where a real failure would hide.  One sleep, as aiohttp's own docs
    suggest, costs a quarter second and keeps the ending legible.
    """
    try:
        return await coroutine
    finally:
        await asyncio.sleep(0.25)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging(args)

    config = Config.load(args.config)
    apply_arguments(config, args)

    if args.command == "selftest":
        from .selftest import run_selftest

        return run_selftest()

    try:
        if args.command == "discover":
            return asyncio.run(_with_clean_shutdown(run_discover_only(config)))
        return asyncio.run(_with_clean_shutdown(run_all(config)))
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
