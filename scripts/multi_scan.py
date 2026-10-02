"""The scanner: every KuCoin + BSC route watched every second, paper-traded, ranked.

    python -m scripts.multi_scan --hours 12 [--db runs/multi/state.db]
    python -m scripts.multi_scan --hours 0         (until stopped: run it beside the trader)

Read-only and keyless: KuCoin's, MEXC's and Gate's public websocket books,
BSC pools by Multicall3 on public endpoints, the pools' own quoters.  Each
second the live decision is taken on every route; a decision to trade is
booked as a paper trade and priced again at our measured latency (swap mined
2.14 s, hedge done 2.81 s after the decision).  KuCoin routes are what the
trader can carry; MEXC and Gate routes on BSC pools are watched the same way
so the list shows what porting each venue would add.

At the start the audit's three replayed days are imported as the first
evidence (``audit4/results``, on disk).  Every ten minutes the watched
seconds are written and the list is scored, printed and written beside the
state file (``list.txt``; ``scripts/multi_rank.py`` prints it at any time).
KuCoin's transfer status, fees and rules are read again every five minutes
and the whole universe rebuilt every hour.

Ctrl+C stops after the current second; trades in flight are priced first.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aiohttp  # noqa: E402

from arbsim.exchanges.dexscreener import DexScreenerClient  # noqa: E402
from arbsim.exchanges.evm_rpc import EvmRpcClient  # noqa: E402
from arbsim.exchanges.http import HttpClient  # noqa: E402
from arbsim.exchanges.kucoin import fees_from_ticker  # noqa: E402
from arbsim.live.kucoin_trade import SymbolRules  # noqa: E402
from arbsim.multi.books import KuCoinBooks  # noqa: E402
from arbsim.multi.chain import PoolReader  # noqa: E402
from arbsim.multi.paper import Latency, PaperSettings  # noqa: E402
from arbsim.multi.scanner import BRIDGE_SYMBOL, Scanner, make_config  # noqa: E402
from arbsim.multi.score import ListWriter, ScoreParams  # noqa: E402
from arbsim.multi.seed import seed  # noqa: E402
from arbsim.multi.store import Store  # noqa: E402
from arbsim.multi.universe import KUCOIN_TICKERS, UniverseBuilder, UniverseSettings  # noqa: E402
from arbsim.multi.watch import WatchBooks  # noqa: E402
from scripts.scan_venues import (  # noqa: E402
    _gate_reference,
    _mexc_reference,
    parse_gate_tickers,
    parse_mexc_tickers,
)

DEFAULT_DB = "runs/multi/state.db"
ROOT = Path(__file__).resolve().parents[1]
REFRESH_S = 300.0
REBUILD_S = 3600.0
log = logging.getLogger("multi_scan")


async def bridge_reference(http) -> tuple[SymbolRules | None, tuple[float, float]]:
    """BNB-USDT's order rules and fee class, for the triangular routes' bridge leg."""
    rules = None
    fees = (0.001, 0.001)
    try:
        payload = await http.get_json(f"https://api.kucoin.com/api/v2/symbols/{BRIDGE_SYMBOL}")
        rules = SymbolRules.from_api(payload.get("data"))
        tickers = await http.get_json(KUCOIN_TICKERS)
        for row in (tickers.get("data") or {}).get("ticker") or []:
            if row.get("symbol") == BRIDGE_SYMBOL:
                fees = fees_from_ticker(row) or fees
    except Exception as exc:  # noqa: BLE001 - triangular routes wait for it
        log.warning("BNB-USDT reference unread: %s", exc)
    return rules, fees


async def watched_markets(http) -> tuple[dict, dict]:
    """MEXC's and Gate's USDT markets (contracts, fees, transfer flags) and tickers."""
    markets, tickers = {}, {}
    for venue, reference, ticker_url, parse in (
            ("mexc", _mexc_reference, "https://api.mexc.com/api/v3/ticker/24hr", parse_mexc_tickers),
            ("gate", _gate_reference, "https://api.gateio.ws/api/v4/spot/tickers", parse_gate_tickers)):
        try:
            markets[venue] = await reference(http)
            tickers[venue] = parse(await http.get_json(ticker_url))
        except Exception as exc:  # noqa: BLE001 - that venue waits for the next build
            log.warning("%s reference unread: %r", venue, exc)
    return markets, tickers


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="multi_scan", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--hours", type=float, default=12.0, help="stop after this long (0: until stopped)")
    parser.add_argument("--min-tvl", type=float, default=UniverseSettings.min_pool_tvl_usd)
    parser.add_argument("--max-notional", type=float, default=PaperSettings.max_notional)
    parser.add_argument("--min-profit", type=float, default=PaperSettings.min_profit_usd)
    parser.add_argument("--swap-latency", type=float, default=Latency.swap_s)
    parser.add_argument("--hedge-latency", type=float, default=Latency.hedge_s)
    parser.add_argument("--lambda", dest="risk_lambda", type=float, default=ScoreParams.risk_lambda,
                        help="the risk setting: 0.1 cautious (default), 0.025 relaxed")
    parser.add_argument("--no-watch", action="store_true", help="KuCoin only: do not watch MEXC and Gate")
    parser.add_argument("--no-seed", action="store_true", help="do not import the audit's replayed days")
    parser.add_argument("--no-kcs-discount", action="store_true",
                        help="price KuCoin's fee without the KCS discount")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    store = Store(args.db)
    settings = PaperSettings(max_notional=args.max_notional, min_profit_usd=args.min_profit)
    latency = Latency(swap_s=args.swap_latency, hedge_s=args.hedge_latency)
    stored_latency = store.meta("latency")
    if stored_latency and args.swap_latency == Latency.swap_s and args.hedge_latency == Latency.hedge_s:
        # the trader writes what its cycles measured; the scanner prices with it
        latency = Latency(swap_s=float(stored_latency["swap_s"]), hedge_s=float(stored_latency["hedge_s"]))
    print(f"  state     {args.db}")
    print(f"  latency   swap mined {latency.swap_s:.2f} s, hedge done {latency.hedge_s:.2f} s after the decision")
    print(f"  sizes     {', '.join(f'${n:,.0f}' for n in settings.notionals())}; minimum profit "
          f"${settings.min_profit_usd:,.2f}; hedge limit {settings.margin_bps:.0f} bps past the decided price")
    async with HttpClient(rate_per_second=6.0) as http, HttpClient(rate_per_second=4.0) as dex_http, \
            EvmRpcClient() as rpc, aiohttp.ClientSession() as session:
        builder = UniverseBuilder(http, DexScreenerClient(dex_http, {}, 1.0), rpc,
                                  UniverseSettings(min_pool_tvl_usd=args.min_tvl))
        builder.goplus = dict(store.meta("goplus") or {})
        print("  building the KuCoin universe (about a minute)...")
        result = await builder.build(previous=store.routes())
        store.upsert_routes(result.specs)
        store.set_meta("universe", {"funnel": result.funnel, "router_factories": result.router_factories,
                                    "built_at": time.time()})
        print(f"  universe  {result.funnel['routes']} KuCoin routes, {result.funnel['tradable_on_list']} tradable "
              f"and on the list")
        if not args.no_seed:
            summary = seed(store, ROOT)
            print(f"  seeded    from the audit's replayed days: {summary['trades']} trades on "
                  f"{summary['windows']} route-windows ({summary['routes_added']} routes known only from them)")
        reader = PoolReader(rpc)
        await reader.verify_quoters()
        bridge_rules, bridge_fees = await bridge_reference(http)
        writer = ListWriter(store, http, ScoreParams(risk_lambda=args.risk_lambda), out=print)
        kucoin_specs = result.specs
        watched_specs: list[dict] = []

        async with KuCoinBooks(session, []) as books:
            watch = WatchBooks(session)
            scanner = Scanner(store=store, books=books, reader=reader, rpc=rpc, http=http, settings=settings,
                              latency=latency, config=make_config(not args.no_kcs_discount), on_bucket=writer.write,
                              watch=watch)
            scanner.bridge_rules, scanner.bridge_fee_rates = bridge_rules, bridge_fees
            scanner.load(kucoin_specs)
            await books.set_symbols(scanner.symbols())
            print(f"  watching  {len(scanner.states)} routes on {len(scanner.symbols())} KuCoin books; MEXC and Gate "
                  f"join when their universe is built (a few minutes); Ctrl+C to stop\n")

            async def build_watched() -> None:
                nonlocal watched_specs
                markets, tickers = await watched_markets(http)
                if not markets:
                    return
                watched_specs, funnel = await builder.build_watched(markets, tickers, result.perps,
                                                                    previous=store.routes())
                store.upsert_routes(watched_specs)
                scanner.load(kucoin_specs + watched_specs)
                await watch.start(scanner.watch_symbols())
                print(f"  watched   MEXC and Gate: {funnel['markets']} markets, {funnel['contracts']} contracts, "
                      f"{funnel['on_bsc']} on BSC, {funnel['routes']} routes now watched")

            async def fill_taxes() -> None:
                """GoPlus for every token, KuCoin's first, at its rate; the
                answers are kept in the state and applied at each refresh."""
                answers = 0

                def on_answer() -> None:
                    nonlocal answers
                    answers += 1
                    if answers % 10 == 0:
                        store.set_meta("goplus", builder.goplus)

                while True:
                    kucoin = sorted({s["base_address"] for s in kucoin_specs})
                    others = sorted({s["base_address"] for s in watched_specs} - set(kucoin))
                    await builder.fill_goplus(kucoin + others, on_answer)
                    store.set_meta("goplus", builder.goplus)
                    await asyncio.sleep(600.0)

            async def upkeep() -> None:
                nonlocal kucoin_specs
                last_refresh = last_rebuild = time.time()
                if not args.no_watch:
                    try:
                        await build_watched()
                    except Exception as exc:  # noqa: BLE001 - KuCoin goes on without them
                        log.warning("watched venues not built: %r", exc)
                while True:
                    await asyncio.sleep(10.0)
                    now = time.time()
                    try:
                        if now - last_rebuild >= REBUILD_S:
                            last_rebuild = last_refresh = now
                            rebuilt = await builder.build(previous=store.routes())
                            kucoin_specs = rebuilt.specs
                            store.upsert_routes(kucoin_specs)
                            scanner.load(kucoin_specs + watched_specs)
                            await books.set_symbols(scanner.symbols())
                            if not args.no_watch:
                                await build_watched()
                        elif now - last_refresh >= REFRESH_S:
                            last_refresh = now
                            kucoin_specs = await builder.refresh(kucoin_specs)
                            builder.apply_goplus(watched_specs)
                            store.upsert_routes(kucoin_specs + watched_specs)
                            scanner.load(kucoin_specs + watched_specs)
                    except Exception as exc:  # noqa: BLE001 - the last universe serves until the next try
                        log.warning("universe upkeep failed: %r", exc)

            previous = signal.getsignal(signal.SIGINT)

            def handler(signum, frame):
                if scanner.stop_requested:
                    signal.signal(signal.SIGINT, previous)
                    raise KeyboardInterrupt
                scanner.stop_requested = True
                print("\n  Ctrl+C: stopping after this second; paper trades in flight are priced first")

            signal.signal(signal.SIGINT, handler)
            keeper = asyncio.create_task(upkeep())
            taxes = asyncio.create_task(fill_taxes())
            try:
                stats = await scanner.run(until=time.time() + args.hours * 3600.0 if args.hours > 0 else float("inf"))
            finally:
                keeper.cancel()
                taxes.cancel()
                store.set_meta("goplus", builder.goplus)
                signal.signal(signal.SIGINT, previous)
                await watch.stop()
            await writer.write(time.time())
    print(f"\n  stopped after {stats.seconds} s: {stats.booked} paper trades booked, {stats.landed} priced "
          f"({stats.reverted} reverted, {stats.exposed} exposed, {stats.unpriced} unpriced), "
          f"delivered ${stats.delivered_usd:,.2f}")
    store.close()
    return 0


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    raise SystemExit(asyncio.run(main()))
