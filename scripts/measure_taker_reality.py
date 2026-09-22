"""Record, once a second, what a taker would actually have faced.

Places nothing.  Signs nothing.  Needs no API key.

Three of the audit's fixes rest on claims about the market that the
simulator cannot check from inside a six-second polling loop:

* that a gap seen open is more likely to close than to widen while the
  transaction lands (the conditional drift model);
* that the resting order a fill consumed is often still there on the next
  cycle, so removing it from the next snapshot is right (book memory);
* that the venue's level-2 sequence number is a usable "nothing happened"
  signal.

This records the raw material to check all three: for each route, every
second, the chain price of the pool, the full level-2 book with its
sequence number, the engine's own taker condition evaluated exactly as the
bot evaluates it (corrected fees, break-even plus margin, marketability
against the depth), and -- when the condition is met -- the levels a fill
at the engine's size would consume.  ``analyse_taker_reality.py`` turns
the series into per-route answers.

    python -m scripts.measure_taker_reality --tokens AKE,COQ,UB,HANA --duration 10800
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arbsim.config import Config
from arbsim.core.amm import Side, slippage_exact
from arbsim.core.models import Strategy
from arbsim.discovery.depth import DepthAuditor
from arbsim.discovery.discover import DiscoveryPipeline
from arbsim.exchanges.dexscreener import DexScreenerClient
from arbsim.exchanges.evm_rpc import PUBLIC_ENDPOINTS, EvmRpcClient
from arbsim.exchanges.http import DiskCache, HttpClient
from arbsim.exchanges.kucoin import KuCoinClient, fees_from_ticker
from arbsim.sim.drift import latency_for
from arbsim.sim.quoting import (
    breakeven_spread_bps,
    build_quote,
    quote_is_marketable,
    reference_price_usd,
)

logger = logging.getLogger("taker_reality")

DEFAULT_TOKENS = ("POP", "MUBARAK", "AIOZ", "WOD", "TOKEN", "AKE")
"""The routes that carried the 24-hour run of 2026-09-22, plus AKE, whose
reversal spikes calibrate the reading. COQ is left out: KuCoin suspended
its transfers on 2026-09-22. Change with --tokens."""
LEVELS_KEPT = 10
"""Top levels stored per side, enough to follow the levels a fill touches."""


def _levels(levels, count: int = LEVELS_KEPT) -> list[list[float]]:
    return [[level.price, level.size] for level in levels[:count]]


async def sample_loop(
    routes: list,
    kucoin: KuCoinClient,
    rpc: EvmRpcClient,
    config: Config,
    nominal: float,
    duration: float,
    interval: float,
    out_path: Path,
) -> dict:
    deadline = time.time() + duration
    written = failures = 0
    symbols = sorted({route.cex_symbol for route in routes})
    requests = [
        (r.pool.chain_id, r.pool.pair_address, r.pool.base_address, r.pool.quote_address)
        for r in routes
    ]
    # The pool's declared fee, once: the model must be priced at the real
    # tier or the break-even is the old mistake.
    fee_by_pool: dict[str, float | None] = {}
    for route in routes:
        identity = await rpc.identity(route.pool.chain_id, route.pool.pair_address)
        fee_by_pool[route.route_id] = identity.fee_bps if identity is not None else None

    handle = out_path.open("a", encoding="utf-8")
    try:
        while time.time() < deadline:
            started = time.monotonic()
            try:
                tickers, books, reads = await asyncio.gather(
                    kucoin.fetch_tickers(),
                    kucoin.fetch_orderbooks(symbols, config.runtime.orderbook_depth),
                    rpc.read_prices(requests),
                )
            except Exception as exc:  # noqa: BLE001 - one sample, not a run
                failures += 1
                logger.debug("sample failed: %s", exc)
                await asyncio.sleep(interval)
                continue

            now = time.time()
            for route in routes:
                key = f"{route.pool.chain_id}:{route.pool.pair_address.lower()}"
                reading = reads.get(key)
                book = books.get(route.cex_symbol)
                if reading is None or book is None or not book.is_valid:
                    failures += 1
                    continue

                # The venue's fee for this market, as the engine reads it.
                token_fees = fees_from_ticker(tickers.get(route.cex_symbol) or {})
                bridge_fees = (
                    fees_from_ticker(tickers.get(route.bridge_symbol) or {})
                    if route.bridge_symbol
                    else None
                )
                route.adopt_cex_fees(token_fees, bridge_fees)

                bridge_price = 1.0
                if route.strategy is Strategy.TRIANGULAR:
                    row = tickers.get(route.bridge_symbol) or {}
                    try:
                        bid = float(row.get("buy") or 0.0)
                        ask = float(row.get("sell") or 0.0)
                    except (TypeError, ValueError):
                        bid = ask = 0.0
                    bridge_price = 0.5 * (bid + ask) if bid > 0 and ask > 0 else 0.0
                    if bridge_price <= 0:
                        failures += 1
                        continue

                try:
                    snapshot = route.pool.repriced(
                        price_native=reading.price_native,
                        reserve_base=reading.reserve_base,
                        reserve_quote=reading.reserve_quote,
                        observed_at=reading.observed_at,
                        fee_bps=fee_by_pool.get(route.route_id),
                    )
                except ValueError:
                    failures += 1
                    continue
                pool = snapshot.to_pool()
                # The route must carry the repriced pool too: break-even reads
                # route.pool.fee, and the first recording priced BR's 1% pool
                # at the venue table's 0.25% and AKE's 0.01% pool at the same
                # 0.25%. The engine adopts the confirmed snapshot as route
                # state for exactly this reason.
                priced_route = replace(route, pool=snapshot)
                reference = reference_price_usd(priced_route, pool, bridge_price)
                if reference <= 0:
                    failures += 1
                    continue

                # The engine's own taker condition, exactly.
                quantity = nominal / reference
                dex_slip = slippage_exact(pool, quantity, Side.SELL_BASE)
                cex_slip = 0.0
                if route.strategy is Strategy.TRIANGULAR:
                    probe = book.sell_base(quantity)
                    if not probe.is_empty:
                        cex_slip = abs(probe.slippage)
                breakeven = breakeven_spread_bps(
                    priced_route, config, nominal, dex_slip, cex_slip, style="taker"
                )
                spread = max(
                    config.strategy.min_spread_bps,
                    min(config.strategy.max_spread_bps, breakeven + config.strategy.target_margin_bps),
                )
                candidate = build_quote(
                    priced_route, pool, bridge_price, nominal, nominal, spread, now
                )
                bid_marketable, ask_marketable = quote_is_marketable(candidate, book)
                side = ""
                crossing = 0.0
                consumed: list = []
                fill_notional = 0.0
                if bid_marketable:
                    side = "bid"
                    crossing = book.quote_notional_available_at_or_better(candidate.bid_price, "bid")
                    fill_notional = min(nominal, crossing)
                    fill = book.buy_with_quote(fill_notional)
                    consumed = [list(level) for level in fill.consumed]
                elif ask_marketable:
                    side = "ask"
                    crossing = book.quote_notional_available_at_or_better(candidate.ask_price, "ask")
                    fill_notional = min(nominal, crossing)
                    fill = book.sell_base(fill_notional / reference)
                    consumed = [list(level) for level in fill.consumed]

                top_bid, top_ask = book.best_bid, book.best_ask
                edge = max(
                    (top_bid / reference - 1.0) * 10_000.0,
                    (1.0 - top_ask / reference) * 10_000.0,
                )
                handle.write(
                    json.dumps(
                        {
                            "t": round(now, 3),
                            "route": route.route_id,
                            "token": route.token_symbol,
                            "chain": route.pool.chain_id,
                            "strategy": route.strategy.value,
                            "spot": reading.price_native,
                            "reference": reference,
                            "bridge": bridge_price,
                            "bid": top_bid,
                            "ask": top_ask,
                            "sequence": book.sequence,
                            "edge_bps": round(edge, 4),
                            "breakeven_bps": round(breakeven, 4),
                            "spread_bps": round(spread, 4),
                            "cex_taker_fee_bps": round(route.cex_taker_fee * 10_000, 2),
                            "bridge_taker_fee_bps": round(route.bridge_taker_fee * 10_000, 2),
                            "dex_fee_bps": round(snapshot.fee * 10_000, 2),
                            "dex_slip_bps": round(dex_slip * 10_000, 3),
                            "cex_slip_bps": round(cex_slip * 10_000, 3),
                            "gas_usd": route.gas_usd,
                            "latency_s": config.execution.latency_seconds.get(
                                route.pool.chain_id, latency_for(route.pool.chain_id)
                            ),
                            "max_notional_usd": route.max_notional_usd,
                            "kcs_discount": config.fees.kcs_discount if config.fees.holds_kcs else 0.0,
                            "side": side,
                            "crossing_usd": round(crossing, 4),
                            "fill_usd": round(fill_notional, 4),
                            "consumed": consumed,
                            "bids": _levels(book.bids),
                            "asks": _levels(book.asks),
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
        prog="measure_taker_reality",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--duration", type=float, default=10_800.0)
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--tokens", type=str, default=",".join(DEFAULT_TOKENS))
    parser.add_argument("--output", type=str, default="out/taker_reality.jsonl")
    parser.add_argument(
        "--notional", type=float, default=0.0,
        help="the engine's trade size; 0 uses the configured max trade",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

    wanted = {t.strip().upper() for t in args.tokens.split(",") if t.strip()}
    config = Config.load("config.yaml") if Path("config.yaml").exists() else Config()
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
                dex_http, config.fees.dex_fee_overrides, config.filters.concentration_factor
            ),
            config,
        ).run()

        best: dict = {}
        for route in discovery.routes:
            if route.token_symbol not in wanted or not rpc.supports(route.pool.chain_id):
                continue
            current = best.get(route.token_symbol)
            if current is None or route.pool.liquidity_usd > current.pool.liquidity_usd:
                best[route.token_symbol] = route
        routes = list(best.values())
        missing = wanted - set(best)
        if missing:
            logger.warning("not routable today: %s", ", ".join(sorted(missing)))
        if not routes:
            print("None of the requested tokens are routable today.", file=sys.stderr)
            return 1

        # The same depth ceiling the engine sizes against, so the replay
        # does not send $300 into a pool that honours $50 (BR).
        routes = await DepthAuditor(rpc).apply(routes)
        if not routes:
            print("Every requested route failed the depth audit.", file=sys.stderr)
            return 1

        nominal = args.notional or config.capital.resolved_max_trade_usd()
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        print(
            f"\nRecording {len(routes)} route(s) every {args.interval:.1f}s for "
            f"{args.duration / 60:.0f} min at ${nominal:,.0f}. Nothing is signed or sent."
        )
        for route in routes:
            ceiling = (
                "unaudited" if route.max_notional_usd is None
                else f"depth ceiling ${route.max_notional_usd:,.0f}"
            )
            print(
                f"  {route.token_symbol:9} {route.pool.chain_id:9} {route.pool.dex_id:12} "
                f"{route.strategy.value:11} class fee {route.cex_taker_fee * 10_000:.0f} bps "
                f"before the KCS discount, {ceiling}"
            )
        print(f"\nAppending to {out_path}. Ctrl-C stops early; the series stays usable.\n")

        try:
            stats = await sample_loop(
                routes, kucoin, rpc, config, nominal, args.duration, args.interval, out_path
            )
        except (KeyboardInterrupt, asyncio.CancelledError):
            print("\nInterrupted; the series so far is on disk.", file=sys.stderr)
            return 0

    print(
        f"\n{stats['samples']:,} samples written, {stats['failures']:,} skipped."
        f"\nNow run:  python -m scripts.analyse_taker_reality {out_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
