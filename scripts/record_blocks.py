"""Record what a block-speed taker would face: the pool at every block, the
exchange book from its own feed.

Places nothing.  Signs nothing.  Needs no API key.

The one-second recordings showed that the gaps worth the most -- AKE's and
MUBARAK's, 76 to 183 bps at the moment they open -- are gone within about
two seconds.  A system polling every six seconds is structurally late to
them.  The question that decides whether a faster system is worth building
is how much of that value is still there *one block* after the spike,
and one-second sampling cannot see inside two seconds.  Blocks on BSC
arrive every half second or so.

So this records at block resolution.  For every new block on each route's
chain, the pool is read pinned to that block; the exchange's level-2 book
comes from KuCoin's public websocket, which pushes a 50-level snapshot
every 100 ms; the latest snapshot *after the pool read returns* (about
90 ms after the block was seen) is stored, with the exchange's own
timestamp, so ``book_age_ms`` (block seen minus snapshot received) is
negative when a snapshot arrived during the read.  The engine's taker
condition is evaluated
exactly as the bot evaluates it, at the market's own fees.  Every block is
recorded compactly; a block where the condition is met, and the blocks
that follow it, are recorded in full so the replay can land a swap one,
two or five blocks later against the book that was there.

    python -m scripts.record_blocks --duration 43200
    python -m scripts.analyse_blocks out/blocks.jsonl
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

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arbsim.config import Config
from arbsim.core.amm import Side, slippage_exact
from arbsim.core.models import Strategy
from arbsim.core.orderbook import OrderBook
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

logger = logging.getLogger("record_blocks")

DEFAULT_TOKENS = ("POP", "MUBARAK", "AIOZ", "AKE", "TOKEN", "UB", "HANA")
BLOCK_POLL_SECONDS = 0.15
"""How often each chain's head is asked for; well inside a BSC block."""
FULL_ROWS_AFTER_CONDITION = 6
"""Blocks recorded in full after the condition was met, so the replay can
land one, two or five blocks later against the book that was there."""
LEVELS_KEPT = 10


class KuCoinDepthFeed:
    """KuCoin's public 50-level depth stream, kept as the latest snapshot.

    The feed pushes a full snapshot every 100 ms per symbol, so there is no
    incremental book to maintain and no sequence to reconcile. Each
    snapshot is kept with the time it arrived, and a reader that finds it
    older than a few hundred milliseconds knows the feed has stalled.
    """

    def __init__(self, session: aiohttp.ClientSession, symbols: list[str]) -> None:
        self.session = session
        self.symbols = symbols
        self.latest: dict[str, tuple[float, int, list, list]] = {}
        """symbol -> (received_at, exchange timestamp ms, bids, asks)"""
        self.messages = 0
        self.reconnects = 0

    async def run(self) -> None:
        while True:
            try:
                await self._session_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - reconnect, the recording goes on
                self.reconnects += 1
                logger.warning("depth feed dropped (%s); reconnecting", exc)
                await asyncio.sleep(2.0)

    async def _session_once(self) -> None:
        async with self.session.post("https://api.kucoin.com/api/v1/bullet-public") as response:
            payload = await response.json()
        server = payload["data"]["instanceServers"][0]
        token = payload["data"]["token"]
        ping_every = float(server.get("pingInterval", 18_000)) / 1000.0
        url = f"{server['endpoint']}?token={token}&connectId=arbsim-blocks"
        async with self.session.ws_connect(url, heartbeat=None) as ws:
            await ws.receive_json()  # welcome
            topic = "/spotMarket/level2Depth50:" + ",".join(self.symbols)
            await ws.send_json({"id": "1", "type": "subscribe", "topic": topic, "response": True})
            last_ping = time.monotonic()
            while True:
                if time.monotonic() - last_ping > ping_every:
                    await ws.send_json({"id": str(int(time.time() * 1000)), "type": "ping"})
                    last_ping = time.monotonic()
                message = await ws.receive(timeout=ping_every + 5.0)
                if message.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                    raise ConnectionError("depth socket closed")
                if message.type != aiohttp.WSMsgType.TEXT:
                    continue
                body = json.loads(message.data)
                if body.get("type") != "message":
                    continue
                symbol = body["topic"].split(":", 1)[1]
                data = body["data"]
                self.latest[symbol] = (
                    time.time(),
                    int(data.get("timestamp", 0)),
                    data.get("bids", []),
                    data.get("asks", []),
                )
                self.messages += 1

    def book(self, symbol: str) -> tuple[OrderBook | None, float, int]:
        entry = self.latest.get(symbol)
        if entry is None:
            return None, 0.0, 0
        received_at, stamp, bids, asks = entry
        try:
            book = OrderBook.from_raw(symbol, bids, asks, timestamp_ms=stamp)
        except (TypeError, ValueError):
            return None, received_at, stamp
        return (book if book.is_valid else None), received_at, stamp


def _levels(levels, count: int = LEVELS_KEPT) -> list[list[float]]:
    return [[level.price, level.size] for level in levels[:count]]


async def chain_loop(
    chain: str,
    routes: list,
    rpc: EvmRpcClient,
    feed: KuCoinDepthFeed,
    config: Config,
    nominal: float,
    fee_by_route: dict,
    deadline: float,
    handle,
    stats: dict,
) -> None:
    """Follow one chain's head; on every new block, read and record."""
    requests = [
        (r.pool.chain_id, r.pool.pair_address, r.pool.base_address, r.pool.quote_address)
        for r in routes
    ]
    last_block = 0
    full_until: dict[str, int] = {}
    while time.time() < deadline:
        try:
            block = await rpc.block_number(chain)
        except Exception as exc:  # noqa: BLE001 - one poll
            stats["head_failures"] += 1
            logger.debug("%s head failed: %s", chain, exc)
            await asyncio.sleep(BLOCK_POLL_SECONDS)
            continue
        if block <= last_block:
            await asyncio.sleep(BLOCK_POLL_SECONDS)
            continue
        if last_block and block > last_block + 1:
            stats["blocks_missed"] += block - last_block - 1
        last_block = block
        seen_at = time.time()
        try:
            reads = await rpc.read_prices(requests, block_tag=hex(block))
        except Exception as exc:  # noqa: BLE001
            stats["read_failures"] += 1
            logger.debug("%s reads failed at %d: %s", chain, block, exc)
            continue
        read_at = time.time()
        stats["blocks"] += 1

        for route in routes:
            key = f"{route.pool.chain_id}:{route.pool.pair_address.lower()}"
            reading = reads.get(key)
            book, book_received, book_stamp = feed.book(route.cex_symbol)
            if reading is None or book is None:
                stats["rows_skipped"] += 1
                continue
            bridge_price = 1.0
            if route.strategy is Strategy.TRIANGULAR:
                bridge_book, _, _ = feed.book(route.bridge_symbol)
                if bridge_book is None:
                    stats["rows_skipped"] += 1
                    continue
                bridge_price = bridge_book.mid_price
            try:
                snapshot = route.pool.repriced(
                    price_native=reading.price_native,
                    reserve_base=reading.reserve_base,
                    reserve_quote=reading.reserve_quote,
                    observed_at=seen_at,
                    fee_bps=fee_by_route.get(route.route_id),
                )
            except ValueError:
                stats["rows_skipped"] += 1
                continue
            pool = snapshot.to_pool()
            priced_route = replace(route, pool=snapshot)
            reference = reference_price_usd(priced_route, pool, bridge_price)
            if reference <= 0:
                stats["rows_skipped"] += 1
                continue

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
            candidate = build_quote(priced_route, pool, bridge_price, nominal, nominal, spread, seen_at)
            bid_marketable, ask_marketable = quote_is_marketable(candidate, book)
            side = "bid" if bid_marketable else ("ask" if ask_marketable else "")
            if side:
                full_until[route.route_id] = block + FULL_ROWS_AFTER_CONDITION
                stats["conditions"] += 1
            full = block <= full_until.get(route.route_id, -1)

            edge = max(
                (book.best_bid / reference - 1.0) * 10_000.0,
                (1.0 - book.best_ask / reference) * 10_000.0,
            )
            row = {
                "block": block,
                "t": round(seen_at, 3),
                "read_ms": round((read_at - seen_at) * 1000.0),
                "book_age_ms": round((seen_at - book_received) * 1000.0),
                "book_ts": book_stamp,
                "route": route.route_id,
                "token": route.token_symbol,
                "chain": chain,
                "strategy": route.strategy.value,
                "spot": reading.price_native,
                "reference": reference,
                "bridge": bridge_price,
                "bid": book.best_bid,
                "ask": book.best_ask,
                "edge_bps": round(edge, 4),
                "breakeven_bps": round(breakeven, 4),
                "side": side,
            }
            if full:
                row.update(
                    {
                        "spread_bps": round(spread, 4),
                        "cex_taker_fee_bps": round(route.cex_taker_fee * 10_000, 2),
                        "bridge_taker_fee_bps": round(route.bridge_taker_fee * 10_000, 2),
                        "dex_fee_bps": round(snapshot.fee * 10_000, 2),
                        "dex_slip_bps": round(dex_slip * 10_000, 3),
                        "gas_usd": route.gas_usd,
                        "max_notional_usd": route.max_notional_usd,
                        "kcs_discount": config.fees.kcs_discount if config.fees.holds_kcs else 0.0,
                        "latency_s": config.execution.latency_seconds.get(chain, latency_for(chain)),
                        "bids": _levels(book.bids),
                        "asks": _levels(book.asks),
                    }
                )
            handle.write(json.dumps(row) + "\n")
            stats["rows"] += 1
        handle.flush()


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="record_blocks", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--duration", type=float, default=43_200.0)
    parser.add_argument("--tokens", type=str, default=",".join(DEFAULT_TOKENS))
    parser.add_argument("--output", type=str, default="out/blocks.jsonl")
    parser.add_argument("--notional", type=float, default=0.0)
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
    ) as dex_http, EvmRpcClient(timeout_seconds=config.rpc.timeout_seconds) as rpc, aiohttp.ClientSession() as ws_session:
        kucoin = KuCoinClient(kucoin_http)
        discovery = await DiscoveryPipeline(
            kucoin,
            DexScreenerClient(dex_http, config.fees.dex_fee_overrides, config.filters.concentration_factor),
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
        routes = await DepthAuditor(rpc).apply(routes)
        if not routes:
            print("Every requested route failed the depth audit.", file=sys.stderr)
            return 1

        tickers = await kucoin.fetch_tickers()
        fee_by_route: dict = {}
        for route in routes:
            token_fees = fees_from_ticker(tickers.get(route.cex_symbol) or {})
            bridge_fees = fees_from_ticker(tickers.get(route.bridge_symbol) or {}) if route.bridge_symbol else None
            route.adopt_cex_fees(token_fees, bridge_fees)
            identity = await rpc.identity(route.pool.chain_id, route.pool.pair_address)
            fee_by_route[route.route_id] = identity.fee_bps if identity is not None else None

        nominal = args.notional or config.capital.resolved_max_trade_usd()
        symbols = sorted({s for r in routes for s in r.cex_symbols})
        feed = KuCoinDepthFeed(ws_session, symbols)
        feed_task = asyncio.create_task(feed.run())

        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        print(
            f"\nRecording {len(routes)} route(s) at every block for {args.duration / 60:.0f} min "
            f"at ${nominal:,.0f}; book from KuCoin's websocket. Nothing is signed or sent."
        )
        for route in routes:
            print(
                f"  {route.token_symbol:9} {route.pool.chain_id:9} {route.pool.dex_id:12} "
                f"{route.strategy.value:11} class fee {route.cex_taker_fee * 10_000:.0f} bps, "
                f"depth ceiling {'unaudited' if route.max_notional_usd is None else f'${route.max_notional_usd:,.0f}'}"
            )
        print(f"\nAppending to {out_path}. Ctrl-C stops early; the series stays usable.\n")

        # Let the feed fill before the first block is judged.
        for _ in range(50):
            if len(feed.latest) >= len(symbols):
                break
            await asyncio.sleep(0.2)

        by_chain: dict[str, list] = {}
        for route in routes:
            by_chain.setdefault(route.pool.chain_id, []).append(route)
        stats = {
            "blocks": 0, "blocks_missed": 0, "rows": 0, "rows_skipped": 0,
            "conditions": 0, "head_failures": 0, "read_failures": 0,
        }
        deadline = time.time() + args.duration
        handle = out_path.open("a", encoding="utf-8")
        try:
            await asyncio.gather(
                *(
                    chain_loop(chain, chain_routes, rpc, feed, config, nominal, fee_by_route, deadline, handle, stats)
                    for chain, chain_routes in by_chain.items()
                )
            )
        except (KeyboardInterrupt, asyncio.CancelledError):
            print("\nInterrupted; the series so far is on disk.", file=sys.stderr)
        finally:
            handle.close()
            feed_task.cancel()

    print(
        f"\n{stats['rows']:,} rows over {stats['blocks']:,} blocks ({stats['blocks_missed']:,} missed), "
        f"{stats['conditions']:,} condition-met rows, {stats['rows_skipped']:,} skipped, "
        f"{feed.messages:,} book updates, {feed.reconnects} reconnects, "
        f"{stats['head_failures']} head / {stats['read_failures']} read failures."
        f"\nNow run:  python -m scripts.analyse_blocks {out_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
